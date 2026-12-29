"""P06 경로. 일행 잠금 밖에서 실제 도로를 계산하고 잠근 뒤 출발지·참여자·버전을 다시 검사한다."""
import asyncio
from datetime import timedelta
from itertools import permutations
from typing import Annotated, Literal, Self

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from core.http import ApiError, text, utc_z
from dispatch.repository import clock, row, rows
from fares.estimates import Leg, Party, quote_alone
from fares.quotes import read_current_policy
from navigation import service as nav
from navigation.schemas import RouteIn, RoutePoint
from party import routes
from party.groups import _lock_login

MAX_PARTY, MAX_POOL_PARTY = 3, 2  # 외부 동승은 다른 일행이 탈 자리를 남긴다
REQUIRED_TERMS = ("SERVICE", "PRIVACY", "LOCATION")


class PlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_id: text(100)
    taxi_type: Literal["MEDIUM"]
    detour_limit_minutes: Annotated[int, Field(strict=True)]

    @model_validator(mode="after")
    def valid_limit(self) -> Self:
        if self.detour_limit_minutes not in (3, 6, 10):
            raise ValueError("우회 한도는 3·6·10분 중에서 고릅니다.")
        return self


class ConfirmationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route_version: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class OrderIn(ConfirmationIn):
    participant_ids: Annotated[list[text(100)], Field(min_length=1, max_length=3)] | None = None
    is_reset: StrictBool = False

    @model_validator(mode="after")
    def has_one_order(self) -> Self:
        if self.is_reset == (self.participant_ids is not None):
            raise ValueError("추천 복원 또는 새 순서 중 한 가지를 보냅니다.")
        return self


class StopOut(BaseModel):
    sequence: int
    participant_ids: list[str]
    name: str
    arrive_at: str
    detour_seconds: int
    fare_estimate_krw: int


class PlanOut(BaseModel):
    route_plan_id: str
    status: str
    route_version: int
    is_recommended: bool
    duration_seconds: int
    total_fare_estimate_krw: int
    my_fare_estimate_krw: int | None = None
    stops: list[StopOut]


class CurrentPlanOut(PlanOut):
    my_confirmed: bool
    confirmed_count: int
    total_count: int
    can_edit_stops: bool


