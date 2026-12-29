"""접수 전 일행: 만들기, 받은 초대 조회, 제외·나가기.

잠금 순서: 일행 → 참여자(ID 순) → 회원 → 세션. 호출은 잠그지 않는다. 일행을 for update로 잡으면
calls를 넣는 쪽이 외래 키 때문에 기다리므로, 잠근 뒤 별도 문장으로 있는지만 보면 된다.
"""
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from psycopg import AsyncConnection
from pydantic import BaseModel, Field

from accounts.customer import has_active_call, lock_member
from core.auth import Customer, unauthorized
from core.db import db
from core.http import ApiError, Envelope, ok, text, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from dispatch.repository import clock, row, rows

router = APIRouter(prefix="/api/v1/customer", tags=["groups"])

Mode = Literal["PARTY_ONLY", "EXTERNAL_POOL"]
POINT = "st_setsrid(st_makepoint(%s, %s), 4326)::geography"


class Place(BaseModel):
    name: str
    address: str
    lat: float
    lng: float


class PlaceIn(Place):
    name: text(100)
    address: text(200)
    lat: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
    lng: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]


class GroupIn(BaseModel):
    mode: Mode
    origin: PlaceIn
    dropoff: PlaceIn


class GroupMember(BaseModel):
    participant_id: str
    display_name: str
    role: str
    invite_status: str
    dropoff: Place
    is_phone_verified: bool


class Group(BaseModel):
    group_id: str
    mode: str
    members: list[GroupMember]


class Invitation(BaseModel):
    invitation_id: str
    invite_status: str
    inviter_name: str
    mode: str
    origin: Place
    ready_at: str
    expires_at: str


class Removed(BaseModel):
    participant_id: str
    invite_status: str
    confirmed_count: int


async def _lock_login(conn: AsyncConnection, member_id: str, session_id: str) -> None:
    """회원과 세션을 잠그고, 잠금을 기다리는 사이에 로그아웃했거나 만료됐는지 다시 본다."""
    await lock_member(conn, member_id)
    session = await row(conn, "select revoked_at, expires_at from sessions where session_id = %s and member_id = %s for share", session_id, member_id)
    if not session or session["revoked_at"] or session["expires_at"] <= await clock(conn):
        raise unauthorized()


@router.post("/groups", status_code=201)
async def create_group(request: Request, user: Customer, key: IdempotencyKey, body: GroupIn) -> Envelope[Group]:
    async def work():
        await _lock_login(conn, user, request.state.session_id)
        if await has_active_call(conn, user) or await row(
                conn, "select 1 from party_members m join parties p using (party_id) where m.member_id = %s and m.invite_status = 'ACCEPTED'"
                " and p.party_status = 'ACTIVE' and not exists (select 1 from calls c where c.party_id = p.party_id) limit 1", user):
            raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 호출이나 일행이 있습니다.")
        member = await row(conn, "select name, phone_verified from members where member_id = %s", user)
        origin, dropoff = body.origin, body.dropoff
        party = await row(
            conn, f"insert into parties (party_status, mode, origin, origin_name, origin_address) values ('ACTIVE', %s, {POINT}, %s, %s) returning party_id",
            body.mode, origin.lng, origin.lat, origin.name, origin.address)
        me = await row(
            conn, "insert into party_members (party_id, member_id, role, invite_status, invite_seq, dropoff, dropoff_name, dropoff_address)"
            f" values (%s, %s, 'REPRESENTATIVE', 'ACCEPTED', 1, {POINT}, %s, %s) returning participant_id, role, invite_status",
            party["party_id"], user, dropoff.lng, dropoff.lat, dropoff.name, dropoff.address)
        return ok(request, {"group_id": party["party_id"], "mode": body.mode, "members": [
            {**me, "display_name": member["name"], "dropoff": dropoff, "is_phone_verified": member["phone_verified"]}]}, "일행 만들기를 완료했습니다.")

    async with db.connection() as conn, conn.transaction():
        try:
            return await once(conn, user, key, await fingerprint(request), work)
        finally:
            # 같은 키를 기다린 요청은 work를 거치지 않는다. 그 사이에 로그인이 끊겼으면 저장된 결과도 오류도 주지 않고 401로 바꾼다
            await _lock_login(conn, user, request.state.session_id)


