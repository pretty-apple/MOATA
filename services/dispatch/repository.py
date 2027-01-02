"""배차 표의 잠금·조회·전이. 넘겨받은 연결만 쓰고 연결을 열거나 커밋하지 않는다.

잠금 순서: 배차 공통 잠금 → 작업 → 호출·일행·참여자·회원·조건 → 제안·응답 → 기사·근무·차량·등록·위치 → 구역·정책·칸·예약. 같은 종류는 ID 순.
시각은 필요한 행을 모두 잠근 뒤에 읽는다. 먼저 읽으면 잠금을 기다린 시간만큼 마감을 늘려 주게 된다.
"""
import logging
import re
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import NamedTuple

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from core.http import utc_z
from core.outbox import add_event
from dispatch import reservation_hold, rules
from matching.engine import Candidate
from payments.calls import release_benefits

log = logging.getLogger("uvicorn.error")

ACTIVE = ("REP_PENDING", "DRIVER_PENDING")
CONTROL_ENDED = ("ENDED", "CANCELED", "RELEASED")
HANDOFF = "DRIVER_SEARCH_REQUESTED"  # 매칭이 두 대표의 동의를 배차에 넘기는 일. 넘기면 notified_at이 찬다
REP_REASONS = ("REP_REJECTED", "REP_TIMEOUT")
PROVINCE = re.compile(r"(?:서울|부산|대구|인천|광주|대전|울산|세종)(?:시|특별시|광역시|특별자치시)?"
                      r"|(?:경기|강원|전북|제주)(?:도|특별자치도)?|충북|충남|전남|경북|경남|(?:충청|전라|경상)[남북]도")
DISTRICT = re.compile(r"(?!.*(?:입구|출구)$)[가-힣]+(?:시|군|구)")
# 101동·모아빌라1동·가동·상가동은 건물일 수 있다. 지번 주소의 동 이름에는 숫자가 없으므로(성수동2가는 예외) 숫자가 붙은 동은 역삼1동이라도 쓰지 않는다
TOWN = re.compile(r"(?![가나다라마바사아자차카타파하]동|.*(?:아파트|빌라|빌딩|타운|타워|맨션|오피스텔|단지|상가|관리))[가-힣]+(?:읍|면|동)|[가-힣]+동?\d가")
VILLAGE = re.compile(r"[가-힣]+\d*리")
LOT = re.compile(r"산?\d+(?:-\d+)?(?:번지)?,?")


# 이 호출들의 승차장 변경을 거절했거나 답하지 않은 기사. 같은 승객을 다시 맡기지 않는다
REFUSED = """
    from offer_parties o join proposals c using (proposal_id) join driver_requests q using (proposal_id)
     where c.kind = 'CHANGE' and c.close_reason = 'NO_DRIVER' and q.driver_id is not null and o.call_id = any({0})"""


class Canceled(NamedTuple):
    """승객이 취소한 호출. 함께 풀려나는 상대 호출에는 사유와 상세 내용을 남기지 않는다."""
    call_id: str
    reason: str
    detail: str | None
    at: datetime


class DispatchLost(RuntimeError):
    """확보한 행이 예상과 다르다. 다른 제안의 점유를 건드리지 않게 전체를 되돌린다."""


async def rows(conn: AsyncConnection, query: str, *values) -> list[dict]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, values)
        return await cur.fetchall()


async def row(conn: AsyncConnection, query: str, *values) -> dict | None:
    found = await rows(conn, query, *values)
    return found[0] if found else None


async def change(conn: AsyncConnection, query: str, *values) -> int:
    return (await conn.execute(query, values)).rowcount


async def lock(conn: AsyncConnection) -> None:
    """모든 배차 쓰기를 한 줄로 세운다. 차가 구역을 넘나들어 구역별로 나누지 않는다."""
    await conn.execute("select pg_advisory_xact_lock(2, 1)")


async def try_lock(conn: AsyncConnection) -> bool:
    """기다리지 않는 lock. 다른 배차 쓰기가 진행 중이면 False."""
    return (await row(conn, "select pg_try_advisory_xact_lock(2, 1) as is_locked"))["is_locked"]


async def clock(conn: AsyncConnection) -> datetime:
    """잠금을 기다린 뒤의 시각. now()는 트랜잭션 시작에 멈춰 있어 쓰지 않는다."""
    return (await (await conn.execute("select clock_timestamp()")).fetchone())[0]


async def load_calls(conn: AsyncConnection, call_ids: list[str]) -> dict[str, dict]:
    ids = sorted(call_ids)
    calls = await rows(conn, "select * from calls where call_id = any(%s) order by call_id for update", ids)
    party_ids = [c["party_id"] for c in calls]
    parties = {p["party_id"]: p for p in await rows(
        conn, "select party_id, route_version, mode from parties where party_id = any(%s) order by party_id for update", party_ids)}
    people = await rows(
        conn, "select participant_id, party_id, member_id, role, invite_seq, pool_consent_at, dropoff_name, dropoff_address, dropoff::text as dropoff"
        " from party_members where party_id = any(%s) and invite_status = 'ACCEPTED' order by participant_id for update", party_ids)
    members = {m["member_id"]: m for m in await rows(
        conn, "select member_id, status, phone_verified, gender from members where member_id = any(%s) order by member_id for share",
        [p["member_id"] for p in people])}
    limits = {c["call_id"]: c for c in await rows(conn, "select * from call_conditions where call_id = any(%s) order by call_id for share", ids)}
    for call in calls:
        call["route_version"] = parties[call["party_id"]]["route_version"]
        call["limits"] = limits.get(call["call_id"])
        call["people"] = [{**p, **members[p["member_id"]]} for p in people if p["party_id"] == call["party_id"]]
        call["rep_id"] = next((p["participant_id"] for p in call["people"] if p["role"] == "REPRESENTATIVE"), None)
    return {c["call_id"]: c for c in calls}


