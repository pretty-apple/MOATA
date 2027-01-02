"""배차 전 외부 동승을 혼자 타기나 일행 전용으로 바꿀 때의 견적과 접수.

견적은 업무 표를 잠그거나 바꾸지 않고 Redis에만 짧게 남긴다. 접수는 잠근 뒤 같은 판정과 요금 계산을 다시 해, 동의한 금액보다 비싸지 않을 때만 받는다.
잠금 순서: 멱등 키 → 배차 공통 잠금 → 호출·일행·참여자·회원·조건 → 세션 → 경로 → 카드 → 희망 구역 → 요금 정책. 길찾기는 잠그기 전에 끝낸다.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from uuid import UUID, uuid4

from fastapi import Request
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from redis.exceptions import RedisError

from accounts.customer import call_restricted, unpaid_amount
from boarding.current import call_not_found
from calls import create
from calls.schemas import ConversionIn, ConversionQuery
from core.db import db
from core.http import ApiError, ok, utc_z
from core.idempotency import fingerprint, once
from core.redis import r
from dispatch import repository as repo
from dispatch.conversion_rules import judge
from dispatch.repository import clock, row, rows
from fares.estimates import FareRule, Leg, Party, quote_alone
from navigation import service as nav
from navigation.schemas import RouteIn, RoutePoint
from payments import calls as payments

log = logging.getLogger("uvicorn.error")

QUOTE_LIFE = timedelta(seconds=60)
# 자원이 묶여 있는지는 만료 대기 정리(dispatch.cancel.EXPIRED_WAITING)와 같은 기준으로 본다. 기한이 지났어도 소유한 쪽이 풀기 전이면 묶인 것이다
HELD = """
    select exists (select 1 from calls x where x.parent_call_id = c.call_id) as has_follow_up,
           exists (select 1 from offer_parties o join driver_requests q using (proposal_id)
                    where o.call_id = c.call_id and q.closed_at is null and q.decision is null) as has_driver_request,
           exists (select 1 from dispatch_member_holds h where h.call_id = c.call_id or h.member_id = any(%s))
             or exists (select 1 from offer_parties o join proposals p using (proposal_id) left join reservations r using (proposal_id)
                         where o.call_id = c.call_id and (p.status in ('HELD', 'REP_PENDING', 'DRIVER_PENDING') or r.status <> 'RELEASED')) as has_hold,
           exists (select 1 from trip_parties y where y.call_id = c.call_id and y.left_at is null) as has_trip
      from calls c where c.call_id = %s"""


class Plan(NamedTuple):
    """잠근 채 확인을 모두 마친 전환. at은 동의를 확인하고, 원호출이 끝나고, 새 호출이 접수되는 하나의 DB 시각이다."""
    call: dict
    route: dict | None
    member_id: str
    request_key: str
    target_mode: str
    deadline: datetime
    policy_id: str
    policy_version: int
    quote_id: str
    quote_expires_at: datetime
    confirmed_total: int  # 대표가 화면에서 보고 동의한 할인 전 총액
    total: int  # 잠근 뒤 다시 계산한 할인 전 총액과 대표 부담액. 동의한 견적보다 비싸지 않다
    mine: int
    at: datetime
    basis: dict  # 잠근 뒤 at으로 마지막에 통과한 판정의 근거(Verdict.basis)
    duration_seconds: int  # total과 mine을 계산한 길의 시간


class Issued(NamedTuple):
    """새로 낸 견적. data는 앱에 주는 응답이고 saved는 Redis에 남긴 것 그대로다."""
    data: dict
    saved: dict
    duration_seconds: int


def _changed() -> ApiError:
    return ApiError(409, "FARE_ESTIMATE_CHANGED", "예상 금액이 바뀌었습니다. 다시 확인해 주세요.")


def _route_conflict() -> ApiError:
    return ApiError(409, "ROUTE_VERSION_CONFLICT", "경로가 바뀌었습니다. 일행 모두 다시 확인해 주세요.")


def _unavailable() -> ApiError:
    return ApiError(503, "FARE_ESTIMATE_UNAVAILABLE", "지금은 예상 금액을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.")


# --- 견적

async def estimate(member_id: str, call_id: str, query: ConversionQuery) -> dict:
    return (await _issue(member_id, call_id, query)).data


async def _issue(member_id: str, call_id: str, query: ConversionQuery) -> Issued:
    async with db.connection() as conn, conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        call = await _read_call(conn, call_id)
        _check_representative(call, member_id)
        facts, now = await _read_facts(conn, call), await clock(conn)
        basis = _check_convertible(facts, member_id, query.target_mode, now)
        if query.route_plan_id not in (None, basis["conditions"]["route_plan_id"]):
            raise _route_conflict()
        await _read_policy(conn, now)  # 요금을 낼 수 없으면 길을 찾지 않는다. 견적에는 쓰지 않는다
    legs = await _drive(facts, query.target_mode, now)
    async with db.connection() as conn, conn.transaction():
        # 정책을 고른 뒤 그 요금을 읽기 전에 정책이 바뀌거나 지워져도, 고른 그대로의 ID, 버전, 요금을 쓰도록 한 스냅샷에서 읽는다
        await conn.execute("set transaction isolation level repeatable read, read only")
        now = await clock(conn)  # 길을 찾는 동안 흐른 시간도 견적의 기한과 최초 마감에 들어간다
        policy = await _read_policy(conn, now)  # 길을 찾는 사이 정책이 바뀌었으면 견적을 내는 지금의 정책으로 계산하고 남긴다
    _check_convertible(facts, member_id, query.target_mode, now)
    total, mine = _price(policy["rule"], call, query.target_mode, legs, now)
    quote_id, expires_at = f"cq_{uuid4().hex}", min(now + QUOTE_LIFE, basis["wait_limit_at"])
    saved = {"basis": _to_saved(facts, basis, policy, member_id), "total": total, "mine": mine,
             "calculated_at": _exact(now), "issued_at": _exact(now), "expires_at": _exact(expires_at)}
    await _save_quote(quote_id, saved, expires_at - now)
    is_party = query.target_mode == "PARTY_ONLY"
    data = {"target_mode": query.target_mode, "route_plan_id": basis["conditions"]["route_plan_id"], "route_version": basis["route_version"] if is_party else None,
            "total_fare_estimate_krw": total, "my_fare_estimate_krw": mine, "calculated_at": utc_z(now), "quote_id": quote_id, "expires_at": utc_z(expires_at)}
    return Issued(data, saved, sum(leg.seconds for leg in legs))


def _quote_key(quote_id: str) -> str:
    return f"conversion-quote:{quote_id}"


async def _save_quote(quote_id: str, quote: dict, left: timedelta) -> None:
    milliseconds = left // timedelta(milliseconds=1)
    if milliseconds <= 0:
        raise _wait_over()
    try:
        await r.set(_quote_key(quote_id), json.dumps(quote), px=milliseconds)
    except RedisError:
        log.exception("전환 견적을 저장하지 못함")
        raise _unavailable() from None


async def _load_quote(quote_id: str) -> dict | None:
    try:
        saved = await r.get(_quote_key(quote_id))
    except RedisError:
        log.exception("전환 견적을 읽지 못함")
        raise _unavailable() from None
    return json.loads(saved) if saved else None


def _exact(at: datetime) -> str:
    """앱에 주는 시각은 초까지지만, 서버끼리 대조할 때는 DB의 정밀도를 그대로 둔다."""
    return at.astimezone(timezone.utc).isoformat()


def _to_saved(facts: dict, basis: dict, policy: dict, member_id: str) -> dict:
    """견적을 낼 때와 접수할 때 같아야 하는 것 전부. Redis에서 읽은 값과 비교하므로 JSON을 거친 모양으로 준다."""
    names = ("call_id", "version", "state_version", "dispatch_generation", "rep_id", "participant_ids", "headcount", "target_mode", "route_version")
    return json.loads(json.dumps({
        **{name: basis[name] for name in names}, "member_id": member_id, "route_plan_id": basis["conditions"]["route_plan_id"],
        "ready_at": _exact(basis["conditions"]["ready_at"]), "wait_limit_at": _exact(basis["wait_limit_at"]),
        "policy_id": policy["policy_id"], "policy_version": policy["version"], "origin": facts["origin"], "stops": _stops_of(facts, basis["target_mode"])}))


# --- 판정에 쓰는 자료. 여기서는 잠그지 않는다

async def _read_call(conn: AsyncConnection, call_id: str) -> dict | None:
    """repository.load_calls와 같은 모양으로 잠그지 않고 읽는다."""
    call = await row(conn, "select c.*, p.route_version from calls c join parties p using (party_id) where c.call_id = %s", call_id)
    if call:
        call["limits"] = await row(conn, "select * from call_conditions where call_id = %s", call_id)
        call["people"] = await rows(
            conn, "select m.participant_id, m.member_id, m.role, m.invite_seq, u.status, u.phone_verified from party_members m join members u using (member_id)"
                  " where m.party_id = %s and m.invite_status = 'ACCEPTED' order by m.participant_id", call["party_id"])
        call["rep_id"] = next((p["participant_id"] for p in call["people"] if p["role"] == "REPRESENTATIVE"), None)
    return call


async def _read_history(conn: AsyncConnection, call: dict) -> list[dict]:
    """전환으로 이어진 부모들. 전환이 아닌 이유로 끝난 부모를 만나면 거기서 새 마감이 시작되므로 더 읽지 않는다."""
    history, seen, child = [], {call["call_id"]}, call
    while child["parent_call_id"] and child["parent_call_id"] not in seen:
        parent = await _read_call(conn, child["parent_call_id"])
        parent["ended"] = await row(
            conn, "select call_id, before_status, after_status, reason, occurred_at from call_events where call_id = %s and after_status = %s"
                  " and before_status is distinct from after_status order by occurred_at desc, event_no desc limit 1", parent["call_id"], parent["status"])
        history.append(parent)
        seen.add(parent["call_id"])
        if not parent["ended"] or parent["ended"]["reason"] != "MODE_CHANGED":
            break
        child = parent
    return history


async def _read_facts(conn: AsyncConnection, call: dict, is_locked: bool = False) -> dict:
    """judge가 보는 자료와 요금을 낼 위치. is_locked면 호출과 일행을 잠근 뒤이고, 경로도 잠근다."""
    more = {p["participant_id"]: p for p in await rows(
        conn, "select participant_id, method_id, confirmed_route_version, st_y(dropoff::geometry) as lat, st_x(dropoff::geometry) as lng"
              " from party_members where party_id = %s and invite_status = 'ACCEPTED'", call["party_id"])}
    call["people"] = [{**p, **more[p["participant_id"]]} for p in call["people"] if p["participant_id"] in more]  # 잠그기 전이면 그사이 빠졌을 수 있다
    origin = await row(conn, "select st_y(origin::geometry) as lat, st_x(origin::geometry) as lng from calls where call_id = %s", call["call_id"])
    held = await row(conn, HELD, [p["member_id"] for p in call["people"]], call["call_id"])
    return {"call": call, "history": await _read_history(conn, call), **held, "route": await _read_route(conn, call, is_locked),
            "origin": [origin["lat"], origin["lng"]]}


async def _read_route(conn: AsyncConnection, call: dict, is_locked: bool) -> dict | None:
    """이 호출을 접수한 지금의 확정 경로. 접수(calls.create)와 같이, 같거나 더 새로운 경로가 또 있으면 확정된 것으로 보지 않는다."""
    found = await rows(conn, "select route_plan_id, status, route_version, taxi_type, detour_limit, stops from route_plans where party_id = %s"
                             f" order by route_plan_id{' for share' if is_locked else ''}", call["party_id"])
    current = [x for x in found if x["route_version"] >= call["route_version"] and x["status"] not in create.UNUSED_ROUTES]
    people = call["people"]
    if (len(current) != 1 or current[0]["route_plan_id"] != call["route_plan_id"] or any(p["lat"] is None for p in people)
            or not create._drops_everyone_once(current[0]["stops"], people)):
        return None
    return {**current[0], "confirmed_ids": [p["participant_id"] for p in people if p["confirmed_route_version"] == call["route_version"]]}


async def _read_policy(conn: AsyncConnection, now: datetime) -> dict:
    policy_id = await create._find_policy(conn, now)
    if not policy_id:
        raise _unavailable()
    found = await row(conn, "select policy_id, version, fare_rule from fare_policies where policy_id = %s", policy_id)
    if not found:  # 접수는 문장마다 새로 보므로, 고른 정책이 그사이 지워졌을 수 있다
        raise _unavailable()
    try:
        return {**found, "rule": FareRule.model_validate(found["fare_rule"])}
    except ValidationError:
        log.error("요금 정책 %s를 읽을 수 없음", policy_id)
        raise _unavailable() from None


# --- 확인

def _check_representative(call: dict | None, member_id: str) -> None:
    """없는 호출과 남의 호출은 답이 같다. 대표가 여럿으로 어긋나 있으면 아무도 대표로 보지 않는다."""
    if not call or member_id not in [p["member_id"] for p in call["people"]]:
        raise call_not_found()
    if [p["member_id"] for p in call["people"] if p["role"] == "REPRESENTATIVE"] != [member_id]:
        raise ApiError(403, "NOT_CALL_REPRESENTATIVE", "일행 대표만 호출 방식을 바꿀 수 있습니다.")


def _wait_over() -> ApiError:
    return ApiError(409, "WAIT_LIMIT_ELAPSED", "대기 시간이 끝난 호출은 방식을 바꿀 수 없습니다.")


def _not_searching() -> ApiError:
    return ApiError(409, "CALL_NOT_SEARCHING", "상대를 찾는 중인 동승 호출만 바꿀 수 있습니다.")


def _check_convertible(facts: dict, member_id: str, target_mode: str, now: datetime) -> dict:
    """바꿀 수 있으면 근거를 준다. 판정의 상세 사유는 기록에만 남기고 앱에는 기존 오류로 바꿔 알린다."""
    _check_representative(facts["call"], member_id)
    verdict = judge(facts, member_id, target_mode, now)
    # 판정은 요금을 보지 않는다. 옛 자료에 준비 시각이나 하차 위치가 비어 있으면 요금을 낼 수 없다
    if verdict.allowed and verdict.basis["conditions"]["ready_at"] and all(p["lat"] is not None for p in facts["call"]["people"]):
        return verdict.basis
    log.info("호출 %s 전환 거절: %s", facts["call"]["call_id"], verdict.reason)
    if verdict.reason == "WAIT_EXPIRED":
        raise _wait_over()
    route = facts["route"]
    if verdict.reason == "TARGET_INELIGIBLE" and target_mode == "PARTY_ONLY" and (not route or len(route["confirmed_ids"]) != len(facts["call"]["people"])):
        raise _route_conflict()
    if verdict.allowed or verdict.reason == "TARGET_INELIGIBLE":
        raise create._invalid_condition()
    raise _not_searching()


def _check_quote(quote: dict | None, body: ConversionIn, call_id: str, member_id: str, now: datetime) -> None:
    """남의 견적, 다른 호출의 견적, 지난 견적은 답이 같다. 나누면 견적이 있는지가 드러난다."""
    asked = {"call_id": call_id, "member_id": member_id, "target_mode": body.target_mode, "route_plan_id": body.route_plan_id}
    if (not quote or any(quote["basis"][name] != value for name, value in asked.items()) or quote["total"] != body.confirmed_fare_estimate_krw
            or datetime.fromisoformat(quote["expires_at"]) <= now):
        raise _changed()


async def _check_people(conn: AsyncConnection, member_id: str, members: dict[str, dict], party_id: str, now: datetime) -> None:
    """접수(calls.create)와 같은 자격. 지금 바꾸는 호출 하나만 진행 중인 호출에서 뺀다."""
    ids = list(members)
    found = await row(
        conn, "select exists (select 1 from sanctions where member_id = any(%s) and action in ('CALL_LIMIT', 'SUSPENSION') and status = 'ACTIVE'"
              "   and (starts_at is null or starts_at <= %s) and (ends_at is null or ends_at > %s)) as is_restricted,"
              " exists (select 1 from party_members m join parties p using (party_id) left join calls c using (party_id)"
              "   where m.member_id = any(%s) and m.invite_status = 'ACCEPTED' and party_id <> %s"
              "   and (c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED') or c.call_id is null and p.party_status = 'ACTIVE')) as is_elsewhere",
        ids, now, now, ids, party_id)
    if any(m["status"] != "ACTIVE" for m in members.values()):
        raise ApiError(403, "CALL_RESTRICTED", "호출 이용이 제한된 회원이 있습니다.")
    if found["is_restricted"]:
        raise await call_restricted(conn, member_id, now, "호출 이용이 제한된 회원이 있습니다.")
    if found["is_elsewhere"]:
        raise create._active_call()
    if any([await unpaid_amount(conn, i) for i in ids]):
        raise ApiError(409, "UNPAID_SHARE_EXISTS", "미결제 금액을 먼저 결제해 주세요.")


# --- 요금. 견적과 접수가 함께 쓴다

def _stops_of(facts: dict, target_mode: str) -> list[list]:
    """내리는 순서대로 [내리는 사람들, 위도, 경도]. 같은 곳에서 내리는 일행은 확정 경로처럼 한 정차다."""
    call, people = facts["call"], {p["participant_id"]: p for p in facts["call"]["people"]}
    groups = [stop["participant_ids"] for stop in facts["route"]["stops"]] if target_mode == "PARTY_ONLY" else [[call["rep_id"]]]
    return [[ids, people[ids[0]]["lat"], people[ids[0]]["lng"]] for ids in groups]


async def _drive(facts: dict, target_mode: str, now: datetime) -> list[Leg]:
    """확정한 순서 그대로 한 번에 길을 찾고, 구간마다 실제로 타고 있는 사람을 적는다."""
    stops = _stops_of(facts, target_mode)
    lat, lng = facts["origin"]
    points = [RoutePoint(point_id="origin", lat=lat, lng=lng),
              *(RoutePoint(point_id=f"stop{i}", lat=lat, lng=lng) for i, (_, lat, lng) in enumerate(stops, 1))]
    route = await nav.calculate_route(RouteIn(depart_at=max(now, facts["call"]["limits"]["ready_at"]), origin=points[0], waypoints=points[1:-1],
                                              destination=points[-1]))
    if route.status == "NO_ROUTE":
        raise ApiError(422, "OUT_OF_SERVICE_AREA", "서비스 지역이 아닙니다.")
    if route.status != "OK" or len(route.legs) != len(stops):
        raise ApiError(503, "ROUTE_UNAVAILABLE", "지금은 경로를 계산할 수 없습니다. 잠시 뒤 다시 시도해 주세요.")
    aboard, legs = [i for ids, _, _ in stops for i in ids], []
    for leg, (ids, _, _) in zip(route.legs, stops):
        legs.append(Leg(leg.distance_meters, leg.duration_seconds, tuple(aboard)))
        aboard = [i for i in aboard if i not in ids]
    return legs


def _price(rule: FareRule, call: dict, target_mode: str, legs: list[Leg], now: datetime) -> tuple[int, int]:
    """할인 전 (총액, 대표 부담액). 대표가 어디까지 누구와 타는지로 나누며 인원수로 나누지 않는다."""
    taxi_type = call["limits"]["taxi_type"]
    if taxi_type not in rule.meters:
        raise _unavailable()
    riders = [p["participant_id"] for p in sorted(call["people"], key=lambda p: p["invite_seq"])] if target_mode == "PARTY_ONLY" else [call["rep_id"]]
    quote = quote_alone(Party(call["call_id"], rule, legs, riders, None), taxi_type, max(now, call["limits"]["ready_at"]))["parties"][0]
    return quote["pooled_estimate_krw"], next(s["estimate_krw"] for s in quote["shares"] if s["participant_id"] == call["rep_id"])


# --- 접수

async def convert(request: Request, member_id: str, call_id: str, key: UUID, body: ConversionIn) -> dict:
    is_new = False
    async with db.connection() as conn:
        async with conn.transaction():
            if not await row(conn, "select c.call_id from calls c join party_members m using (party_id)"
                                   " where c.call_id = %s and m.member_id = %s and m.invite_status = 'ACCEPTED'", call_id, member_id):
                raise call_not_found()

        async def work():
            nonlocal is_new
            is_new = True
            plan = await _prepare(conn, member_id, request.state.session_id, call_id, key, body)
            return ok(request, await _apply(conn, plan), "호출 방식 전환을 완료했습니다.")
        response = await once(conn, member_id, key, await fingerprint(request), work)
        if not is_new:
            await create._check_login(conn, member_id, request.state.session_id)
        return response


async def _prepare(conn: AsyncConnection, member_id: str, session_id: str, call_id: str, key: UUID, body: ConversionIn) -> Plan:
    """아무것도 쓰지 않고, 바꿔도 되는지 끝까지 확인한다."""
    # 권한과 견적을 먼저 거르고 길을 찾는다. 배차 전체를 세운 채로 몇 초 걸릴 수 있는 계산을 하지 않는다
    call = await _read_call(conn, call_id)
    _check_representative(call, member_id)
    quote, now = await _load_quote(body.quote_id), await clock(conn)
    _check_quote(quote, body, call_id, member_id, now)
    facts = await _read_facts(conn, call)
    basis = _check_convertible(facts, member_id, body.target_mode, now)
    if _to_saved(facts, basis, await _read_policy(conn, now), member_id) != quote["basis"]:
        raise _changed()
    legs = await _drive(facts, body.target_mode, now)

    await repo.lock(conn)
    together = await repo.find_job_calls(conn, call_id)  # 같은 작업의 호출도 ID 순으로 함께 잠근다. 정리는 배차의 몫이라 바꾸지 않는다
    ids = sorted({call_id, *together})
    # 끝난 호출을 잇는 재예약은 회원을 잠근 뒤 원호출을 참조한다. 끝난 호출을 쥔 채 회원을 기다리면 서로 기다리게 된다.
    # load_calls는 회원까지 잠그므로, 같은 호출들을 같은 순서로 먼저 잠가 상태를 보고 거절한다
    locked = await rows(conn, "select call_id, status from calls where call_id = any(%s) order by call_id for update", ids)
    if {c["call_id"]: c["status"] for c in locked}.get(call_id) != "REQUESTED":
        _check_representative(await _read_call(conn, call_id), member_id)
        raise _not_searching()
    call = (await repo.load_calls(conn, ids))[call_id]
    _check_representative(call, member_id)
    members = await create._lock_members(conn, {p["member_id"] for p in call["people"]})
    login_until = await create._lock_session(conn, member_id, session_id)
    facts = await _read_facts(conn, call, is_locked=True)
    await create._lock_companion_cards(conn, "", call["people"])  # 뺄 사람이 없으므로 대표의 카드까지 모두 본다
    zone_id = call["limits"] and call["limits"]["zone_id"]
    if zone_id and not await row(conn, "select zone_id from zones where zone_id = %s and status = 'OPEN' for share", zone_id):
        raise create._invalid_condition()
    policy_id = await create._lock_policy(conn)

    # 잠금을 모두 얻은 뒤의 시각이다. 이 뒤로는 기다리지 않으므로 이 시각 하나로 기한, 자격, 요금을 정하고 그대로 접수 시각으로 쓴다
    now = await clock(conn)
    create._check_session(login_until, now)
    _check_quote(quote, body, call_id, member_id, now)
    basis = _check_convertible(facts, member_id, body.target_mode, now)
    await _check_people(conn, member_id, members, call["party_id"], now)
    policy = await _read_policy(conn, now)
    if policy["policy_id"] != policy_id or _to_saved(facts, basis, policy, member_id) != quote["basis"]:
        raise _changed()
    total, mine = _price(policy["rule"], call, body.target_mode, legs, now)
    if total > quote["total"] or mine > quote["mine"]:
        raise _changed()
    return Plan(
        call=call, route=facts["route"] if body.target_mode == "PARTY_ONLY" else None, member_id=member_id, request_key=f"{member_id}:{key}",
        target_mode=body.target_mode, deadline=basis["wait_limit_at"], policy_id=policy_id, policy_version=policy["version"], quote_id=body.quote_id,
        quote_expires_at=datetime.fromisoformat(quote["expires_at"]), confirmed_total=body.confirmed_fare_estimate_krw, total=total, mine=mine, at=now, basis=basis,
        duration_seconds=sum(leg.seconds for leg in legs))


async def _apply(conn: AsyncConnection, plan: Plan) -> dict:
    """배차(B)가 진행 중인 작업·점유 정리와 새 호출의 공통 마감·커밋 후 소비를 제공할 때까지 닫아 둔다.

    그 전에 _accept만 실행하면 원호출의 작업이 남고 새 호출은 아무도 찾지 않는다. 오류를 내므로 키를 포함해 아무것도 저장되지 않는다.
    """
    raise ApiError(503, "DISPATCH_UNAVAILABLE", "지금은 배차를 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.")


async def _accept(conn: AsyncConnection, plan: Plan) -> dict:
    """원호출을 끝내고 후속 호출을 접수한다. _prepare의 잠금과 같은 트랜잭션에서만 부르며, 배차의 정리와 소비는 여기에 없다."""
    await _end_original(conn, plan)
    return await _open_successor(conn, plan)


async def _end_original(conn: AsyncConnection, plan: Plan) -> None:
    old, at = plan.call, plan.at
    await repo.end_call(conn, old, at, canceled=repo.Canceled(old["call_id"], "MODE_CHANGED", None, at))  # 잡아 둔 혜택도 돌려준다
    await repo.bump(conn, old["call_id"])


async def _open_successor(conn: AsyncConnection, plan: Plan) -> dict:
    """_end_original과 같은 트랜잭션, 같은 plan.at으로 부른다. 두 시각이 다르면 최초 마감을 물려받은 것으로 보지 않는다."""
    old, at = plan.call, plan.at
    party = await row(conn, "insert into parties (party_status, mode, origin, origin_name, origin_address, ready_at, route_version)"
                            " select 'ACTIVE', %s, origin, origin_name, origin_address, ready_at, route_version from parties where party_id = %s returning party_id",
                      plan.target_mode, old["party_id"])
    new_ids = {}
    for p in sorted(old["people"], key=lambda p: p["invite_seq"]):
        # 외부 동승 동의는 새 방식에 쓰지 않으므로 옮기지 않는다
        made = await row(
            conn, "insert into party_members (party_id, member_id, role, invite_status, invite_seq, invite_channel, invite_phone, invite_expires_at, replied_at,"
                  " confirmed_route_version, method_id, dropoff, dropoff_name, dropoff_address)"
                  " select %s, member_id, role, 'ACCEPTED', invite_seq, invite_channel, invite_phone, invite_expires_at, replied_at,"
                  " confirmed_route_version, method_id, dropoff, dropoff_name, dropoff_address from party_members where participant_id = %s returning participant_id",
            party["party_id"], p["participant_id"])
        new_ids[p["participant_id"]] = made["participant_id"]
    route_plan_id = await _copy_route(conn, plan.route, party["party_id"], new_ids) if plan.route else None
    rep = next(p for p in old["people"] if p["participant_id"] == old["rep_id"])
    await payments.prepare_payment(conn, member_id=plan.member_id, participant_id=new_ids[old["rep_id"]], payment_type=old["payment_type"],
                                   method_id=rep["method_id"], coupon_id=None, point_amount=0)

    call = await row(
        conn, "insert into calls (party_id, policy_id, origin, origin_name, origin_address, mode, requested_at, wait_limit_at, payment_type, route_plan_id,"
              " version, state_version, request_key, parent_call_id, fare_est)"
              " select %s, %s, origin, origin_name, origin_address, %s, %s, %s, payment_type, %s, 1, 1, %s, call_id, %s from calls where call_id = %s"
              " returning parent_call_id as previous_call_id, call_id, mode, status",
        party["party_id"], plan.policy_id, plan.target_mode, at, plan.deadline, route_plan_id, plan.request_key, plan.total, old["call_id"])
    # 접수(calls.create)처럼 혼자 타기에는 함께 탈 조건을 남기지 않는다. 대기 분은 최초에 동의한 값이고 마감은 calls.wait_limit_at이 정한다
    await conn.execute(
        "insert into call_conditions (call_id, zone_id, ready_at, headcount, taxi_type, walk_limit, wait_limit, detour_limit)"
        " select %s, zone_id, ready_at, headcount, taxi_type, case when %s::boolean then walk_limit end, wait_limit, %s from call_conditions where call_id = %s",
        (call["call_id"], plan.route is not None, plan.route and plan.route["detour_limit"], old["call_id"]))
    return call  # 공개하는 것은 이 네 칸뿐이다. 시각, 순번, 금액은 앱이 새 호출을 조회해 본다


async def _copy_route(conn: AsyncConnection, route: dict, party_id: str, new_ids: dict[str, str]) -> str:
    """모두가 확인한 정차 순서와 내용은 그대로 두고 참여자 ID만 새 일행의 것으로 바꾼다."""
    stops = [{**stop, "participant_ids": [new_ids[i] for i in stop["participant_ids"]]} for stop in route["stops"]]
    made = await row(
        conn, "insert into route_plans (party_id, status, is_recommended, route_version, taxi_type, detour_limit, duration_seconds, total_fare_est, stops)"
              " select %s, status, is_recommended, route_version, taxi_type, detour_limit, duration_seconds, total_fare_est, %s from route_plans"
              " where route_plan_id = %s returning route_plan_id", party_id, Jsonb(stops), route["route_plan_id"])
    return made["route_plan_id"]
