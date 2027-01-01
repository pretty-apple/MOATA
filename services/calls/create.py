"""승객의 호출 접수. 멱등 키, 일행, 결제 준비, 호출을 한 트랜잭션에 저장한다.

잠금 순서: 일행 → 참여자 → 경로 → 회원 → 세션 → 동행자의 카드 → 결제 담당의 카드·혜택 → 희망 구역 → 요금 정책. 같은 종류는 ID 순이다.
배차에 실패한 예약을 이어서 부르면(parent_call_id) 원예약 하나에 하나만 저장하고, 늦게 온 신청에는 먼저 저장한 것을 돌려준다.
상태는 잠근 뒤에 확인하고, 잠금을 모두 얻은 뒤의 시각 하나로 다시 확인한다. 그 시각이 접수 시각이다.
"""
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request
from psycopg import AsyncConnection

from accounts.customer import call_restricted, has_active_call, unpaid_amount
from calls.follow_up import find_follow_up, follow_up_exists
from calls.schemas import CallIn, Place
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, ok, utc_z
from core.idempotency import fingerprint, once
from dispatch.repository import clock, row, rows

READY_MINUTES = (0, 5, 10)
READY_DELAY, READY_AHEAD = timedelta(seconds=10), timedelta(seconds=3)  # 앱이 시각을 정한 뒤 서버에 닿기까지 걸린 시간과, 앱의 시계가 조금 빠른 것만 봐준다
TAXI_TYPES = ("MEDIUM", "DELUXE")  # 서울 요금 정책(0015)에 요금이 있는 차종. 대형은 형식으로만 받는다
MAX_HEADCOUNT, MAX_POOL_HEADCOUNT = 4, 2
POOL_WAITS = (5, 10, 15, 20)
POOL_LIMITS = {"walk_limit": (3, 5, 7, 8, 10), "detour_limit": (3, 6, 10), "max_size": (2, 3)}
POOL_DEFAULTS = {"walk_limit": 8, "detour_limit": 10, "max_size": 3}
SAME_POINT = 1e-6  # 도 단위로 약 0.1m
UNUSED_ROUTES = ("DRAFT", "CANCELED", "EXPIRED")


def _invalid_condition() -> ApiError:
    return ApiError(422, "INVALID_CALL_CONDITION", "호출 조건을 확인해 주세요.")


def _not_eligible() -> ApiError:
    return ApiError(403, "POOL_NOT_ELIGIBLE", "일행 모두 본인 확인과 동승 동의를 마친 같은 성별이어야 합니다.")


def _not_my_group() -> ApiError:
    """없는 일행, 남의 일행, 대표가 아닌 일행은 답이 같다. 나누면 일행이 있는지가 드러난다."""
    return ApiError(403, "CALL_RESTRICTED", "이 일행으로는 호출할 수 없습니다.")


def _active_call() -> ApiError:
    return ApiError(409, "ACTIVE_CALL_EXISTS", "이미 진행 중인 호출이나 일행이 있습니다.")


async def create_call(request: Request, member_id: str, key: UUID, body: CallIn) -> dict:
    is_new = False
    async with db.connection() as conn:
        async def work():
            nonlocal is_new
            is_new = True
            data = await _create(conn, member_id, request.state.session_id, key, body)
            return ok(request, data, "호출 신청을 완료했습니다.")
        response = await once(conn, member_id, key, await fingerprint(request), work)
        if not is_new:
            await _check_login(conn, member_id, request.state.session_id)
        return response


async def _check_login(conn: AsyncConnection, member_id: str, session_id: str) -> None:
    """저장한 응답을 다시 줄 때 본다. 처음 응답을 그대로 주기로 했으므로 준비 시각이나 진행 중인 호출은 다시 따지지 않는다."""
    member = await row(conn, "select status from members where member_id = %s for share", member_id)
    if not member or member["status"] != "ACTIVE":
        raise unauthorized()
    expires_at = await _lock_session(conn, member_id, session_id)
    _check_session(expires_at, await clock(conn))