async def load_proposal(conn: AsyncConnection, proposal_id: str, is_asking: bool = False) -> dict | None:
    """확보한 제안 하나와 여기에 딸린 행을 모두 잠그고 읽는다. 배차가 확보하지 않은 제안이면 None.

    expires_at은 전체 확보 마감이다. 대표 응답을 기다리는 동안 제안 행에는 대표 마감이 들어 있어 예약에서 읽는다.
    route_plan은 확보할 때 남긴 경로이고, 매칭이 화면에 보이려고 제안에 적은 경로는 shown_plan이다.
    요청 중인 기사도 함께 잠근다. is_asking이거나 아직 넘기는 중이면 다음 기사를 고를 수 있게 영업 중인 기사를 모두 잠근다.
    뒤에서 잠그면 구역·예약·인계를 쥔 채 기사를 기다리게 되어 순서가 뒤집힌다.
    """
    offered = await rows(conn, "select call_id from offer_parties join dispatch_context using (proposal_id) where proposal_id = %s", proposal_id)
    if not offered:
        return None
    calls = await load_calls(conn, [o["call_id"] for o in offered])
    p = await load_offers(conn, proposal_id)
    p["attempts"] = await rows(conn, "select * from driver_requests where proposal_id = %s order by attempt_no for update", proposal_id)
    p |= await row(conn, "select job_id, candidate_id, zone_id, held_at, rep_by, secure_by, quote_id, quote_until, snapshot"
                         " from dispatch_context where proposal_id = %s", proposal_id)
    p |= {"calls": calls, "shown_plan": p["route_plan"], "route_plan": p["snapshot"]["route_plan"], "refused": await find_refused(conn, list(calls))}
    events = await rows(conn, "select kind, call_id, notified_at from dispatch_events where proposal_id = %s and version = %s and kind = any(%s)",
                        proposal_id, p["version"], [HANDOFF, "REP_ACCEPTED"])
    p["handoffs"] = [e["notified_at"] is not None for e in events if e["kind"] == HANDOFF]
    p["agreed"] = {e["call_id"] for e in events if e["kind"] == "REP_ACCEPTED"}
    attempt = open_attempt_of(p)
    is_asking = p["status"] == "DRIVER_PENDING" and (is_asking or not is_ours(p))
    if attempt or is_asking:
        await lock_drivers(conn, [attempt["shift_id"]] if attempt else [], is_asking)
    p["place"] = await load_place(conn, p["zone_id"], p["snapshot"]["bay_id"])
    p["reservation"] = await row(conn, "select * from reservations where proposal_id = %s for update", proposal_id)
    if p["reservation"]:
        p["expires_at"] = p["reservation"]["expires_at"]
    return p


async def find_refused(conn: AsyncConnection, call_ids: list[str]) -> set[str]:
    return {r["driver_id"] for r in await rows(conn, "select q.driver_id " + REFUSED.format("%s"), call_ids)}


async def find_refusals(conn: AsyncConnection, call_ids: list[str]) -> dict[str, list[str]]:
    """{기사: 승차장 변경을 거절한 호출}. 매칭은 조합마다 그 호출이 든 것만 피한다."""
    return {r["driver_id"]: r["calls"] for r in await rows(
        conn, "select q.driver_id, array_agg(distinct o.call_id order by o.call_id) as calls " + REFUSED.format("%s") + " group by 1", call_ids)}


async def load_current(conn: AsyncConnection, proposal_id: str, is_asking: bool = False) -> tuple[dict | None, datetime]:
    """제안을 잠그고 읽은 뒤의 시각을 함께 준다. 아무것도 쓰지 않는다."""
    return await load_proposal(conn, proposal_id, is_asking), await clock(conn)


async def load_offers(conn: AsyncConnection, proposal_id: str) -> dict | None:
    """제안과 일행마다의 제시 금액. 아직 확보하지 않은 제안도 읽는다."""
    p = await row(conn, "select * from proposals where proposal_id = %s for update", proposal_id)
    return p and {**p, "offers": {o["call_id"]: o for o in await rows(
        conn, "select * from offer_parties where proposal_id = %s order by call_id for update", proposal_id)}}


