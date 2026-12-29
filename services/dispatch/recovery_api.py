"""남은 일행의 선택(P7·P8)과 대체 승차 칸 조회(P9). 팀 노션 명세를 확정하기 전의 로컬 형식이다.

재배차(REMATCH)는 실행기가 있을 때만 선택지에 낸다. 실행기는 _executor가 정한다.
shortcut: 칸 변경의 제안·동의(Q9)는 없다.
"""
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Literal, Self

from fastapi import APIRouter, Request
from psycopg import AsyncConnection
from pydantic import BaseModel, ConfigDict, StrictInt, model_validator

from boarding.current import WAITING, call_not_found
from core.auth import Customer
from core.db import db
from core.http import ApiError, ok, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from dispatch import bay_change, cancel, party_recovery, pickup_change, pickup_change_failure, pickup_compare
from dispatch import repository as repo
from dispatch.schemas import CancelIn
from trips import recovery

router = APIRouter(prefix="/api/v1/customer")
PUBLIC = {"DEPART_WITH_REMAINING": "DEPART_WITH_REMAINING", "CANCEL_FREE": "FREE_CANCEL"}  # 내부 → 앱 이름
TAKE_OVER = "TAKE_OVER_REPRESENTATIVE"


# rematch(conn, call_id, found): 배차 잠금과 선택 요청의 트랜잭션 안에서 이전 배정을 풀고 다시 찾게 한다. 못 하면 예외를 올린다
Rematch = Callable[[AsyncConnection, str, dict], Awaitable[None]]
_rematch: Rematch | None = None
SWITCHES = ("DISPATCH_ENABLED", "DISPATCH_REMATCH_ENABLED")


def connect_rematch(rematch: Rematch | None) -> None:
    global _rematch
    _rematch = rematch


def _executor() -> Rematch | None:
    """선택지 조회와 결정이 함께 쓰는 재배차 실행기. 직접 이은 것이 먼저다.

    없으면 두 스위치가 모두 1일 때만 dispatch.rematch.recover를 부를 때마다 찾고, _rematch에 남기지 않는다.
    그 모듈이나 함수가 아직 없는 서버면 None이다. 모듈 안의 다른 import가 깨진 것은 숨기지 않는다.
    """
    if _rematch or any(os.getenv(name) != "1" for name in SWITCHES):
        return _rematch
    try:
        from dispatch.rematch import recover
    except ImportError as e:
        if e.name != "dispatch.rematch":
            raise
        return None
    return recover


def _choices(state: dict, now: datetime, cap_krw: int | None, *, is_decided) -> list[str]:
    """앱에 낼 선택. 상한을 모르면 그 상한으로 진행하는 선택을 내지 않는다."""
    if not state["canceled_at"] or is_decided:
        return []
    names = PUBLIC | ({"REMATCH_WITH_CAP": "REMATCH"} if _executor() else {})
    return [names[c] for c in party_recovery.options(state, now)["choices"] if c in names and (c == "CANCEL_FREE" or cap_krw is not None)]


async def _rematched(conn: AsyncConnection, call_id: str, found: dict) -> str:
    """실행기를 부르고, 호출이 실제로 대기로 돌아가고 이전 배정에서 빠졌을 때만 상태를 돌려준다.

    상태 버전이 오르지 않았으면 앱이 이전 배정과 가릴 수 없어 성공으로 보지 않는다.
    """
    unavailable = ApiError(409, "RECOVERY_OPTION_UNAVAILABLE", "지금은 다시 찾을 수 없습니다. 상태를 다시 확인해 주세요.")
    if not (rematch := _executor()):  # 선택지를 확인한 뒤 연결이 풀렸다
        raise unavailable
    await rematch(conn, call_id, found)
    call = await repo.row(conn, "select status, state_version from calls where call_id = %s", call_id)
    held = await repo.row(conn, "select 1 from trip_parties where trip_id = %s and call_id = %s and left_at is null", found["trip_id"], call_id)
    if call["status"] != "REQUESTED" or call["state_version"] <= found["state_version"] or held:
        raise unavailable
    return call["status"]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state_version: StrictInt
    decision: Literal["REMATCH", "DEPART_WITH_REMAINING", "FREE_CANCEL", "TAKE_OVER_REPRESENTATIVE"]
    confirmed_headcount: StrictInt = None
    confirmed_cap_krw: StrictInt | None = None

    @model_validator(mode="after")
    def confirms_only_departure(self) -> Self:
        given = {"confirmed_headcount", "confirmed_cap_krw"} & self.model_fields_set
        if len(given) != (2 if self.decision in ("DEPART_WITH_REMAINING", TAKE_OVER) else 0):
            raise ValueError("인원과 상한은 남은 인원 출발과 대표 이어받기에서만 함께 보낸다")
        if self.decision == "DEPART_WITH_REMAINING" and self.confirmed_cap_krw is None:
            raise ValueError("남은 인원 출발은 상한을 확인해야 한다")
        return self