async def _create(conn: AsyncConnection, member_id: str, session_id: str, key: UUID, body: CallIn) -> dict:
    # 이미 이어진 예약이면 준비 시각이나 진행 중인 호출을 따지지 않는다. 그 진행 중인 호출이 돌려줄 결과다
    if follow_up_id := await _find_follow_up(conn, member_id, body):
        await _check_login(conn, member_id, session_id)
        return await _read_follow_up(conn, member_id, follow_up_id)
    _check_conditions(body, await clock(conn))
    group = await _lock_group(conn, member_id, body) if body.group_id else None
    members = await _lock_members(conn, {member_id, *(p["member_id"] for p in group["people"])} if group else {member_id})
    expires_at = await _lock_session(conn, member_id, session_id)
    now = await clock(conn)
    _check_session(expires_at, now)
    # 회원 줄을 기다리는 동안 같은 원예약의 다른 신청이 먼저 저장됐을 수 있다
    if follow_up_id := await _find_follow_up(conn, member_id, body):
        if members[member_id]["status"] != "ACTIVE":  # 그 사이에 정지된 회원에게는 주지 않는다
            raise unauthorized()
        return await _read_follow_up(conn, member_id, follow_up_id)
    await _check_members(conn, member_id, members, body.group_id, now)

    limits = await _find_limits(conn, member_id, body)
    if group:
        await _check_group(conn, group, members, body, limits["detour_limit"])
        limits["detour_limit"] = group["route"]["detour_limit"]  # 보내지 않았으면 일행이 확인한 경로의 값이다
        await _lock_companion_cards(conn, member_id, group["people"])
    elif body.mode == "EXTERNAL_POOL":  # 동의는 일행의 참여자에 남으므로, 일행 없이 온 신청에는 동의한 근거가 없다
        raise _not_eligible()
    if body.preferred_zone_id and not await row(conn, "select zone_id from zones where zone_id = %s and status = 'OPEN'", body.preferred_zone_id):
        raise _invalid_condition()

    if group:
        party_id, participant_id = body.group_id, group["rep"]["participant_id"]
        await _submit_group(conn, body)
    else:
        party_id, participant_id = await _add_party(conn, member_id, body)
    await _prepare_payment(conn, member_id, participant_id, body)
    if body.preferred_zone_id and not await row(conn, "select zone_id from zones where zone_id = %s and status = 'OPEN' for share", body.preferred_zone_id):
        raise _invalid_condition()
    policy_id = await _lock_policy(conn)
    # 잠금을 모두 얻은 뒤의 시각이다. 기다리는 동안 달라진 것이 있으면 여기서 전부 되돌린다
    now = await clock(conn)
    _check_session(expires_at, now)
    _check_conditions(body, now)
    await _check_members(conn, member_id, members, party_id, now)
    if not policy_id or await _find_policy(conn, now) != policy_id:
        raise LookupError("지금 쓸 요금 정책이 없거나, 둘 이상이거나, 기다리는 동안 바뀌었다")
    call = await _save_call(conn, f"{member_id}:{key}", party_id, policy_id, body, limits, now)
    return {"call_id": call["call_id"], "mode": body.mode, "status": call["status"], "origin": body.origin, "destination": body.destination,
            "headcount": body.headcount, "requested_at": utc_z(call["requested_at"]), "wait_limit_at": utc_z(call["wait_limit_at"]),
            "state_version": call["state_version"], **({"reservation_id": None} if body.parent_call_id else {})}


async def _find_follow_up(conn: AsyncConnection, member_id: str, body: CallIn) -> str | None:
    if not body.parent_call_id:
        return None
    return await find_follow_up(conn, member_id, body.parent_call_id, ("UNMATCHED",), must_be_reserved=True)