def deadline_of(call: dict) -> datetime | None:
    """호출을 기다리는 마감. 단독 예약은 저장한 분 내림 값이 접수·승차 시각에서 나온 그대로일 때만 승차 시각으로 본다.

    앞당겨졌거나 설명할 수 없는 값은 저장한 대로 닫되, 단독 예약은 어떤 경우에도 승차 시각을 넘기지 않는다.
    """
    stored, scheduled_at = call["wait_limit_at"], call.get("scheduled_at")
    if stored is None or scheduled_at is None or call.get("mode") != "SOLO":
        return stored
    if call.get("limits"):
        minutes = int((scheduled_at - call["requested_at"]).total_seconds() // 60)
        if (call["limits"]["wait_limit"], stored) == (minutes, call["requested_at"] + timedelta(minutes=minutes)):
            return scheduled_at
    return min(stored, scheduled_at)


async def shorten(conn: AsyncConnection, p: dict, now: datetime) -> None:
    """확보한 뒤 앞당겨진 한도가 있으면 예약·대표·기사 마감을 함께 줄인다. 늘리지 않는다.

    재전송이나 옛 상태를 보고 온 명령을 모두 걸러 낸 뒤에 부른다. 배차가 닫을 제안이 이미 지났으면 쓰지 않고 부르는 쪽이 닫는다.
    매칭이 닫을 제안은 지났어도 예약과 대표 마감을 써 두고, 제안 행의 마감은 매칭이 그것을 읽어 맞춘다.
    """
    pid, attempt = p["proposal_id"], open_attempt_of(p)
    until = min(p["expires_at"], p["secure_by"], p["quote_until"], p["pickup_at"], *filter(None, map(deadline_of, p["calls"].values())))
    if until >= p["expires_at"]:
        return
    if is_ours(p):
        p["expires_at"] = until
        if now >= until:
            return
        # 동승 제안의 route_plan에는 화면에 보이는 전체 마감이 함께 있다
        if await change(conn, "update proposals set expires_at = %s, route_plan = case when route_plan ? 'total_expires_at'"
                              " then route_plan || jsonb_build_object('total_expires_at', %s::timestamptz) else route_plan end"
                              " where proposal_id = %s and version = %s and status = %s and expires_at > %s",
                        until, until, pid, p["version"], p["status"], until) != 1:
            raise DispatchLost(pid)
    else:  # 한도가 확보하기 전으로 옮겨져도 대표 마감은 확보 시각보다 뒤여야 저장된다
        p["expires_at"] = until = max(until, p["held_at"] + timedelta(microseconds=1))
    await conn.execute("update reservations set expires_at = %s where proposal_id = %s and status = 'HELD' and expires_at > %s", (until, pid, until))
    if p["status"] == "REP_PENDING" and p["rep_by"] > until:
        await conn.execute("update dispatch_context set rep_by = %s where proposal_id = %s", (until, pid))
        p["rep_by"] = until
    if attempt and attempt["expires_at"] > until:
        await conn.execute("update driver_requests set expires_at = %s where proposal_id = %s and attempt_no = %s and closed_at is null",
                           (until, pid, attempt["attempt_no"]))
        attempt["expires_at"] = until


def is_ours(p: dict) -> bool:
    """배차가 만료와 취소를 처리할 제안. 단독·일행 전용은 처음부터, 동승은 매칭이 지금 version을 넘긴 뒤부터다. 아직 넘기는 중이면 매칭이 닫는다."""
    return p["rep_by"] is None or p["status"] == "DRIVER_PENDING" and all(p["handoffs"])


def is_torn(p: dict) -> bool:
    """배차가 맡은 제안인데 기록이 어긋났는지. 이어 가지 않고 닫는다. expiry.HELD의 is_torn과 같은 기준이다.

    기사 요청은 1번부터 빠짐없이 이어지고 마지막 차례만 열려 있을 수 있다. 동승이면 인계 완료와 첫 요청이 함께 있어야 한다.
    수락은 확정과 함께 저장되므로, 아직 기사를 찾는 제안에 수락한 차례가 있을 수 없다.
    """
    attempts = p["attempts"]
    is_broken = [a["attempt_no"] for a in attempts] != list(range(1, len(attempts) + 1)) or any(a["closed_at"] is None for a in attempts[:-1])
    is_broken = is_broken or p["status"] == "DRIVER_PENDING" and any(a["decision"] == "ACCEPTED" for a in attempts)
    return is_ours(p) and (is_broken or p["rep_by"] is not None and not (attempts and p["handoffs"]))


def has_consent(p: dict) -> bool:
    """지금 대표가 지금 version에 직접 수락한 기록이 일행마다 있는지. 대표 동의가 필요 없는 제안이면 참."""
    def is_agreed(call_id: str, offer: dict) -> bool:
        return (offer["decision"] == "ACCEPTED" and call_id in p["agreed"] and offer["rep_id"] == p["calls"][call_id]["rep_id"]
                and rules.is_receipt(offer["reply_receipt"], p["proposal_id"], call_id, p["version"], offer["rep_id"], "ACCEPTED"))
    return p["rep_by"] is None or all(is_agreed(i, o) for i, o in p["offers"].items())


def open_attempt_of(p: dict) -> dict | None:
    return next((a for a in p["attempts"] if a["closed_at"] is None), None)


def leave_by_of(p: dict) -> datetime:
    """가장 오래 걷는 일행이 늦어도 출발해야 하는 시각. 딱 그 시각까지는 된다."""
    return p["pickup_at"] - timedelta(seconds=max(c["walk_seconds"] for c in p["snapshot"]["calls"].values()))


def need_of(p: dict) -> dict:
    need = {"proposal_id": p["proposal_id"], "zone_id": p["zone_id"], "pickup_at": p["pickup_at"],
            "seat_count": p["reservation"]["seat_count"], "is_pool": p["rep_by"] is not None}
    if "calls" in p:  # 차종 키가 없으면 규칙은 중형으로 보고, 호출들이 다르면 어떤 차도 고르지 않는다
        taxi_types = {(c.get("limits") or {}).get("taxi_type") for c in p["calls"].values()}
        need["taxi_type"] = taxi_types.pop() if len(taxi_types) == 1 else None
    return need


async def find_job_calls(conn: AsyncConnection, call_id: str) -> list[str]:
    """이 호출과 함께 아직 매칭의 답을 기다리는 호출들. 이 호출의 조건이 바뀌면 답이 와도 쓸 수 없다. lock을 얻고 부른다."""
    return [c["call_id"] for c in await rows(
        conn, "select call_id from calls where status = 'REQUESTED' and dispatch_job_id = (select job_id from dispatch_jobs"
        " join calls c on c.dispatch_job_id = job_id where c.call_id = %s and result_body is null) order by call_id", call_id)]


async def load_reservation(conn: AsyncConnection, job_id: str) -> tuple[reservation_hold.Fixed, reservation_hold.Call] | None:
    """예약 작업을 reservation_hold.decide에 넘길 값으로 읽고 호출을 잠근다. 예약 작업이 아니면 None이다. lock을 얻고 부른다."""
    job = await row(conn, "select request_body from dispatch_jobs where job_id = %s", job_id)
    if not job or "reservation" not in job["request_body"]:
        return None
    body = job["request_body"]
    sent, party, fixed = body["calls"][0], body["party_snapshots"][0], body["reservation"]
    call = (await load_calls(conn, [sent["call_id"]]))[sent["call_id"]]
    # 지금 호출을 쥔 제안이 먼저고, 없으면 이 작업이 마지막으로 만든 제안이다
    held = await row(
        conn, "select d.job_id, p.status, p.expires_at,"
        " exists (select 1 from driver_requests r where r.proposal_id = p.proposal_id and r.decision = 'ACCEPTED')"
        " or exists (select 1 from trip_parties t where t.accepted_proposal_id = o.proposal_id and t.call_id = o.call_id) as has_acceptance"
        " from offer_parties o join proposals p using (proposal_id) left join dispatch_context d using (proposal_id)"
        " where o.call_id = %s and (p.proposal_id = %s or d.job_id = %s)"
        " order by p.proposal_id is not distinct from %s desc, d.held_at desc limit 1",
        sent["call_id"], call["active_proposal_id"], job_id, call["active_proposal_id"])
    scheduled_at = datetime.fromisoformat(fixed["scheduled_at"])
    return (
        reservation_hold.Fixed(sent["call_id"], sent["version"], job_id, scheduled_at, scheduled_at - reservation_hold.LEAD,
                               datetime.fromisoformat(body["deadline"]), party["headcount"], party["taxi_type"], fixed["dispatch_generation"]),
        reservation_hold.Call(call["dispatch_job_id"], call["status"], call["version"], call["route_version"], call["policy_id"], call["rep_id"],
                              held and reservation_hold.Proposal(held["job_id"] or "", held["status"], held["expires_at"], held["has_acceptance"]),
                              call["dispatch_generation"], call["scheduled_at"]))


async def leave_job(conn: AsyncConnection, call_ids: list[str]) -> None:
    """쓸 수 없게 된 작업에서 빼내 마감을 기다리지 않고 다시 찾게 한다. 조건과 화면에 보이는 상태는 그대로다. 잠근 호출만 준다."""
    await conn.execute("update calls set dispatch_job_id = null, dispatch_generation = dispatch_generation + 1 where call_id = any(%s)", (call_ids,))


async def load_place(conn: AsyncConnection, zone_id: str, bay_id: str) -> dict | None:
    # 통제를 넣는 쪽은 부모 구역을 잠그므로 여기서 잠그면 확정과 통제 중 하나가 먼저 끝난다
    zone = await row(conn, "select zone_id, name, status, st_y(location::geometry) as lat, st_x(location::geometry) as lng, location::text as location"
                           " from zones where zone_id = %s for update", zone_id)
    policy = zone and await row(conn, "select * from dispatch_pickup_policy where zone_id = %s for update", zone_id)
    bay = policy and await row(conn, "select bay_id, bay_no, status from bays where bay_id = %s and zone_id = %s for update", bay_id, zone_id)
    entrance = await row(conn, "select name from entrances where zone_id = %s order by entrance_id limit 1", zone_id)
    return {**zone, "policy": policy, "bay": bay, "entrance": entrance["name"] if entrance else zone["name"]} if zone else None


async def find_block(conn: AsyncConnection, place: dict, start_at: datetime, end_at: datetime, now: datetime) -> str | None:
    if place["status"] != "OPEN" or not place["bay"] or place["bay"]["status"] != "OPEN":
        return "PLACE_CLOSED"
    # 뜻을 모르는 상태 값은 통제 중으로 본다
    blocked = await row(
        conn, "select 1 from zone_controls where zone_id = %s and status <> all(%s) and (ends_at is null or ends_at > %s)"
        " and (starts_at <= %s or tstzrange(starts_at, ends_at) && tstzrange(%s, %s)) limit 1",
        place["zone_id"], list(CONTROL_ENDED), now, now, start_at, end_at)
    return "ZONE_BLOCKED" if blocked else None


def members_of(call: dict) -> dict[str, str]:
    """어느 참여자 자리에 어느 회원이 있는지. 안에서 대조만 하고 응답·이벤트·견적에는 싣지 않는다."""
    return {x["participant_id"]: x["member_id"] for x in call["people"]}


def dropoffs_of(call: dict) -> dict[str, str]:
    return {x["participant_id"]: x["dropoff"] for x in call["people"]}


def basis_of(calls: dict[str, dict]) -> dict[str, dict]:
    """매칭 작업이 어느 회원과 하차 위치를 두고 만들어졌는지. 작업과 함께 안에만 남긴다."""
    return {i: {"members": members_of(c), "dropoffs": dropoffs_of(c)} for i, c in calls.items()}


def _member_ids(calls: dict[str, dict]) -> list[str]:
    return sorted(x["member_id"] for c in calls.values() for x in c["people"])


async def is_busy(conn: AsyncConnection, calls: dict[str, dict]) -> bool:
    """같은 회원이 두 일행에 있거나, 다른 제안·운행에 묶여 있는지."""
    return await is_double_booked(conn, calls) or bool(await find_member_holders(conn, calls))


async def find_member_holders(conn: AsyncConnection, calls: dict[str, dict]) -> set[str]:
    """이 회원들을 쥔 제안."""
    return {h["proposal_id"] for h in await rows(conn, "select proposal_id from dispatch_member_holds where member_id = any(%s)", _member_ids(calls))}


async def find_bay_holders(conn: AsyncConnection, bay_id: str, start_at: datetime, end_at: datetime) -> set[str]:
    """이 칸을 겹치는 시간에 쥔 제안."""
    return {r["proposal_id"] for r in await rows(
        conn, "select proposal_id from reservations where bay_id = %s and status <> 'RELEASED' and tstzrange(start_at, end_at) && tstzrange(%s, %s)",
        bay_id, start_at, end_at)}


async def is_double_booked(conn: AsyncConnection, calls: dict[str, dict]) -> bool:
    """같은 회원이 두 일행에 있거나 이미 운행에 있는지. 만료를 정리해도 풀리지 않는다."""
    members = _member_ids(calls)
    if len(set(members)) != len(members):
        return True
    return await row(
        conn, "select 1 from trip_passengers x join trip_parties y using (trip_party_id) join trips t using (trip_id) join party_members m using (participant_id)"
        " where m.member_id = any(%s) and y.left_at is null and t.status in ('ASSIGNED', 'IN_PROGRESS') and x.status not in ('ALIGHTED', 'NO_SHOW') limit 1",
        members) is not None


async def is_member_lost(conn: AsyncConnection, p: dict) -> bool:
    """이 제안이 자기 회원만 빠짐없이 쥐고 있지 않은지."""
    pid = p["proposal_id"]
    mine = {(x["member_id"], call_id, pid) for call_id, c in p["calls"].items() for x in c["people"]}
    held = await rows(conn, "select member_id, call_id, proposal_id from dispatch_member_holds where member_id = any(%s) or proposal_id = %s",
                      _member_ids(p["calls"]), pid)
    return {(h["member_id"], h["call_id"], h["proposal_id"]) for h in held} != mine


def is_same_route(plan: dict, shown: dict | None) -> bool:
    """제안에 적힌 경로가 shown과 같은지. 제안에는 화면에 쓸 값이 더 있어 shown에 있는 것만 본다. 읽을 수 없으면 다르다고 본다."""
    try:
        return bool(shown) and Candidate.model_validate({k: plan[k] for k in shown}) == Candidate.model_validate(shown)
    except (KeyError, TypeError, ValueError):
        return False


def is_shown_changed(p: dict) -> bool:
    """대표에게 보여 준 경로가 확보한 후보의 것과 다른지. 동승 제안은 매칭의 형식이라 같은 형식으로 읽어 정차·시각·인원·대기·우회를 모두 비교한다."""
    if p["rep_by"] is None:
        return p["shown_plan"] != p["route_plan"]
    return not is_same_route(p["shown_plan"], p["snapshot"].get("shown"))


def is_offer_changed(p: dict, now: datetime) -> bool:
    """대표에게 보여 준 경로·요금·상한이 확보할 때 검사한 견적과 같고, 그 견적이 지금도 규칙에 맞는지."""
    quote, plan = p["snapshot"]["quote"], p["route_plan"]
    if {i: tuple(o[k] for k in rules.OFFER) for i, o in p["offers"].items()} != rules.offers_of(p["calls"], quote, plan, p["pickup_at"]):
        return True
    if is_shown_changed(p) or datetime.fromisoformat(plan["pickup_at"]) != p["pickup_at"] or p["quote_id"] != quote["quote_id"]:
        return True
    candidate = {"candidate_id": plan["candidate_id"], "route_plan_id": plan["route_plan_id"], "route_plan_version": plan["version"], "route_plan": plan}
    return rules.check_quote(candidate, rules.fare_parties(p["calls"]), quote, now) is not None


def _is_comparable(saved: dict) -> bool:
    """확보 때 남긴 대조 기록이 다 있는지. 예전 판이 저장한 진행 중 제안에는 없을 수 있고, 지금 값으로 채우면 바뀐 것을 놓친다."""
    return ({"as_of", "location"} <= saved.keys() and (saved["as_of"] is not None or len(saved["calls"]) == 1)
            and all({"members", "requested_at", "wait_limit", "dropoffs"} <= was.keys() for was in saved["calls"].values()))


async def find_change(conn: AsyncConnection, p: dict, now: datetime, cost_version: str | None = None) -> str | None:
    """확보할 때와 달라진 조건. 없으면 None이다."""
    saved = p["snapshot"]
    if not _is_comparable(saved):
        return "SNAPSHOT_OUTDATED"
    for call_id, was in saved["calls"].items():
        call = p["calls"][call_id]
        if (call["status"] != "PROVISIONAL" or call["active_proposal_id"] != p["proposal_id"]
                or (call["version"], call["policy_id"]) != (was["version"], was["policy_id"])):
            return "CALL_CHANGED"
        if (call["route_version"] != was["party_route_version"] or call["rep_id"] != was["rep_id"]
                or [x["participant_id"] for x in call["people"]] != was["participants"] or members_of(call) != was["members"]
                or any(x["status"] != "ACTIVE" for x in call["people"])):
            return "PARTY_CHANGED"
        if call["wait_limit_at"] is None or not call["limits"] or (call["requested_at"], call["limits"]["wait_limit"]) != (
                datetime.fromisoformat(was["requested_at"]), was["wait_limit"]):
            return "MISSING_LIMIT"  # 최초 대기 한도를 설명할 수 없다. 앞당겨진 wait_limit_at은 마감을 줄여 따로 지킨다
        # 예약(#347)은 확보할 때의 승차 시각·차종·배차 세대를 함께 남긴다. 하나라도 달라졌으면 옛 조건으로 요청하거나 확정하지 않는다
        if "scheduled_at" in was and (call["scheduled_at"], call["limits"]["taxi_type"], call["dispatch_generation"]) != (
                datetime.fromisoformat(was["scheduled_at"]), was["taxi_type"], was["dispatch_generation"]):
            return "CALL_CHANGED"
        if now >= deadline_of(call):
            return "WAIT_EXPIRED"
        if dropoffs_of(call) != was["dropoffs"]:
            return "ROUTE_CHANGED"
    if error := rules.check_group(p["calls"], saved["seat_count"]):
        return error
    # 단독 예약의 ready_at은 탐색 시작이 아니라 승차 시각이라, 그 값이 그대로면 T 전에도 요청·수락한다
    searching = {i: c for i, c in p["calls"].items() if not (
        c.get("mode") == "SOLO" and c.get("scheduled_at") and c["limits"]["ready_at"] == c["scheduled_at"])}
    if not rules.is_ready(searching, saved["as_of"], now):
        return "NOT_READY"
    if error := rules.check_limits(p["calls"], {i: c["walk_seconds"] for i, c in saved["calls"].items()}, saved["route_plan"], now):
        return error
    if await is_member_lost(conn, p) or await is_double_booked(conn, p["calls"]):
        return "MEMBER_BUSY"
    if is_offer_changed(p, now):
        return "OFFER_CHANGED"
    if cost_version is not None and cost_version != saved["route_cost_version"]:
        return "COST_CHANGED"
    r = p["reservation"]
    end_at = p["pickup_at"] + timedelta(seconds=saved["stop_seconds"])
    if not r or (r["status"], r["bay_id"], r["seat_count"], r["start_at"], r["end_at"]) != (
            "HELD", saved["bay_id"], saved["seat_count"], p["pickup_at"], end_at):
        return "RESERVATION_LOST"
    policy = p["place"]["policy"]
    if (not policy or (policy["revision"], policy["pickup_point_id"], policy["stop_seconds"], p["place"]["location"]) != (
            saved["policy_revision"], saved["pickup_point_id"], saved["stop_seconds"], saved["location"])
            or p["pickup_at"] - timedelta(seconds=policy["cutoff_lead_seconds"]) != p["secure_by"]):
        return "POLICY_CHANGED"
    return await find_block(conn, p["place"], r["start_at"], r["end_at"], now)


DRIVERS = """
    select s.shift_id, s.driver_id, s.vehicle_id, s.duty_status, s.registration_id, d.name, d.approval_status, d.status as driver_status,
           d.is_pool_dispatch_enabled, v.status as vehicle_status, v.driver_id = s.driver_id as is_same_driver, v.model, v.color,
           v.capacity as vehicle_capacity, v.taxi_type = r.taxi_type and v.plate_number = r.plate as is_same_vehicle,
           r.plate, r.taxi_type, r.capacity, r.valid_from, r.valid_to,
           exists (select 1 from trips t join shifts x using (shift_id) where x.driver_id = s.driver_id and t.status in ('ASSIGNED', 'IN_PROGRESS')) as has_trip,
           (select q.proposal_id from driver_requests q where (q.driver_id = s.driver_id or q.vehicle_id = s.vehicle_id)
              and q.decision is null and q.closed_at is null limit 1) as asked_by,
           l.recorded_at, l.seq, l.zone_id, l.phase, l.arrived_at, st_y(l.position::geometry) as lat, st_x(l.position::geometry) as lng
      from shifts s join drivers d using (driver_id) join vehicles v using (vehicle_id) join registrations r using (registration_id)
      left join dispatch_presence l on l.shift_id = s.shift_id
           and not exists (select 1 from sessions z where z.driver_id = s.driver_id and z.revoked_at >= l.received_at)"""


async def load_drivers(conn: AsyncConnection) -> list[dict]:
    return await rows(conn, f"{DRIVERS} where s.offline_at is null order by s.shift_id")


async def lock_drivers(conn: AsyncConnection, shift_ids: list[str], is_all: bool = False) -> None:
    """근무를 바꾸는 심사 승인과 같은 순서(기사 → 근무)로 잠근다. is_all이면 후보가 될 수 있는 영업 중인 근무를 모두 잠근다."""
    if is_all:
        shift_ids = shift_ids + [s["shift_id"] for s in await rows(conn, "select shift_id from shifts where duty_status = 'ONLINE' and offline_at is null")]
    for table, key in (("drivers", "driver_id"), ("shifts", "shift_id"), ("vehicles", "vehicle_id"), ("registrations", "registration_id"),
                       ("dispatch_presence", "shift_id")):
        await conn.execute(f"select 1 from {table} where {key} in (select {key} from shifts where shift_id = any(%s)) order by {key} for update", (shift_ids,))


async def load_driver(conn: AsyncConnection, shift_id: str) -> dict:
    return await row(conn, f"{DRIVERS} where s.shift_id = %s", shift_id)


async def load_needs(conn: AsyncConnection, now: datetime, except_id: str | None = None, late: Collection[str] = ()) -> list[dict]:
    """차가 필요하지만 아직 요청을 열지 않은 다른 조. 요청 중인 차는 load_drivers의 asked_by로 이미 빠진다. late는 요청이 끝난 것으로 볼 제안이다."""
    return await rows(
        conn, "select p.proposal_id, x.zone_id, p.pickup_at, r.seat_count, x.rep_by is not null as is_pool,"
        " array(select driver_id from driver_requests q where q.proposal_id = p.proposal_id and driver_id is not null"
        f"   union select q.driver_id {REFUSED.format('array(select y.call_id from offer_parties y where y.proposal_id = p.proposal_id)')}) as tried,"
        " (select case when count(distinct coalesce(k.taxi_type, '')) = 1 then min(k.taxi_type) end from offer_parties o"
        "   left join call_conditions k using (call_id) where o.proposal_id = p.proposal_id) as taxi_type"
        " from proposals p join dispatch_context x using (proposal_id) join reservations r using (proposal_id)"
        " where p.status = any(%s) and p.expires_at > %s and p.proposal_id is distinct from %s and not exists"
        " (select 1 from driver_requests q where q.proposal_id = p.proposal_id and q.closed_at is null and q.proposal_id <> all(%s)) order by p.proposal_id",
        list(ACTIVE), now, except_id, list(late))


def find_edges(needs: list[dict], drivers: list[dict], supply: dict, now: datetime) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """조별로 태울 수 있는 근무와, 도착 시각을 몰라 판단하지 못한 근무."""
    edges, unknown = {}, {}
    for need in needs:
        found, reasons = rules.rank_drivers(need, drivers, supply, set(need.get("tried", ())), now)
        edges[need["proposal_id"]] = {d["shift_id"] for d in found}
        unknown[need["proposal_id"]] = {shift for shift, reason in reasons.items() if reason == "ETA_UNKNOWN"}
    return edges, unknown


async def emit(conn: AsyncConnection, type: str, scope: str, scope_id: str, data: dict, *key) -> None:
    """앱이 순서를 가릴 번호를 하나 올리고 같은 트랜잭션에 이벤트를 남긴다. key는 같은 사건을 가리키는 값이다."""
    table, column = {"CALL": ("calls", "call_id"), "SHIFT": ("shifts", "shift_id")}[scope]
    version = (await (await conn.execute(
        f"update {table} set state_version = state_version + 1 where {column} = %s returning state_version", (scope_id,))).fetchone())[0]
    await add_event(conn, type, scope, scope_id, data, version, ":".join(map(str, (type, *key, scope, scope_id))))


async def bump(conn: AsyncConnection, call_id: str) -> None:
    """알릴 이벤트가 없어도 앱이 본 상태가 옛것이 되게 한다."""
    await conn.execute("update calls set state_version = state_version + 1 where call_id = %s", (call_id,))


async def note_call(conn: AsyncConnection, call_id: str, before: str, after: str, reason: str | None, actor: str, at: datetime,
                    detail: str | None = None) -> None:
    await conn.execute("insert into call_events (call_id, before_status, after_status, reason, detail, actor, occurred_at) values (%s, %s, %s, %s, %s, %s, %s)",
                       (call_id, before, after, reason, detail, actor, at))


async def note(conn: AsyncConnection, p: dict, kind: str, actor: str, at: datetime, reason: str | None = None) -> None:
    for target in p["offers"]:
        await conn.execute("insert into dispatch_events (proposal_id, call_id, kind, actor, version, reason, created_at) values (%s, %s, %s, %s, %s, %s, %s)",
                           (p["proposal_id"], target, kind, actor, p["version"], reason, at))


async def close_attempt(conn: AsyncConnection, p: dict, attempt: dict, reason: str, at: datetime) -> None:
    """응답이 없던 시도를 닫는다. 결정은 비워 둔다."""
    if await change(conn, "update driver_requests set closed_at = %s, close_reason = %s where proposal_id = %s and attempt_no = %s"
                          " and closed_at is null and decision is null", at, reason, p["proposal_id"], attempt["attempt_no"]) != 1:
        raise DispatchLost(f"{p['proposal_id']}#{attempt['attempt_no']}")
    attempt |= {"closed_at": at, "close_reason": reason}
    await tell_request_closed(conn, p, attempt, reason)


async def tell_request_closed(conn: AsyncConnection, p: dict, attempt: dict, reason: str) -> None:
    await emit(conn, "dispatch.request_closed", "SHIFT", attempt["shift_id"],
               {"proposal_id": p["proposal_id"], "version": p["version"], "attempt_no": attempt["attempt_no"], "reason": reason},
               p["proposal_id"], p["version"], attempt["attempt_no"])


async def end_call(conn: AsyncConnection, call: dict, now: datetime, reason: str | None = None, actor: str = "SYSTEM", canceled: Canceled | None = None) -> str:
    """제안이나 운행에서 풀려난 호출의 다음 상태. canceled가 이 호출이면 취소로 끝낸다. 접수 시각과 마감, 동의한 상한은 건드리지 않는다."""
    detail = None
    if canceled and canceled.call_id == call["call_id"]:
        status, now, reason, detail, actor = "CANCELED", canceled.at, canceled.reason, canceled.detail, "CUSTOMER"
    else:
        until = deadline_of(call)
        status = "UNMATCHED" if until and now >= until else "REQUESTED"
    if await change(conn, "update calls set status = %s, active_proposal_id = null, dispatch_job_id = null, dispatch_generation = dispatch_generation + 1"
                          " where call_id = %s and status = %s and active_proposal_id is not distinct from %s",
                    status, call["call_id"], call["status"], call["active_proposal_id"]) != 1:
        raise DispatchLost(call["call_id"])
    await note_call(conn, call["call_id"], call["status"], status, reason, actor, now, detail)
    call |= {"status": status, "active_proposal_id": None, "dispatch_job_id": None}
    if status != "REQUESTED":  # 다시 찾는 호출은 잡아 둔 쿠폰과 포인트를 그대로 쓴다
        await return_benefits(conn, call["party_id"])
    return status


async def return_benefits(conn: AsyncConnection, party_id: str) -> None:
    """끝난 호출의 일행이 잡아 둔 쿠폰과 포인트를 돌려준다. 잡은 뒤에 일행에서 빠진 사람도 있어 초대 상태를 가리지 않는다."""
    for person in await rows(conn, "select participant_id from party_members where party_id = %s order by participant_id", party_id):
        await release_benefits(conn, person["participant_id"])


async def tell_unmatched(conn: AsyncConnection, call: dict) -> None:
    await emit(conn, "call.unmatched", "CALL", call["call_id"],
               {"call_id": call["call_id"], "call_status": "UNMATCHED", "wait_limit_at": utc_z(call["wait_limit_at"])}, call["call_id"])


async def release(conn: AsyncConnection, p: dict, reason: str, now: datetime, detail: str | None = None, canceled: Canceled | None = None) -> dict[str, str]:
    """이 제안이 잡은 칸·사람·호출만 푼다. {풀려난 호출: 다음 상태}를 준다. 제안의 상태는 보지 않으며, 다시 불러도 아무것도 바꾸지 않는다."""
    if attempt := open_attempt_of(p):
        await close_attempt(conn, p, attempt, reason, now)
    released = await change(conn, "update reservations set status = 'RELEASED' where proposal_id = %s and status = 'HELD'", p["proposal_id"])
    await conn.execute("delete from dispatch_member_holds where proposal_id = %s", (p["proposal_id"],))
    freed = {}
    for call_id, call in p["calls"].items():
        if call["active_proposal_id"] == p["proposal_id"]:
            freed[call_id] = await end_call(conn, call, now, detail or reason, canceled=canceled)
            if freed[call_id] == "UNMATCHED":
                await tell_unmatched(conn, call)
    if freed and released != 1:
        log.error("배차 제안 %s의 임시 예약이 %s건이었음", p["proposal_id"], released)
    if (freed or released) and reason in REP_REASONS and len(p["offers"]) == 2:
        await conn.execute("insert into dispatch_exclusions (call_lo, call_hi, proposal_id) values (%s, %s, %s) on conflict do nothing",
                           (*sorted(p["offers"]), p["proposal_id"]))
    return freed


async def close_proposal(conn: AsyncConnection, p: dict, reason: str, now: datetime, detail: str | None = None,
                         canceled: Canceled | None = None) -> bool:
    """배차가 맡은 제안(is_ours)을 닫고 푼다. 이미 끝난 제안이면 아무것도 바꾸지 않고 False다."""
    if await change(conn, "update proposals set status = 'CLOSED', close_reason = %s where proposal_id = %s and version = %s and status = any(%s)",
                    reason, p["proposal_id"], p["version"], list(ACTIVE)) != 1:
        return False
    p |= {"status": "CLOSED", "close_reason": reason}
    if detail == "HANDOFF_LOST":
        log.error("배차 제안 %s의 인계 기록과 기사 요청이 맞지 않아 닫음", p["proposal_id"])
    await note(conn, p, "CLOSED", "CUSTOMER" if canceled else "SYSTEM", now, detail or reason)
    for call_id, status in (await release(conn, p, reason, now, detail, canceled)).items():
        wait_limit_at = p["calls"][call_id]["wait_limit_at"]
        await emit(conn, "group.closed" if canceled else "dispatch.failed", "CALL", call_id,
                   {"proposal_id": p["proposal_id"], "close_reason": reason, "call_status": status,
                    "wait_limit_at": wait_limit_at and utc_z(wait_limit_at)}, p["proposal_id"], p["version"])
    return True


def area_of(address: str | None) -> str | None:
    """다른 일행과 기사에게는 동까지만 보인다. 주소 앞에서부터 이어지는 행정구역만 읽고, 도로 이름·번지·건물 이름이 나오면 멈춘다."""
    parts, found = (address or "").split(), []
    province = parts.pop(0) if parts and PROVINCE.fullmatch(parts[0]) else ""
    while parts and len(found) < 2 and DISTRICT.fullmatch(parts[0]):
        found.append(parts.pop(0))
    if found or province.startswith("세종"):  # 세종에는 시·군·구가 없다
        for level in (TOWN, VILLAGE):
            # 바로 뒤가 번지나 리가 아니면 건물 이름일 수 있어 넣지 않는다
            if parts and level.fullmatch(parts[0]) and (len(parts) == 1 or LOT.fullmatch(parts[1]) or level is TOWN and VILLAGE.fullmatch(parts[1])):
                found.append(parts.pop(0))
            else:
                break
    return " ".join(found[-2:]) or None


def pickup_of(place: dict) -> dict:
    return {"pickup_zone_id": place["zone_id"], "name": place["name"], "bay_id": place["bay"]["bay_id"], "bay_name": f"{place['bay']['bay_no']}번 칸",
            "lat": place["lat"], "lng": place["lng"]}