# 로그인이 살아 있는지, 받은 사람인지, 열린 초대인지를 한 문장으로 읽어야 그 사이에 바뀐 상태가 섞이지 않는다.
# 줄이 없으면 로그인이 끊긴 것이고, 줄은 있는데 invitation_id가 없으면 이 회원의 초대가 아니다.
# is_open은 빈 값이 끼면 null이 되고, null도 닫힌 것으로 본다.
# now()는 잠금을 기다리기 전인 거래 시작에 멈춰 있다. 실행할 때의 시각을 한 번만 구해 세션과 초대의 기한을 같은 기준으로 본다
INVITATION = """
    with moment as materialized (select clock_timestamp() as checked_at)
    select i.invitation_id, i.invite_status, i.invite_expires_at, p.mode, p.ready_at, p.origin_name, p.origin_address,
           st_y(p.origin::geometry) as lat, st_x(p.origin::geometry) as lng, rep.name as inviter,
           p.party_status = 'ACTIVE' and i.invite_status = 'PENDING' and i.invite_expires_at > moment.checked_at
             and p.ready_at is not null and p.origin_name ~ '[^[:space:]]' and p.origin_address ~ '[^[:space:]]' and not st_isempty(p.origin::geometry)
             and rep.total = 1 and rep.is_active
             and not exists (select 1 from calls c where c.party_id = p.party_id) as is_open
      from moment
     cross join members me
      join sessions s on s.member_id = me.member_id and s.session_id = %s and s.revoked_at is null and s.expires_at > moment.checked_at
      left join (party_members i join parties p on p.party_id = i.party_id)
        on i.invitation_id = %s
       and (i.member_id = me.member_id
            or (i.member_id is null and i.invite_channel = 'PHONE' and me.phone_verified and i.invite_phone = me.phone))
     cross join lateral (
           select count(*) as total, min(u.name) as name, bool_and(u.status = 'ACTIVE') as is_active
             from party_members r join members u on u.member_id = r.member_id
            where r.party_id = i.party_id and r.role = 'REPRESENTATIVE' and r.invite_status = 'ACCEPTED') rep
     where me.member_id = %s and me.status = 'ACTIVE'"""


def _mask(name: str) -> str:
    return f"{name[0]}*" if len(name) > 1 else "*"


@router.get("/invitations/{invitation_id}")
async def read_invitation(request: Request, user: Customer, invitation_id: str) -> Envelope[Invitation]:
    async with db.connection() as conn:
        found = await row(conn, INVITATION, request.state.session_id, invitation_id, user)
    if not found:
        raise unauthorized()
    if not found["invitation_id"]:
        raise ApiError(404, "INVITATION_NOT_FOUND", "초대를 찾을 수 없습니다.")
    if not found["is_open"]:
        raise ApiError(410, "INVITATION_CLOSED", "만료되었거나 취소된 초대입니다.")
    return ok(request, {
        "invitation_id": found["invitation_id"], "invite_status": found["invite_status"], "inviter_name": _mask(found["inviter"]), "mode": found["mode"],
        "origin": {"name": found["origin_name"], "address": found["origin_address"], "lat": found["lat"], "lng": found["lng"]},
        "ready_at": utc_z(found["ready_at"]), "expires_at": utc_z(found["invite_expires_at"])}, "초대 내용 조회를 완료했습니다.")


async def _has_left(conn: AsyncConnection, participant_id: str) -> bool:
    """스스로 나간 참여자인지. 대표가 뺀 줄도 상태는 CANCELED라서 가장 늦은 이력으로 가린다.
    같은 시각의 이력이 여럿이면 앞뒤를 알 수 없으므로 모두 LEFT일 때만 인정한다. 이력이 없으면 근거가 없는 것이다."""
    latest = await rows(conn, "select action from invitation_events where participant_id = %s"
                              " and occurred_at = (select max(occurred_at) from invitation_events where participant_id = %s)", participant_id, participant_id)
    return bool(latest) and all(event["action"] == "LEFT" for event in latest)