async def _read_follow_up(conn: AsyncConnection, member_id: str, call_id: str) -> dict:
    """먼저 저장한 후속. 다시 예약한 것이면 reservation_id가 있다. 상태는 지금 값이다."""
    call = await row(
        conn, "select c.call_id, c.mode, c.status, c.origin_name, c.origin_address, st_y(c.origin::geometry) as origin_lat, st_x(c.origin::geometry) as origin_lng,"
              " m.dropoff_name, m.dropoff_address, st_y(m.dropoff::geometry) as dropoff_lat, st_x(m.dropoff::geometry) as dropoff_lng, k.headcount,"
              " c.requested_at, c.wait_limit_at, c.state_version, c.reservation_id"
              " from calls c join call_conditions k using (call_id) join party_members m using (party_id)"
              " where c.call_id = %s and m.member_id = %s and m.role = 'REPRESENTATIVE'", call_id, member_id)
    if not call:
        raise follow_up_exists()
    origin, destination = ({"name": call[f"{at}_name"], "address": call[f"{at}_address"], "lat": call[f"{at}_lat"], "lng": call[f"{at}_lng"]}
                           for at in ("origin", "dropoff"))
    return {"call_id": call["call_id"], "mode": call["mode"], "status": call["status"], "origin": origin, "destination": destination,
            "headcount": call["headcount"], "requested_at": utc_z(call["requested_at"]), "wait_limit_at": utc_z(call["wait_limit_at"]),
            "state_version": call["state_version"], "reservation_id": call["reservation_id"]}


def _check_conditions(body: CallIn, now: datetime) -> None:
    ready_in = next((m for m in READY_MINUTES if -READY_DELAY <= body.ready_at - now - timedelta(minutes=m) <= READY_AHEAD), None)
    if ready_in is None:
        raise ApiError(400, "INVALID_REQUEST", "준비 시각을 확인해 주세요.")
    is_solo, is_pool = body.mode == "SOLO", body.mode == "EXTERNAL_POOL"
    is_allowed = (
        body.taxi_type in TAXI_TYPES and body.headcount <= MAX_HEADCOUNT and ready_in < body.wait_limit_minutes
        and (is_solo or body.taxi_type != "DELUXE")
        and (not body.via or is_solo and body.taxi_type == "MEDIUM")
        and not (is_solo and body.group_id)
        and (is_solo or not body.parent_call_id)
        and (body.payment_type == "CARD" or is_solo and body.taxi_type == "MEDIUM" and ready_in == 0)
        and (not is_pool or body.taxi_type == "MEDIUM" and body.gender_rule == "SAME_GENDER" and body.headcount <= MAX_POOL_HEADCOUNT
             and body.wait_limit_minutes in POOL_WAITS))
    if not is_allowed:
        raise _invalid_condition()


# --- 잠금

async def _lock_group(conn: AsyncConnection, member_id: str, body: CallIn) -> dict:
    """people은 초대를 수락한 사람만 담는다. 대표가 아닌 사람은 남의 일행을 잠그거나 기다리지 않도록 잠그기 전에 먼저 거른다."""
    if not await row(conn, "select participant_id from party_members join parties using (party_id) where party_id = %s and member_id = %s"
                           " and role = 'REPRESENTATIVE' and invite_status = 'ACCEPTED' and party_status = 'ACTIVE'", body.group_id, member_id):
        raise _not_my_group()
    party = await row(conn, "select party_id, route_version, st_y(origin::geometry) as lat, st_x(origin::geometry) as lng from parties"
                            " where party_id = %s and party_status = 'ACTIVE' for update", body.group_id)
    everyone = await rows(
        conn, "select participant_id, member_id, method_id, role, invite_status, confirmed_route_version, pool_consent_at,"
              " st_y(dropoff::geometry) as lat, st_x(dropoff::geometry) as lng from party_members where party_id = %s order by participant_id for update", body.group_id)
    people = [p for p in everyone if p["invite_status"] == "ACCEPTED"]
    reps = [p for p in people if p["role"] == "REPRESENTATIVE"]
    if not party or [p["member_id"] for p in reps] != [member_id]:
        raise _not_my_group()
    # 일행을 잠갔으므로 새 경로는 들어오지 못한다. 이미 있는 경로는 모두 잠가야 같은 버전이 둘인지, 더 새로운 버전이 있는지 알 수 있다
    routes = await rows(conn, "select route_plan_id, status, route_version, taxi_type, detour_limit, stops from route_plans where party_id = %s"
                              " order by route_plan_id for share", body.group_id)
    # 모르는 상태도 살아 있는 경로로 본다. 일행의 버전과 같거나 더 새로운 경로는 신청한 확정 경로 하나뿐이어야 한다
    current = [r for r in routes if r["route_version"] >= party["route_version"] and r["status"] not in UNUSED_ROUTES]
    is_confirmed = [(r["route_plan_id"], r["status"], r["route_version"]) for r in current] == [(body.route_plan_id, "CONFIRMED", party["route_version"])]
    return {"party": party, "people": people, "rep": reps[0], "route": current[0] if is_confirmed else None}


