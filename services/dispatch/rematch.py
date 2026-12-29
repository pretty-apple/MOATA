"""상대 일행이 취소한 뒤 남은 대표가 상한 유지 재탐색을 고를 때의 필수조건과, 새 일행을 편입하기 직전의 재확인.

탐색은 취소 확정 +5분, 각 호출의 최초 대기 마감, 실제 도착 가운데 가장 이른 때에 끝난다. 통과는 허가가 아니다.
apply_rematch는 잠그고 다시 읽어 검사한 뒤 기존 운행을 PARTY_REMATCH로 끝내고 호출을 REQUESTED로 되돌린다.
+5분 시각은 저장하지 않고 상대의 left_at에서 계산한다(search.py). 재탐색 작업 등록은 돌려주는 값으로 부르는 쪽(03)이 한다.

state = {"is_representative", "is_trip_active", "has_boarded", "arrived_at", "departed_at", "canceled_at", "call_version", "trip_version",
         "headcount", "confirmed_headcount": 취소 전 동의한 인원, "cap_krw": 동의 상한, "wait_limits": {호출: 최초 대기 마감}}
choice = 대표가 보낸 {"decision", "call_version", "trip_version", "confirmed_headcount", "confirmed_cap_krw"}
"""
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

from psycopg import AsyncConnection

from core.http import ApiError
from dispatch import presence
from dispatch import repository as repo
from dispatch.cancel import _end_trip, lock_trip
from dispatch.party_recovery import REMATCH_WINDOW

log = logging.getLogger("uvicorn.error")

REMATCH = "REMATCH_WITH_CAP"
ENDED_BY_REMATCH = "PARTY_REMATCH"
FLAGS = ("is_representative", "is_trip_active", "has_boarded")
VERSIONS = ("call_version", "trip_version")
HEADCOUNTS = ("headcount", "confirmed_headcount")  # 버전·상한과 달리 0명은 없다


class Precheck(NamedTuple):
    reason: str | None
    basis: dict | None  # 그대로 지켜야 하는 버전·인원·상한과 탐색 창