async def _remove(conn: AsyncConnection, user: str, session_id: str, group_id: str, participant_id: str) -> int:
    """참여자를 빼고 남은 수락자 수를 준다. 이미 빠진 참여자면 아무것도 바꾸지 않는다. 권한 → 접수 여부 → 재시도 순으로 본다."""
    party = await row(conn, "select party_status from parties where party_id = %s for update", group_id)
    people = await rows(conn, "select participant_id, member_id, role, invite_status from party_members where party_id = %s"
                              " order by participant_id for update", group_id)
    await _lock_login(conn, user, session_id)
    is_requested = await row(conn, "select 1 from calls where party_id = %s", group_id)

    me = next((p for p in people if p["member_id"] == user), None)
    target = next((p for p in people if p["participant_id"] == participant_id), None)
    accepted = sum(p["invite_status"] == "ACCEPTED" for p in people)
    is_self = me is not None and me is target
    is_removed = target is not None and target["invite_status"] == "CANCELED"
    is_rep = me is not None and me["role"] == "REPRESENTATIVE"
    # 수락한 대표가 정확히 한 명일 때만 대표 권한이 있다
    reps = [p["participant_id"] for p in people if p["role"] == "REPRESENTATIVE" and p["invite_status"] == "ACCEPTED"]
    is_other_rep = target is not None and not is_self and target["role"] == "REPRESENTATIVE"
    not_member = ApiError(404, "MEMBER_NOT_FOUND", "제외하거나 나갈 수 있는 일행이 아닙니다.")

    if is_self and me["invite_status"] != "ACCEPTED":
        if not is_removed or not await _has_left(conn, participant_id):
            raise not_member
    elif not me or me["invite_status"] != "ACCEPTED":
        raise ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    elif (is_rep or not is_self) and (reps != [me["participant_id"]] or is_other_rep):
        raise ApiError(403, "NOT_GROUP_REPRESENTATIVE", "대표만 다른 일행을 제외할 수 있습니다.")
    if is_requested:
        raise ApiError(409, "GROUP_ALREADY_REQUESTED", "이미 호출을 접수한 일행입니다.")
    if is_removed:
        return accepted
    if party["party_status"] != "ACTIVE":
        raise ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    is_closing = is_self and is_rep
    is_anyone_left = any(p is not me and p["invite_status"] in ("ACCEPTED", "PENDING") for p in people)
    if not target or target["invite_status"] not in ("ACCEPTED", "PENDING") or (is_closing and is_anyone_left):
        raise not_member

    await conn.execute("update party_members set invite_status = 'CANCELED' where participant_id = %s", (participant_id,))
    # 기본값 now()는 잠금을 기다리기 전의 시각이라 이력의 앞뒤가 뒤집힐 수 있다
    await conn.execute("insert into invitation_events (participant_id, action, occurred_at) values (%s, %s, clock_timestamp())",
                       (participant_id, "LEFT" if is_self else "CANCELED"))
    if target["invite_status"] == "PENDING":
        return accepted
    # 타는 사람이 바뀌었으니 앞의 경로 확인과 동의는 효력이 없다. 저장된 경로(route_plans)는 이력으로 둔다
    await conn.execute("update party_members set confirmed_route_version = null, pool_consent_at = null, mixed_consent_at = null"
                       " where party_id = %s and (invite_status = 'ACCEPTED' or participant_id = %s)", (group_id, participant_id))
    await conn.execute("update parties set route_version = route_version + 1, party_status = %s where party_id = %s",
                       ("CANCELED" if is_closing else "ACTIVE", group_id))
    return accepted - 1


@router.delete("/groups/{group_id}/members/{participant_id}")
async def remove_member(request: Request, user: Customer, group_id: str, participant_id: str) -> Envelope[Removed]:
    async with db.connection() as conn, conn.transaction():
        confirmed = await _remove(conn, user, request.state.session_id, group_id, participant_id)
    return ok(request, {"participant_id": participant_id, "invite_status": "CANCELED", "confirmed_count": confirmed}, "일행 제외·나가기를 완료했습니다.")