def _invalid():
    return ApiError(400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")


def _conflict():
    return ApiError(409, "ROUTE_VERSION_CONFLICT", "경로가 바뀌었습니다. 다시 확인해 주세요.")


def _not_editable():
    return ApiError(409, "ROUTE_NOT_EDITABLE", "지금은 순서를 바꿀 수 없습니다.")


def _not_found():
    return ApiError(404, "ROUTE_PLAN_NOT_FOUND", "경로를 찾을 수 없습니다.")


def _unavailable():
    return ApiError(503, "ROUTE_UNAVAILABLE", "지금은 경로를 계산할 수 없습니다. 잠시 뒤 다시 시도해 주세요.")


def _check_size(mode, accepted):
    if accepted > (MAX_POOL_PARTY if mode == "EXTERNAL_POOL" else MAX_PARTY):
        raise ApiError(409, "GROUP_FULL", "함께 탈 수 있는 인원을 넘었습니다.")


async def _check_terms(conn, member_ids):
    """회원마다 약관별 마지막 이력이 모두 동의여야 한다. 같은 시각이면 action이 뒤인 쪽(철회)을 따른다."""
    agreed = await row(conn, """
        select count(*) total from (
            select distinct on (member_id, terms_code) action from consent_events
             where member_id = any(%s) and terms_code = any(%s)
             order by member_id, terms_code, occurred_at desc, action desc) latest
         where action = 'AGREED'""", member_ids, list(REQUIRED_TERMS))
    if agreed["total"] != len(set(member_ids)) * len(REQUIRED_TERMS):
        raise ApiError(403, "REQUIRED_TERMS_NOT_AGREED", "일행 모두 필수 약관에 동의해야 합니다.")


def _points(party, people):
    coords, stops, riders = {}, {}, []
    for p in people:
        pos = (p["lat"], p["lng"])
        if None in pos or pos == (party["lat"], party["lng"]) or not p["dropoff_name"]:
            raise _invalid()
        stop_id = coords.setdefault(pos, f"s{len(coords) + 1}")
        stops.setdefault(stop_id, p)
        riders.append(routes.Rider(p["participant_id"], party["party_id"], stop_id))
    return stops, riders


def _ordered_stops(riders, participant_ids):
    if len({r.stop_id for r in riders}) < 2:
        raise _not_editable()
    if participant_ids is None:
        return None
    by_id = {r.member_id: r.stop_id for r in riders}
    if sorted(participant_ids) != sorted(by_id):
        raise _invalid()
    chosen = []
    for pid in participant_ids:
        s = by_id[pid]
        if not chosen or chosen[-1] != s:
            if s in chosen:  # 같은 정차의 승객을 둘로 쪼갤 수 없다.
                raise _invalid()
            chosen.append(s)
    return tuple(chosen)


async def _travel(party, stops, at, order):
    points = {i: RoutePoint(point_id=i, lat=p["lat"], lng=p["lng"]) for i, p in {"start": party, **stops}.items()}

    # 경유 지점에서의 진입 방향·회전 제한까지 반영하도록 한 순서를 한 번에 길찾기한다.
    async def drive(seq):
        request = RouteIn(depart_at=at, origin=points["start"], waypoints=[points[i] for i in seq[:-1]], destination=points[seq[-1]])
        result = await nav.calculate_route(request)
        if result.status == "NO_ROUTE":
            return None
        if result.status != "OK" or len(result.legs) != len(seq) or any(
                (leg.from_, leg.to) != (a, b) or min(leg.distance_meters, leg.duration_seconds) < 0
                for leg, a, b in zip(result.legs, ("start", *seq), seq)):
            raise _unavailable()
        return result.legs

    sequences = [order] if order else list(permutations(stops))
    missing = set(stops) - {seq[0] for seq in sequences}
    calls = sequences + [(s,) for s in sorted(missing)]
    try:
        async with asyncio.timeout(nav.TIME_LIMIT_SECONDS):
            results = await asyncio.gather(*(drive(seq) for seq in calls))
            paths = [(seq, legs) for seq, legs in zip(sequences, results) if legs]
            # 첫 구간은 직행 시간이다. 경유 뒤에 막힌 순서에서는 첫 구간도 안 오므로 직행만 다시 묻는다.
            direct = {("start", seq[0]): legs[0].duration_seconds for seq, legs in zip(calls, results) if legs}
            retry = [s for s in stops if ("start", s) not in direct and (s,) not in calls]
            if paths and retry:
                singles = await asyncio.gather(*(drive((s,)) for s in retry))
                direct.update({("start", s): legs[0].duration_seconds for s, legs in zip(retry, singles) if legs})
    except TimeoutError:
        raise _unavailable() from None
    if not paths or len(direct) != len(stops):
        raise ApiError(422, "OUT_OF_SERVICE_AREA", "하차지까지의 경로를 찾을 수 없습니다.")
    return direct, paths


async def calculate(party, people, rule, at, taxi_type, limit_seconds, participant_ids, *, editing):
    stops, riders = _points(party, people)
    order = _ordered_stops(riders, participant_ids) if editing else None
    direct, paths = await _travel(party, stops, at, order)
    feasible = []
    for seq, legs in paths:
        times = {**direct, **{(leg.from_, leg.to): leg.duration_seconds for leg in legs}}
        try:
            route = routes.evaluate("start", riders, times, limit_seconds, seq)
        except routes.RouteError as e:
            if e.code == routes.DETOUR_LIMIT:
                continue
            raise _invalid() from e
        feasible.append((route, legs))
    if not feasible:
        raise ApiError(422, "DETOUR_LIMIT_EXCEEDED", "우회 한도 안에서 갈 수 있는 경로가 없습니다.")
    route, legs = min(feasible, key=lambda item: (item[0].total_seconds, item[0].order))

    # 제안 전에는 다른 일행이 아직 없으므로 이 일행만 탔을 때의 견적이다.
    invited = [r.member_id for r in riders]
    fare_legs = []
    aboard = invited.copy()
    for leg, stop in zip(legs, route.stops):
        fare_legs.append(Leg(leg.distance_meters, leg.duration_seconds, tuple(aboard)))
        aboard = [pid for pid in aboard if pid not in stop.member_ids]
    quote = quote_alone(Party(party["party_id"], rule, fare_legs, invited, None), taxi_type, at)["parties"][0]
    shares = {s["participant_id"]: s["estimate_krw"] for s in quote["shares"]}
    detours = {t.stop_id: t.detour_seconds for t in route.times}
    shown = [{"sequence": s.sequence, "participant_ids": list(s.member_ids), "name": stops[s.stop_id]["dropoff_name"],
              "arrive_at": utc_z(at + timedelta(seconds=s.arrival_seconds)), "detour_seconds": detours[s.stop_id],
              # 재호출 시 participant_ids 값은 바뀌지만 저장된 순서는 유지된다.
              "_amounts_krw": [shares[pid] for pid in s.member_ids],
              "fare_estimate_krw": sum(shares[pid] for pid in s.member_ids)} for s in route.stops]
    return {"duration_seconds": route.total_seconds, "total_fare_estimate_krw": quote["solo_estimate_krw"], "stops": shown}


async def _snapshot(conn, group_id, user, lock=False, *, confirming=False):
    suffix = " for update" if lock else ""
    party = await row(conn, "select party_id,party_status,mode,route_version,ready_at,st_y(origin::geometry) lat,st_x(origin::geometry) lng"
                            " from parties where party_id=%s" + suffix, group_id)
    if not party or party["party_status"] != "ACTIVE":
        raise ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    members = await rows(conn, "select participant_id,member_id,invite_seq,role,confirmed_route_version,dropoff_name,st_y(dropoff::geometry) lat,st_x(dropoff::geometry) lng"
                               " from party_members where party_id=%s and invite_status='ACCEPTED' order by participant_id" + suffix, group_id)
    if confirming:
        if sum(p["member_id"] == user for p in members) != 1:
            raise ApiError(403, "NOT_GROUP_MEMBER", "일행만 확인할 수 있습니다.")
        if sum(p["role"] == "REPRESENTATIVE" for p in members) != 1:
            raise _conflict()
    elif [p["member_id"] for p in members if p["role"] == "REPRESENTATIVE"] != [user]:
        raise ApiError(403, "NOT_GROUP_REPRESENTATIVE", "대표만 경로를 만들거나 바꿀 수 있습니다.")
    if party["mode"] == "SOLO" or await row(conn, "select 1 from calls where party_id=%s", group_id):
        raise _not_editable()
    _check_size(party["mode"], len(members))
    if party["lat"] is None:
        raise _invalid()
    current = await rows(conn, """
        select route_plan_id,route_version,status,is_recommended,taxi_type,detour_limit,stops from route_plans
         where party_id=%s and route_version >= %s and status not in ('EXPIRED','CANCELED') order by route_plan_id""" + suffix,
                         group_id, party["route_version"])
    if len(current) > 1 or current and current[0]["route_version"] != party["route_version"]:
        raise _conflict()
    return party, sorted(members, key=lambda p: (p["invite_seq"], p["participant_id"])), current[0] if current else None


async def _party_id(conn, plan_id):
    found = await row(conn, "select party_id from route_plans where route_plan_id=%s", plan_id)
    if not found:
        raise _not_found()
    return found["party_id"]


async def _verify(conn, people, user, session):
    ids = [p["member_id"] for p in people]
    accounts = await rows(conn, "select status, phone_verified from members where member_id=any(%s) order by member_id for update", ids)
    await _lock_login(conn, user, session)
    if len(accounts) != len(ids) or any(a["status"] != "ACTIVE" or not a["phone_verified"] for a in accounts):
        raise ApiError(403, "PHONE_VERIFICATION_REQUIRED", "휴대폰 인증을 먼저 해 주세요.")
    await _check_terms(conn, ids)


def _check_editable(party, current):
    if current["status"] not in ("DRAFT", "CONFIRMED") or party["mode"] != "PARTY_ONLY" or len(current["stops"]) < 2:
        raise _not_editable()


async def _can_edit_stops(conn, user, group_id, plan):
    """순서 변경(PATCH)의 조건을 잠그지 않고 미리 본다. 화면 안내용이고, 허용 여부는 PATCH가 잠근 뒤 다시 정한다."""
    try:
        party, people, current = await _snapshot(conn, group_id, user)
        if not current or any(current[name] != plan[name] for name in ("route_plan_id", "route_version")):
            return False
        _check_editable(party, current)
        _ordered_stops(_points(party, people)[1], None)
        ids = [p["member_id"] for p in people]
        await _check_terms(conn, ids)
    except ApiError:
        return False
    verified = await row(conn, "select count(*) total from members where member_id=any(%s) and status='ACTIVE' and phone_verified", ids)
    return verified["total"] == len(ids)


async def save(conn, user, session, body, plan_id=None):
    group_id = await _party_id(conn, plan_id) if plan_id else body.group_id
    party, people, current = await _snapshot(conn, group_id, user)
    if plan_id:
        if not current or current["route_plan_id"] != plan_id or party["route_version"] != body.route_version:
            raise _conflict()
        _check_editable(party, current)
        taxi_type, limit, order = current["taxi_type"], current["detour_limit"], body.participant_ids
    else:
        if current:  # 같은 버전의 다른 경로로 순서 변경의 버전 검사를 우회하지 않는다.
            raise _conflict()
        taxi_type, limit, order = body.taxi_type, body.detour_limit_minutes, None
    try:
        _, rule = await read_current_policy(conn)
    except LookupError:
        raise _unavailable() from None
    if taxi_type not in rule.meters:
        raise _unavailable()
    now = await clock(conn)
    at = max(now, party["ready_at"] or now)
    result = await calculate(party, people, rule, at, taxi_type, limit * 60, order, editing=bool(plan_id))

    if (party, people, current) != await _snapshot(conn, group_id, user, lock=True):
        raise _conflict()
    await _verify(conn, people, user, session)
    if plan_id:
        await conn.execute("update parties set route_version=route_version+1 where party_id=%s", (group_id,))
        saved = await row(conn, """
            update route_plans set status='DRAFT', route_version=route_version+1, is_recommended=%s, duration_seconds=%s, total_fare_est=%s, stops=%s
              where route_plan_id=%s and route_version=%s and status in ('DRAFT','CONFIRMED')
              returning route_plan_id,status,route_version,is_recommended""",
                          body.is_reset, result["duration_seconds"], result["total_fare_estimate_krw"], Jsonb(result["stops"]), plan_id, body.route_version)
        if not saved:
            raise _conflict()
    else:
        saved = await row(conn, """
            insert into route_plans (party_id,status,is_recommended,route_version,taxi_type,detour_limit,duration_seconds,total_fare_est,stops)
            values (%s,'DRAFT',true,%s,%s,%s,%s,%s,%s) returning route_plan_id,status,route_version,is_recommended""",
                          group_id, party["route_version"], taxi_type, limit, result["duration_seconds"], result["total_fare_estimate_krw"], Jsonb(result["stops"]))
    await conn.execute("update party_members set confirmed_route_version=null where party_id=%s and invite_status='ACCEPTED'", (group_id,))
    return await read(conn, user, saved["route_plan_id"])


async def check_replay(conn, user, session, plan_id, version):
    """저장해 둔 만들기·순서 변경 답을 다시 줘도 되는지. 지금도 대표이고 그 버전이 현재 경로일 때만 된다."""
    group_id = await _party_id(conn, plan_id)
    party, people, current = await _snapshot(conn, group_id, user, lock=True)
    if not current or current["route_plan_id"] != plan_id or party["route_version"] != version:
        raise _conflict()
    await _verify(conn, people, user, session)


async def confirm(conn, user, session, plan_id, body, *, replay=False):
    group_id = await _party_id(conn, plan_id)
    party, people, current = await _snapshot(conn, group_id, user, lock=True, confirming=True)
    version = body.route_version
    if (not current or current["route_plan_id"] != plan_id or party["route_version"] != version
            or current["status"] not in ("DRAFT", "CONFIRMED")):
        raise _conflict()
    await _verify(conn, people, user, session)
    me = next(p for p in people if p["member_id"] == user)
    if me["confirmed_route_version"] != version:
        if replay or current["status"] == "CONFIRMED":
            raise _conflict()
        await conn.execute("""
            update party_members set confirmed_route_version=%s
             where party_id=%s and participant_id=%s and member_id=%s and invite_status='ACCEPTED'""",
                           (version, group_id, me["participant_id"], user))
        me["confirmed_route_version"] = version
    everyone = all(p["confirmed_route_version"] == version for p in people)
    if current["status"] == "CONFIRMED" and not everyone:
        raise _conflict()
    if everyone and current["status"] == "DRAFT" and not replay:
        await conn.execute("""
            update route_plans set status='CONFIRMED'
             where route_plan_id=%s and route_version=%s and status='DRAFT'""", (plan_id, version))
    return await read(conn, user, plan_id)


def _for_viewer(result):
    # 과거 경로에 개인별 근거가 없으면 정차지 합계에서 역산하지 않는다.
    pid = result.pop("viewer_id")
    result["my_fare_estimate_krw"] = None
    for stop in result["stops"]:
        amounts = stop.pop("_amounts_krw", None)
        ids = stop["participant_ids"]
        if (pid in ids and isinstance(amounts, list) and len(amounts) == len(ids)
                and all(type(n) is int and n >= 0 for n in amounts)
                and sum(amounts) == stop["fare_estimate_krw"]):
            result["my_fare_estimate_krw"] = amounts[ids.index(pid)]
    return result


async def read(conn, user, plan_id):
    result = await row(conn, """
        select r.route_plan_id,r.status,r.route_version,r.is_recommended,r.duration_seconds,r.total_fare_est total_fare_estimate_krw,
               r.stops,(select m.participant_id from party_members m
                         where m.party_id=p.party_id and m.member_id=%s and m.invite_status='ACCEPTED') viewer_id
          from route_plans r join parties p using (party_id)
         where r.route_plan_id=%s and r.route_version=p.route_version and p.party_status='ACTIVE'
           and r.status not in ('EXPIRED','CANCELED')
           and not exists (select 1 from party_members m join members u using (member_id)
                            where m.party_id=p.party_id and m.invite_status='ACCEPTED' and u.status<>'ACTIVE')""", user, plan_id)
    if not result:
        raise _not_found()
    if not result["viewer_id"]:
        raise ApiError(403, "NOT_GROUP_MEMBER", "일행만 볼 수 있습니다.")
    return _for_viewer(result)


async def current_plan(conn, user, group_id):
    # 일행을 먼저 집계한다. 같은 버전의 경로가 두 개여도 인원수가 늘어나지 않는다.
    found = await rows(conn, """
        with participants as (
            select p.party_id, p.route_version party_version,
                   array_agg(m.participant_id) participant_ids,
                   max(m.participant_id) filter (where m.member_id=%s) viewer_id,
                   bool_and(u.status is not distinct from 'ACTIVE') accounts_active,
                   count(*) filter (where m.role='REPRESENTATIVE') representatives,
                   count(*) total_count,
                   count(*) filter (where m.confirmed_route_version=p.route_version) confirmed_count,
                   coalesce(bool_or(m.confirmed_route_version=p.route_version)
                            filter (where m.member_id=%s), false) my_confirmed
              from parties p join party_members m using (party_id)
              left join members u using (member_id)
             where p.party_id=%s and p.party_status='ACTIVE' and m.invite_status='ACCEPTED'
             group by p.party_id, p.route_version
        )
        select a.*, r.route_plan_id, r.route_version, r.status, r.is_recommended, r.duration_seconds,
               r.total_fare_est total_fare_estimate_krw, r.stops
          from participants a left join route_plans r
            on r.party_id=a.party_id and r.route_version>=a.party_version
           and r.status not in ('EXPIRED','CANCELED') and a.viewer_id is not null""", user, user, group_id)
    if not found:
        raise ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    plan = found[0]
    if not plan["viewer_id"]:
        raise ApiError(403, "NOT_GROUP_MEMBER", "일행만 볼 수 있습니다.")
    if not plan.pop("accounts_active") or plan["route_plan_id"] is None:
        raise _not_found()
    if (len(found) != 1 or plan.pop("representatives") != 1 or plan["route_version"] != plan.pop("party_version")
            or plan["status"] not in ("DRAFT", "CONFIRMED")
            or (plan["status"] == "CONFIRMED") != (plan["confirmed_count"] == plan["total_count"])):
        raise _conflict()
    stops = plan["stops"]
    if not isinstance(stops, list):
        raise _conflict()
    actual = []
    for stop in stops:
        ids = stop.get("participant_ids") if isinstance(stop, dict) else None
        if not isinstance(ids, list) or not ids or not all(isinstance(pid, str) for pid in ids):
            raise _conflict()
        actual.extend(ids)
    if sorted(actual) != sorted(plan.pop("participant_ids")):
        raise _conflict()
    plan.pop("party_id")
    return {**_for_viewer(plan), "can_edit_stops": await _can_edit_stops(conn, user, group_id, plan)}