async def _lock_members(conn: AsyncConnection, member_ids: set[str]) -> dict[str, dict]:
    return {m["member_id"]: m for m in await rows(
        conn, "select member_id, status, phone_verified, identity_verified, gender from members where member_id = any(%s) order by member_id for update",
        sorted(member_ids))}


async def _lock_session(conn: AsyncConnection, member_id: str, session_id: str) -> datetime:
    """만료 시각을 준다. 잠근 세션은 트랜잭션이 끝날 때까지 폐기되거나 주인이 바뀌지 않으므로, 그 뒤에는 시각만 다시 보면 된다."""
    session = await row(conn, "select expires_at from sessions where session_id = %s and member_id = %s and revoked_at is null for share", session_id, member_id)
    if not session:
        raise unauthorized()
    return session["expires_at"]


async def _lock_companion_cards(conn: AsyncConnection, member_id: str, people: list[dict]) -> None:
    """대표의 카드는 결제 담당이 확인한다."""
    needed = {(p["method_id"], p["member_id"]) for p in people if p["member_id"] != member_id}
    found = await rows(conn, "select method_id, member_id from payment_methods where method_id = any(%s) and disabled_at is null order by method_id for share",
                       sorted(method_id for method_id, _ in needed if method_id))
    if not needed <= {(c["method_id"], c["member_id"]) for c in found}:
        raise ApiError(404, "PAYMENT_METHOD_NOT_FOUND", "일행의 결제 카드를 확인해 주세요.")


async def _lock_policy(conn: AsyncConnection) -> str | None:
    """잠그지 않으면 호출을 저장할 때 외래 키가 정책을 기다려, 마지막으로 확인한 시각이 지나 버린다.

    고르면서 잠그면 기다리는 사이 지워진 정책 대신 다음 순위를 잠그므로, 먼저 하나를 정하고 그 줄만 잠근다. 잠근 뒤에도 쓸 수 있는지는 부르는 쪽이 다시 본다.
    실제로 잠근 정책만 준다. 기다리는 사이 지우고 같은 ID로 다시 등록한 정책은 잠기지 않았는데도 ID가 같다.
    """
    policy_id = await _find_policy(conn, await clock(conn))
    if not policy_id:
        return None
    locked = await row(conn, "select policy_id from fare_policies where policy_id = %s for share", policy_id)
    return locked["policy_id"] if locked else None


async def _find_policy(conn: AsyncConnection, now: datetime) -> str | None:
    """fares/quotes.py가 예상 요금을 낼 때 고르는 정책과 같아야 한다. 맨 앞 순위가 둘 이상이면 고르지 않는다."""
    found = await rows(conn, "select policy_id from fare_policies where region = '서울' and fare_rule <> '{}' and valid_from <= %s"
                             " and (valid_to is null or valid_to > %s) order by valid_from desc, version desc fetch first 1 row with ties", now, now)
    return found[0]["policy_id"] if len(found) == 1 else None


# --- 확인

def _check_session(expires_at: datetime, now: datetime) -> None:
    if expires_at <= now:
        raise unauthorized()