async def _trip_of(conn: AsyncConnection, member_id: str, call_id: str) -> dict:
    """본인 일행의 확정된 배정."""
    call = await repo.row(
        conn, "select c.status, c.state_version, c.wait_limit_at, c.agreed_cap, c.party_id, k.headcount, m.participant_id from calls c"
        " join party_members m on m.party_id = c.party_id and m.member_id = %s and m.invite_status = 'ACCEPTED'"
        " left join call_conditions k on k.call_id = c.call_id where c.call_id = %s", member_id, call_id)
    if not call:
        raise call_not_found()
    trip = await repo.row(
        conn, "select t.trip_id, t.status, t.final_proposal_id, t.boarding_deadline_at, y.trip_party_id, y.current_rep_id from trip_parties y join trips t using (trip_id)"
        " where y.call_id = %s and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS')", call_id)
    if call["status"] not in ("CONFIRMED", "BOARDED") or not trip:
        raise ApiError(409, "ASSIGNMENT_NOT_READY", "확정된 배차가 없습니다.")
    return {**call, **trip, "status_of_call": call["status"]}


async def _state(conn: AsyncConnection, found: dict, call_id: str) -> tuple[dict, dict]:
    """(party_recovery에 넘길 상태, 화면에 줄 선택지)"""
    facts = {
        "canceled_at": (await repo.row(conn, "select max(y.left_at) as at from trip_parties y join calls c using (call_id)"
                                             " where y.trip_id = %s and y.call_id <> %s and c.status = 'CANCELED'",
                                       found["trip_id"], call_id))["at"],
        "arrived_at": (await repo.row(conn, "select min(arrived_at) as at from trip_stops where trip_id = %s and kind = 'PICKUP'",
                                      found["trip_id"]))["at"],
        "has_boarded": bool(await repo.row(conn, "select 1 from trip_passengers x join trip_parties y using (trip_party_id)"
                                                 " where y.trip_id = %s and x.status = 'BOARDED' limit 1", found["trip_id"])),
    }
    headcount = (await repo.row(conn, "select count(*) as n from trip_passengers where trip_party_id = %s"
                                      " and status not in ('NO_SHOW', 'ALIGHTED')", found["trip_party_id"]))["n"]
    is_decided = await repo.row(conn, "select 1 from trip_events where trip_id = %s and event_type = 'DEPART_WITH_REMAINING' and reason = %s",
                                found["trip_id"], call_id)
    now = await repo.clock(conn)
    state = {**facts, "is_representative": found["current_rep_id"] == found["participant_id"],
             "is_trip_active": found["status"] == "ASSIGNED", "wait_limits": [found["wait_limit_at"]],
             "is_pickup_failed": await pickup_change_failure.is_failed(conn, found["trip_id"], call_id, now)}
    options = _choices(state, now, found["agreed_cap"], is_decided=is_decided)
    situation = "OTHER_PARTY_CANCELED" if facts["canceled_at"] else "NONE"
    if state["is_pickup_failed"]:  # 통제된 곳에서 출발하게 두지 않는다. 상대가 먼저 취소했어도 무료 취소만 낸다
        situation, options = pickup_change_failure.EVENT, ["FREE_CANCEL"] if state["is_representative"] else []
    # 재탐색의 기한이다. 출발과 무료 취소에는 기한이 없어 재탐색을 내지 않으면 비운다
    decide_by = utc_z(party_recovery.options(state, now)["decide_by"]) if "REMATCH" in options else None
    return state, {"call_id": call_id, "trip_id": found["trip_id"], "state_version": found["state_version"],
                   "situation": situation, "remaining_passenger_count": headcount,
                   # 일행이 빠진 뒤의 요금은 다시 계산한 근거가 없다
                   "party_fare_estimate_krw": None, "party_fare_cap_krw": found["agreed_cap"], "options": options, "decide_by": decide_by}