class RematchRefused(Exception):
    """부른 쪽 트랜잭션을 되돌려야 하는 거절. 공개 오류 코드가 아니며 #295가 옮겨 적는다."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


MEMBER = """
    select c.status, c.state_version, c.version, c.agreed_cap, k.headcount, m.participant_id, y.trip_party_id
      from calls c
      join party_members m on m.party_id = c.party_id and m.member_id = %s and m.invite_status = 'ACCEPTED'
      left join call_conditions k on k.call_id = c.call_id
      left join trip_parties y on y.call_id = c.call_id and y.left_at is null
     where c.call_id = %s"""
TRIP = ("select t.* from trips t join trip_parties y using (trip_id)"
        " where y.call_id = %s and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')")
PARTIES = "select call_id, current_rep_id from trip_parties where trip_id = %s and left_at is null order by call_id"


async def read_state(conn: AsyncConnection, call_id: str, trip_id: str, member_id: str) -> dict:
    """precheck에 넘길 상태. 잠그지 않으므로 화면·선확인용이며, 저장 전에는 apply_rematch가 같은 읽기를 잠근 뒤 다시 한다."""
    found = await _member(conn, call_id, member_id)
    trip = await repo.row(conn, TRIP, call_id)
    parties = {p["call_id"]: p["current_rep_id"] for p in await repo.rows(conn, PARTIES, trip["trip_id"])} if trip else {}
    return await _checked(conn, call_id, trip_id, trip, parties, found)


async def _member(conn: AsyncConnection, call_id: str, member_id: str) -> dict:
    if not (found := await repo.row(conn, MEMBER, member_id, call_id)):
        raise RematchRefused("NOT_CALL_REPRESENTATIVE")
    return found


async def _checked(conn: AsyncConnection, call_id: str, trip_id: str, trip: Mapping | None, parties: Mapping, found: Mapping) -> dict:
    """대표에게만 상태를 보고 거절한다. 원래 두 일행 중 상대가 취소해 이 호출만 남은 운행이어야 한다."""
    if not trip or trip["trip_id"] != trip_id:
        raise RematchRefused("TRIP_NOT_ELIGIBLE")
    is_representative = parties.get(call_id) == found["participant_id"]
    if is_representative:
        if set(parties) != {call_id} or found["status"] != "CONFIRMED":
            raise RematchRefused("TRIP_NOT_ELIGIBLE")
        if await repo.row(conn, "select 1 from trip_events where trip_id = %s and event_type = 'DEPART_WITH_REMAINING' and reason = %s",
                          trip_id, call_id):
            raise RematchRefused("ALREADY_DECIDED")
    stored = await _stored(conn, call_id, trip, found, list(parties))
    return stored | {"is_representative": is_representative, "participant_id": found["participant_id"]}


async def apply_rematch(conn: AsyncConnection, call_id: str, trip_id: str, member_id: str, expected_state_version: int,
                        basis: Mapping) -> dict:
    """#295가 연 트랜잭션(once) 안에서 부른다. 커밋하지 않는다. 거절이면 아무것도 쓰지 않는다.

    잠금 순서는 배차 → 운행 → 일행 → 호출(ID 순) → 기사다. 모든 검사를 통과한 뒤에만 쓴다.
    """
    await _member(conn, call_id, member_id)  # 일행이 아니면 배차 잠금을 잡지 않는다
    await repo.lock(conn)
    trip, parties = await lock_trip(conn, call_id)
    if trip:
        await repo.lock_drivers(conn, [trip["shift_id"]])
    state = await _checked(conn, call_id, trip_id, trip, parties, await _member(conn, call_id, member_id))
    if state["is_representative"] and (type(expected_state_version) is not int or expected_state_version != state["state_version"]):
        raise RematchRefused("STATE_VERSION_CONFLICT")
    if reason := recheck(basis, state, await repo.clock(conn)):
        raise RematchRefused(reason)
    return await _release(conn, trip, call_id, state["participant_id"], basis)


async def recover(conn: AsyncConnection, call_id: str, found: Mapping) -> None:
    """recovery_api.connect_rematch에 넘길 실행기(#295). 배차 잠금과 선택 요청의 트랜잭션 안에서 부른다.

    found는 그 API가 인증한 사용자로 읽은 {participant_id, trip_id, state_version}이다. 앱은 REMATCH에 확인값을 보내지 않으므로
    잠금 안에서 읽은 값으로 근거를 만든다. 거절은 그 API가 이미 쓰는 409 코드로 올려 요청 전체를 되돌린다.
    """
    member = (await repo.row(conn, "select member_id from party_members where participant_id = %s", found["participant_id"]))["member_id"]
    try:
        state = await read_state(conn, call_id, found["trip_id"], member)
        choice = {"decision": REMATCH, **{name: state[name] for name in VERSIONS},
                  "confirmed_headcount": state["headcount"], "confirmed_cap_krw": state["cap_krw"]}
        checked = precheck(state, choice, await repo.clock(conn))
        if checked.reason:
            raise RematchRefused(checked.reason)
        await apply_rematch(conn, call_id, found["trip_id"], member, found["state_version"], checked.basis)
    except RematchRefused as e:
        log.info("호출 %s의 재탐색을 거절: %s", call_id, e.reason)
        error = "STATE_VERSION_CONFLICT" if e.reason == "STATE_VERSION_CONFLICT" else "RECOVERY_OPTION_UNAVAILABLE"
        raise ApiError(409, error, "지금은 다시 찾을 수 없습니다. 상태를 다시 확인해 주세요.") from None


async def _release(conn: AsyncConnection, trip: Mapping, call_id: str, participant_id: str, basis: Mapping) -> dict:
    """남은 일행을 운행에서 풀고 대기로 되돌린다. 접수 시각·최초 마감·동의 상한·쿠폰은 그대로다."""
    now = await repo.clock(conn)
    if now >= basis["until"]:  # 재검사 뒤 쓰기 전에 기한이 지났다. 기존 운행을 풀지 않는다
        raise RematchRefused("WINDOW_CLOSED")
    call = (await repo.load_calls(conn, [call_id]))[call_id]
    status = await repo.end_call(conn, call, now, ENDED_BY_REMATCH, "CUSTOMER")
    if status != "REQUESTED":
        raise RematchRefused("WINDOW_CLOSED")
    await repo.bump(conn, call_id)
    await conn.execute("update trip_parties set left_at = %s where trip_id = %s and call_id = %s and left_at is null", (now, trip["trip_id"], call_id))
    await _end_trip(conn, trip, {call_id: status}, ENDED_BY_REMATCH, "CUSTOMER", now)
    await presence.clear_presence(conn, trip["shift_id"], now)
    saved = await repo.row(conn, "select state_version, dispatch_generation from calls where call_id = %s", call_id)
    return {"call_id": call_id, "decision": "REMATCH", "call_status": status, "representative_participant_id": participant_id,
            "trip_id": trip["trip_id"], "until": basis["until"], **saved}


async def _stored(conn: AsyncConnection, call_id: str, trip: Mapping, found: Mapping, call_ids: list[str]) -> dict:
    """잠근 뒤의 저장 값. 상대 취소·도착·탑승·인원은 기존 복구 API와 같은 기준으로 읽는다."""
    canceled = await repo.row(conn, "select max(y.left_at) as at from trip_parties y join calls c using (call_id)"
                                    " where y.trip_id = %s and y.call_id <> %s and c.status = 'CANCELED'", trip["trip_id"], call_id)
    arrived = await repo.row(conn, "select min(arrived_at) as at from trip_stops where trip_id = %s and kind = 'PICKUP'", trip["trip_id"])
    boarded = await repo.row(conn, "select 1 from trip_passengers x join trip_parties y using (trip_party_id)"
                                   " where y.trip_id = %s and x.status = 'BOARDED' limit 1", trip["trip_id"])
    riding = await repo.row(conn, "select count(*) as n from trip_passengers where trip_party_id = %s"
                                  " and status not in ('NO_SHOW', 'ALIGHTED')", found["trip_party_id"])
    limits = await repo.rows(conn, "select call_id, wait_limit_at from calls where call_id = any(%s) order by call_id", call_ids)
    return {"is_trip_active": trip["status"] == "ASSIGNED", "has_boarded": bool(boarded), "arrived_at": arrived["at"],
            "departed_at": trip["started_at"], "canceled_at": canceled["at"], "call_version": found["version"], "state_version": found["state_version"],
            "trip_version": trip["version"], "headcount": riding["n"], "confirmed_headcount": found["headcount"],
            "cap_krw": found["agreed_cap"], "wait_limits": {x["call_id"]: x["wait_limit_at"] for x in limits}}


def precheck(state: Mapping, choice: Mapping, now: datetime) -> Precheck:
    try:
        return _precheck(state, choice, now)
    except (AttributeError, KeyError, TypeError, OverflowError):
        return _refuse("BASIS_INSUFFICIENT")


def recheck(basis: Mapping, state: Mapping, now: datetime) -> str | None:
    """편입 직전 잠금 안에서 다시 읽은 state로 본다. 근거가 하나라도 달라졌으면 편입하지 않는다. 취소 시각을 다시 잡아 창을 늘리지 않는다."""
    try:
        reason, current = _current(state, now)
        if reason:
            return reason
        if any(current[name] != basis[name] for name in current if name != "until") or current["until"] != basis["until"]:
            return "BASIS_CHANGED"
        return None if now < basis["until"] else "WINDOW_CLOSED"
    except (AttributeError, KeyError, TypeError, OverflowError):
        return "BASIS_INSUFFICIENT"


def _current(state: Mapping, now: datetime) -> tuple[str | None, dict | None]:
    """지금 저장된 값만으로 보는 조건. 창이 닫혔는지는 부르는 쪽이 본다."""
    if state["is_representative"] is False:
        return "NOT_CALL_REPRESENTATIVE", None  # 다른 사람에게는 운행 상태를 알려 주지 않는다
    arrived_at, departed_at, canceled_at, cap = state["arrived_at"], state["departed_at"], state["canceled_at"], state["cap_krw"]
    limits = state["wait_limits"]
    if (any(not isinstance(state[name], bool) for name in FLAGS) or not all(_is_count(state[name]) for name in VERSIONS)
            or not all(_is_count(state[name]) and state[name] > 0 for name in HEADCOUNTS) or not (cap is None or _is_count(cap))
            or now.utcoffset() is None or not limits or any(x.utcoffset() is None for x in limits.values())):
        return "BASIS_INSUFFICIENT", None
    if (not state["is_trip_active"] or state["has_boarded"] or arrived_at is not None or departed_at is not None
            or canceled_at is None or canceled_at > now):
        return "TRIP_NOT_ELIGIBLE", None
    if state["confirmed_headcount"] != state["headcount"]:
        return "HEADCOUNT_CHANGED", None
    if cap is None:
        return "CAP_MISSING", None
    return None, {"call_version": state["call_version"], "trip_version": state["trip_version"], "headcount": state["headcount"],
                  "cap_krw": cap, "canceled_at": canceled_at, "until": min(canceled_at + REMATCH_WINDOW, *limits.values()),
                  "wait_limits": dict(limits)}  # 가장 이른 값이 같아도 어느 호출의 마감이 빠지거나 바뀌면 거절한다


def _precheck(state: Mapping, choice: Mapping, now: datetime) -> Precheck:
    reason, current = _current(state, now)
    if reason in ("NOT_CALL_REPRESENTATIVE", "BASIS_INSUFFICIENT"):
        return _refuse(reason)
    if choice["decision"] != REMATCH:
        return _refuse("NOT_CHOSEN")
    if any(not _is_count(choice[name]) or choice[name] != state[name] for name in VERSIONS):
        return _refuse("STATE_VERSION_CONFLICT")
    if reason:
        return _refuse(reason)
    if not _is_count(choice["confirmed_headcount"]) or choice["confirmed_headcount"] != current["headcount"]:
        return _refuse("HEADCOUNT_CHANGED")
    if not _is_count(choice["confirmed_cap_krw"]) or choice["confirmed_cap_krw"] != current["cap_krw"]:
        return _refuse("CAP_CHANGED")
    if now >= current["until"]:
        return _refuse("WINDOW_CLOSED")
    return Precheck(None, current)


def _refuse(reason: str) -> Precheck:
    return Precheck(reason, None)


def _is_count(value) -> bool:
    return type(value) is int and value >= 0