async def _check_members(conn: AsyncConnection, member_id: str, members: dict[str, dict], party_id: str | None, now: datetime) -> None:
    """member_id는 신청한 사람, party_id는 지금 신청하는 일행이다. 아직 접수하지 않은 일행 가운데 이것 하나만 빼고 본다."""
    ids = list(members)
    is_restricted = await row(
        conn, "select sanction_id from sanctions where member_id = any(%s) and action in ('CALL_LIMIT', 'SUSPENSION') and status = 'ACTIVE'"
              " and (starts_at is null or starts_at <= %s) and (ends_at is null or ends_at > %s) limit 1", ids, now, now)
    if any(m["status"] != "ACTIVE" for m in members.values()):
        raise ApiError(403, "CALL_RESTRICTED", "호출 이용이 제한된 회원이 있습니다.")
    if is_restricted:
        raise await call_restricted(conn, member_id, now, "호출 이용이 제한된 회원이 있습니다.")
    is_in_other_party = await row(
        conn, "select m.participant_id from party_members m join parties p using (party_id) where m.member_id = any(%s) and m.invite_status = 'ACCEPTED'"
              " and p.party_status = 'ACTIVE' and p.party_id is distinct from %s and not exists (select 1 from calls c where c.party_id = p.party_id) limit 1",
        ids, party_id)
    if is_in_other_party or any([await has_active_call(conn, i) for i in ids]):
        raise _active_call()
    if any([await unpaid_amount(conn, i) for i in ids]):
        raise ApiError(409, "UNPAID_SHARE_EXISTS", "미결제 금액을 먼저 결제해 주세요.")


async def _find_limits(conn: AsyncConnection, member_id: str, body: CallIn) -> dict[str, int | None]:
    if body.mode == "SOLO":  # 함께 탈 조건이 없다. 보내와도 남기지 않는다
        return dict.fromkeys(POOL_LIMITS)
    limits = {"walk_limit": body.walk_limit_minutes, "detour_limit": body.detour_limit_minutes, "max_size": body.max_size}
    if body.mode == "PARTY_ONLY":
        return limits
    saved = await row(conn, "select walk_limit, detour_limit, max_size from ride_preferences where member_id = %s", member_id) or POOL_DEFAULTS
    limits = {name: saved[name] if value is None else value for name, value in limits.items()}
    if any(limits[name] not in choices for name, choices in POOL_LIMITS.items()) or limits["max_size"] <= body.headcount:
        raise _invalid_condition()
    return limits


async def _check_group(conn: AsyncConnection, group: dict, members: dict[str, dict], body: CallIn, detour_limit: int | None) -> None:
    people = group["people"]
    # 진행 중인 호출은 앞에서 걸렀으므로 여기서 나오는 것은 끝난 호출이다
    if len(people) != body.headcount or await row(conn, "select call_id from calls where party_id = %s", body.group_id):
        raise _invalid_condition()
    if not _is_same_route(group, body, detour_limit):
        raise ApiError(409, "ROUTE_VERSION_CONFLICT", "경로가 바뀌었습니다. 일행 모두 다시 확인해 주세요.")
    if body.mode == "EXTERNAL_POOL":
        is_verified = all(m["phone_verified"] and m["identity_verified"] for m in members.values())
        if not is_verified or len({m["gender"] for m in members.values()}) != 1 or any(p["pool_consent_at"] is None for p in people):
            raise _not_eligible()
    elif not all(m["phone_verified"] for m in members.values()):
        raise _invalid_condition()


def _is_same_route(group: dict, body: CallIn, detour_limit: int | None) -> bool:
    """일행 모두가 확인한 지금 경로로, 그 경로를 만든 조건 그대로 신청했는지."""
    party, route = group["party"], group["route"]
    return (route is not None and all(p["confirmed_route_version"] == party["route_version"] and p["lat"] is not None for p in group["people"])
            and _drops_everyone_once(route["stops"], group["people"])
            and _is_at(party, body.origin) and _is_at(group["rep"], body.destination)
            and route["taxi_type"] == body.taxi_type and detour_limit in (None, route["detour_limit"]))


def _drops_everyone_once(stops: Any, people: list[dict]) -> bool:
    """한 정차에 묶인 사람은 저장한 하차 위치도 같아야 한다. DB가 stops의 모양을 지켜 주지 않으므로 모르는 모양은 맞지 않는 경로로 본다."""
    if not isinstance(stops, list):
        return False
    groups = [stop.get("participant_ids") if isinstance(stop, dict) else None for stop in stops]
    if not all(isinstance(ids, list) and ids for ids in groups):
        return False
    dropped = [i for ids in groups for i in ids]
    if len(dropped) != len(people) or any(p["participant_id"] not in dropped for p in people):
        return False
    saved = {p["participant_id"]: p for p in people}
    # 한 사람을 기준으로 재면 양쪽 끝의 두 사람이 오차보다 멀 수 있어 모든 쌍을 본다
    return all(_is_near(saved[a], saved[b]["lat"], saved[b]["lng"]) for ids in groups for a in ids for b in ids)