async def _with_takeover(conn: AsyncConnection, found: dict, call_id: str, shown: dict) -> dict:
    seen = await recovery.read(conn, found["trip_id"], call_id, found["participant_id"])
    return {**shown, "situation": "REPRESENTATIVE_NO_SHOW" if seen["is_representative_absent"] else shown["situation"],
            "options": shown["options"] + [TAKE_OVER] * seen["can_take_over"]}


async def _take_over(conn: AsyncConnection, member_id: str, call_id: str, body: Decision) -> dict:
    await repo.lock(conn)
    await cancel.lock_trip(conn, call_id)
    found = await _trip_of(conn, member_id, call_id)
    _, shown = await _state(conn, found, call_id)
    shown = await _with_takeover(conn, found, call_id, shown)
    if body.state_version != found["state_version"]:
        raise ApiError(409, "STATE_VERSION_CONFLICT", "상황이 바뀌었습니다. 다시 확인해 주세요.")
    confirmed = (body.confirmed_headcount, body.confirmed_cap_krw)
    if TAKE_OVER not in shown["options"] or confirmed != (shown["remaining_passenger_count"], found["agreed_cap"]):
        raise ApiError(409, "RECOVERY_OPTION_UNAVAILABLE", "지금은 고를 수 없는 선택입니다.")
    return {"call_id": call_id, "trip_id": found["trip_id"], "decision": body.decision, "call_status": found["status_of_call"],
            **await recovery.take_over(conn, found["trip_id"], call_id, found["participant_id"])}


@router.get("/calls/{call_id}/recovery-options")
async def read_options(request: Request, user: Customer, call_id: str):
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        found = await _trip_of(conn, user, call_id)
        _, shown = await _state(conn, found, call_id)
        shown = await _with_takeover(conn, found, call_id, shown)
    return ok(request, shown, "선택지 조회를 완료했습니다.")


@router.post("/calls/{call_id}/recovery-decisions")
async def decide(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: Decision):
    async with db.connection() as conn:
        async def work():
            await _trip_of(conn, user, call_id)  # 일행이 아니면 배차 잠금을 잡지 않는다
            if body.decision == TAKE_OVER:
                return ok(request, await _take_over(conn, user, call_id, body), "선택을 저장했습니다.")
            await repo.lock(conn)
            if body.decision == "FREE_CANCEL":  # 확인한 뒤에 탑승하지 못하게 한다. 다시 찾기는 실행기가 잠근다
                await cancel.lock_trip(conn, call_id)
            found = await _trip_of(conn, user, call_id)
            state, shown = await _state(conn, found, call_id)
            if not state["is_representative"]:
                raise ApiError(403, "NOT_CALL_REPRESENTATIVE", "일행 대표만 고를 수 있습니다.")
            if body.decision not in shown["options"]:
                raise ApiError(409, "RECOVERY_OPTION_UNAVAILABLE", "지금은 고를 수 없는 선택입니다.")
            is_failed = state["is_pickup_failed"]
            if is_failed and body.state_version != found["state_version"]:
                raise ApiError(409, "STATE_VERSION_CONFLICT", "상태를 다시 확인해 주세요.")
            internal = {"FREE_CANCEL": "CANCEL_FREE", "REMATCH": "REMATCH_WITH_CAP"}.get(body.decision, body.decision)
            asked = body.model_dump() | {"decision": internal}
            if internal != "DEPART_WITH_REMAINING":  # 앱은 확인값을 보내지 않는다. 잠금 안에서 읽은 값으로 검사한다
                asked |= {"confirmed_headcount": shown["remaining_passenger_count"], "confirmed_cap_krw": found["agreed_cap"]}
            if not is_failed and (error := party_recovery.check_decision(
                    state, await repo.clock(conn), asked, state_version=found["state_version"],
                    headcount=shown["remaining_passenger_count"], cap_krw=found["agreed_cap"])):
                raise ApiError(409, error, "상태를 다시 확인해 주세요.")
            data = {"call_id": call_id, "trip_id": found["trip_id"], "decision": body.decision, "call_status": found["status_of_call"]}
            if internal == "CANCEL_FREE":
                if is_failed:
                    await conn.execute("insert into trip_events (trip_id, event_type, reason, actor, occurred_at)"
                                       " values (%s, %s, %s, 'CUSTOMER', clock_timestamp())", (found["trip_id"], pickup_change_failure.EVENT, call_id))
                await cancel.cancel_free(conn, user, call_id, CancelIn(
                    reason="ETC", detail=shown["situation"], confirmed_fee_krw=0, trip_id=found["trip_id"],
                    state_version=found["state_version"]))
                data["call_status"] = "CANCELED"
            elif internal == "REMATCH_WITH_CAP":
                data["call_status"] = await _rematched(conn, call_id, found)
            else:  # 고른 것만 남긴다. 출발 처리는 하지 않는다
                await conn.execute("insert into trip_events (trip_id, event_type, reason, actor, occurred_at)"
                                   " values (%s, %s, %s, 'CUSTOMER', clock_timestamp())", (found["trip_id"], internal, call_id))
                await repo.bump(conn, call_id)
            return ok(request, data, "선택을 저장했습니다.")
        return await once(conn, user, key, await fingerprint(request), work)