def _is_near(saved: dict, lat: float, lng: float) -> bool:
    return abs(saved["lat"] - lat) < SAME_POINT and abs(saved["lng"] - lng) < SAME_POINT


def _is_at(saved: dict, place: Place) -> bool:
    return saved["lat"] is not None and _is_near(saved, place.lat, place.lng)


# --- 저장

def _point(place: Place) -> str:
    return f"SRID=4326;POINT({place.lng} {place.lat})"


async def _add_party(conn: AsyncConnection, member_id: str, body: CallIn) -> tuple[str, str]:
    """혼자 부른 호출은 함께 타는 사람이 있어도 신청한 사람만 참여자로 둔다."""
    party = await row(
        conn, "insert into parties (party_status, mode, origin, origin_name, origin_address, ready_at) values ('ACTIVE', %s, %s, %s, %s, %s) returning party_id",
        body.mode, _point(body.origin), body.origin.name, body.origin.address, body.ready_at)
    rep = await row(
        conn, "insert into party_members (party_id, member_id, role, invite_status, invite_seq, dropoff, dropoff_name, dropoff_address)"
              " values (%s, %s, 'REPRESENTATIVE', 'ACCEPTED', 1, %s, %s, %s) returning participant_id",
        party["party_id"], member_id, _point(body.destination), body.destination.name, body.destination.address)
    return party["party_id"], rep["participant_id"]


async def _submit_group(conn: AsyncConnection, body: CallIn) -> None:
    """동의한 시각은 건드리지 않는다. 답하지 않은 초대는 접수한 뒤에 수락할 수 없게 끝낸다."""
    await conn.execute("update parties set mode = %s, ready_at = %s where party_id = %s", (body.mode, body.ready_at, body.group_id))
    await conn.execute(
        "with ended as (update party_members set invite_status = 'EXPIRED' where party_id = %s and invite_status = 'PENDING' returning participant_id)"
        " insert into invitation_events (participant_id, action) select participant_id, 'EXPIRED' from ended", (body.group_id,))


async def _prepare_payment(conn: AsyncConnection, member_id: str, participant_id: str, body: CallIn) -> None:
    from payments import calls as payments  # 결제 담당의 코드다. 없으면 접수만 500으로 되돌리고 서버와 조회는 그대로 둔다
    await payments.prepare_payment(conn, member_id=member_id, participant_id=participant_id, payment_type=body.payment_type, method_id=body.method_id,
                                   coupon_id=body.coupon_id, point_amount=body.point_amount or 0)


async def _save_call(conn: AsyncConnection, request_key: str, party_id: str, policy_id: str, body: CallIn, limits: dict, now: datetime) -> dict:
    via = body.via
    call = await row(
        conn, "insert into calls (party_id, parent_call_id, policy_id, origin, origin_name, origin_address, mode, via, via_name, via_address, requested_at, wait_limit_at,"
              " payment_type, route_plan_id, version, state_version, request_key)"
              " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 1, %s)"
              " returning call_id, status, version, state_version, requested_at, wait_limit_at",
        party_id, body.parent_call_id, policy_id, _point(body.origin), body.origin.name, body.origin.address, body.mode, via and _point(via), via and via.name,
        via and via.address, now, now + timedelta(minutes=body.wait_limit_minutes), body.payment_type, body.route_plan_id, request_key)
    await conn.execute(
        "insert into call_conditions (call_id, zone_id, ready_at, headcount, taxi_type, gender_rule, max_size, walk_limit, wait_limit, detour_limit)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (call["call_id"], body.preferred_zone_id, body.ready_at, body.headcount, body.taxi_type, None if body.mode == "SOLO" else body.gender_rule,
         limits["max_size"], limits["walk_limit"], body.wait_limit_minutes, limits["detour_limit"]))
    return call