@router.get("/calls/{call_id}/pickup-alternatives")
async def read_alternatives(request: Request, user: Customer, call_id: str):
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        found = await _trip_of(conn, user, call_id)
        now = await repo.clock(conn)
        is_waiting = await repo.row(conn, "select 1 from trip_passengers where trip_party_id = %s and participant_id = %s and status = any(%s)",
                                    found["trip_party_id"], found["participant_id"], list(WAITING))
        deadline = found["boarding_deadline_at"]
        if found["status"] != "ASSIGNED" or not is_waiting or deadline and deadline <= now:
            raise ApiError(409, "PICKUP_CHANGE_NOT_AVAILABLE", "지금은 승차 칸을 확인할 수 없습니다.")
        data = {"call_id": call_id, "trip_id": found["trip_id"], "state_version": found["state_version"],
                **await pickup_change.read_for_call(conn, found, call_id, now),
                **await _bays(conn, found["final_proposal_id"], now),
                **await pickup_compare.other_zones(conn, found["final_proposal_id"], call_id, found["agreed_cap"], now,
                                                   os.getenv("DISPATCH_ROUTE_COST_VERSION"))}
    return ok(request, data, "대체 승차 칸 조회를 완료했습니다.")


async def _bays(conn: AsyncConnection, proposal_id: str, now) -> dict:
    held = await repo.row(
        conn, "select r.bay_id, r.end_at, p.pickup_at, z.zone_id, z.name, z.status, b.status as bay_status from reservations r"
        " join proposals p using (proposal_id) join bays b using (bay_id) join zones z on z.zone_id = b.zone_id"
        " where r.proposal_id = %s and r.status <> 'RELEASED'", proposal_id)
    if not held:
        return {"current": None, "pickup_at": None, "current_bay": None, "same_zone_bays": [], "reason": "NO_RESERVATION"}
    blocked = [(x["starts_at"], x["ends_at"]) for x in await repo.rows(
        conn, "select starts_at, ends_at from zone_controls where zone_id = %s and status <> all(%s) and (ends_at is null or ends_at > %s)",
        held["zone_id"], list(repo.CONTROL_ENDED), now)]
    bays = await repo.rows(conn, "select bay_id, zone_id, status, bay_no from bays where zone_id = %s", held["zone_id"])
    taken = await repo.rows(conn, "select r.bay_id, r.status, r.start_at, r.end_at, r.expires_at from reservations r join bays b using (bay_id)"
                                  " where b.zone_id = %s and r.status <> 'RELEASED'", held["zone_id"])
    free = bay_change.replacement_bays(held["bay_id"], {"zone_id": held["zone_id"], "status": held["status"], "blocked": blocked},
                                       [{**b, "blocked": []} for b in bays], taken, start_at=held["pickup_at"], end_at=held["end_at"], now=now)
    names = {b["bay_id"]: f"{b['bay_no']}번 칸" for b in bays}
    is_blocked = (held["status"] != "OPEN" or held["bay_status"] != "OPEN"
                  or bay_change.is_blocked({"blocked": blocked}, held["pickup_at"], held["end_at"]))
    return {"current": {"name": held["name"], "is_closed": is_blocked}, "pickup_at": utc_z(held["pickup_at"]),
            "current_bay": {"bay_id": held["bay_id"], "bay_name": names[held["bay_id"]], "is_blocked": is_blocked},
            "same_zone_bays": [{"bay_id": i, "bay_name": names[i]} for i in free], "reason": None if free else "NO_FREE_BAY"}
