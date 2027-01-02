"""접수 전 일행: 만들기, 내 일행 찾기, 구성원 조회, 초대 만들기, 받은 초대 조회와 응답, 제외·나가기.

잠금 순서: 일행 → 참여자(ID 순) → 회원(ID 순) → 세션 → 카드. 호출은 잠그지 않는다. 일행을 for update로 잡으면
calls를 넣는 쪽이 외래 키 때문에 기다리므로, 잠근 뒤 별도 문장으로 있는지만 보면 된다.
"""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Header, Request
from psycopg import AsyncConnection
from pydantic import BaseModel, Field, StrictBool, field_validator

from accounts.customer import has_active_call, lock_member
from calls.schemas import UtcTime
from core.auth import Customer, unauthorized
from core.db import db
from core.http import ApiError, Envelope, ok, text, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from core.outbox import add_event
from dispatch.repository import clock, row, rows
from payments import calls as payments

router = APIRouter(prefix="/api/v1/customer", tags=["groups"])

Mode = Literal["PARTY_ONLY", "EXTERNAL_POOL"]
POINT = "st_setsrid(st_makepoint(%s, %s), 4326)::geography"
SEATS = {"PARTY_ONLY": 3, "EXTERNAL_POOL": 2}  # 대표를 넣은 수락자 수
REQUIRED_TERMS = {"SERVICE", "PRIVACY", "LOCATION"}
INVITE_URL = "moata-passenger://invitations/"  # 승객 앱의 초대 진입 화면(app.json의 scheme)
# 초대를 만들 때와 열 때, 내 일행을 찾을 때가 같은 기준으로 출발지를 본다. 빈 값이 끼면 null이 되고, null도 쓸 수 없는 것으로 본다
HAS_ORIGIN = "p.origin_name ~ '[^[:space:]]' and p.origin_address ~ '[^[:space:]]' and not st_isempty(p.origin::geometry)"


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
    ready_at: UtcTime | None = None

    @field_validator("ready_at", mode="before")
    @classmethod
    def require_z(cls, value: object) -> object:
        if value is not None and (not isinstance(value, str) or not value.endswith("Z")):
            raise ValueError("출발 예정 시각은 UTC Z 형식이어야 합니다.")
        return value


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


class CurrentGroup(BaseModel):
    group_id: str
    participant_id: str
    role: str
    mode: str
    origin: Place | None
    ready_at: str | None


class InviteIn(BaseModel):
    channel: Literal["PHONE"]
    phone: Annotated[str, Field(pattern=r"^010[0-9]{8}$")]


class CompanionInviteIn(BaseModel):
    channel: Literal["COMPANION"]
    participant_id: text(100)


class Companion(BaseModel):
    participant_id: str
    display_name: str


class Companions(BaseModel):
    items: list[Companion]


class Invited(BaseModel):
    invitation_id: str
    invite_status: str
    invite_url: str
    expires_at: str


class ListedMember(BaseModel):
    """이름과 인증 여부는 지금 이용할 수 있는 수락자만, 하차지는 본인만 채운다."""
    participant_id: str
    role: str
    display_name: str | None
    invite_status: str
    is_phone_verified: bool | None
    is_pool_agreed: bool | None
    dropoff: Place | None


class GroupMembers(BaseModel):
    group_id: str
    route_version: int
    confirmed_count: int
    members: list[ListedMember]


class Invitation(BaseModel):
    invitation_id: str
    invite_status: str
    inviter_name: str
    mode: str
    origin: Place
    ready_at: str
    expires_at: str


class DeclineIn(BaseModel):
    decision: Literal["DECLINED"]


class AcceptIn(BaseModel):
    decision: Literal["ACCEPTED"]
    dropoff: PlaceIn
    method_id: text(100)
    is_pool_agreed: StrictBool = False
    is_mixed_agreed: StrictBool = False


class Replied(BaseModel):
    participant_id: str
    group_id: str
    invite_status: str
    replied_at: str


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


async def _check_free(conn: AsyncConnection, member_id: str) -> None:
    """진행 중인 호출도, 접수를 기다리는 일행도 없어야 한다. 회원을 잠근 뒤에 부른다."""
    if await has_active_call(conn, member_id) or await row(
            conn, "select 1 from party_members m join parties p using (party_id) where m.member_id = %s and m.invite_status = 'ACCEPTED'"
            " and p.party_status = 'ACTIVE' and not exists (select 1 from calls c where c.party_id = p.party_id) limit 1", member_id):
        raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 호출이나 일행이 있습니다.")


@router.post("/groups", status_code=201)
async def create_group(request: Request, user: Customer, key: IdempotencyKey, body: GroupIn) -> Envelope[Group]:
    async def work():
        await _lock_login(conn, user, request.state.session_id)
        # 잠금을 기다린 뒤의 시각으로 본다. 저장된 결과를 다시 줄 때는 여기를 거치지 않으므로, 그사이 지난 시각이어도 처음 결과를 준다
        if body.ready_at and body.ready_at < await clock(conn):
            raise ApiError(400, "INVALID_REQUEST", "출발 시각이 이미 지났습니다.")
        await _check_free(conn, user)
        member = await row(conn, "select name, phone_verified from members where member_id = %s", user)
        origin, dropoff = body.origin, body.dropoff
        party = await row(
            conn, "insert into parties (party_status, mode, origin, origin_name, origin_address, ready_at)"
            f" values ('ACTIVE', %s, {POINT}, %s, %s, %s) returning party_id",
            body.mode, origin.lng, origin.lat, origin.name, origin.address, body.ready_at)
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


# 로그인과 내 일행을 한 문장으로 읽는다. 줄이 없으면 로그인이 끊긴 것이고, group_id가 없으면 접수를 기다리는 일행이 없는 것이다.
# 일행을 고르는 조건은 _check_free가 새 일행을 막는 조건과 같다. 옛 자료에 둘 이상 있어도 늘 같은 하나를 준다
CURRENT = f"""
    with moment as materialized (select clock_timestamp() as checked_at)
    select mine.*
      from moment
     cross join members me
      join sessions s on s.member_id = me.member_id and s.session_id = %s and s.revoked_at is null and s.expires_at > moment.checked_at
      left join lateral (
           select p.party_id as group_id, m.participant_id, m.role, p.mode, p.ready_at, p.origin_name, p.origin_address,
                  st_y(p.origin::geometry) as lat, st_x(p.origin::geometry) as lng, {HAS_ORIGIN} as has_origin
             from party_members m join parties p on p.party_id = m.party_id
            where m.member_id = me.member_id and m.invite_status = 'ACCEPTED' and p.party_status = 'ACTIVE'
              and not exists (select 1 from calls c where c.party_id = p.party_id)
            order by p.created_at desc, p.party_id desc, m.participant_id desc limit 1) mine on true
     where me.member_id = %s and me.status = 'ACTIVE'"""


@router.get("/groups/current")  # /groups/{group_id}가 생기면 그보다 위에 둔다. 아래에 두면 current를 일행 ID로 읽는다
async def read_current_group(request: Request, user: Customer) -> Envelope[CurrentGroup]:
    async with db.connection() as conn:
        found = await row(conn, CURRENT, request.state.session_id, user)
    if not found:
        raise unauthorized()
    group = None
    if found["group_id"]:
        origin = {"name": found["origin_name"], "address": found["origin_address"], "lat": found["lat"], "lng": found["lng"]}
        group = {**{name: found[name] for name in ("group_id", "participant_id", "role", "mode")},
                 "origin": origin if found["has_origin"] else None, "ready_at": found["ready_at"] and utc_z(found["ready_at"])}
    return ok(request, group, "현재 일행을 조회했습니다.")


# 로그인과 내 참여, 구성원을 한 문장으로 읽는다. 줄이 없으면 로그인이 끊긴 것이고, group_id가 없으면 진행 중인 일행이 아니고,
# my_id가 없으면 이 일행의 수락자가 아니다. 전화번호와 카드는 읽지 않고, 하차지는 본인 줄에서만 읽는다.
# 초대 기한은 화면에 초까지만 보이므로(utc_z) 조회, 응답, 목록 모두 초 아래를 버린 시각이 되는 순간 끝난 것으로 본다
MEMBERS = """
    with moment as materialized (select clock_timestamp() as checked_at)
    select p.party_id as group_id, mine.participant_id as my_id, m.participant_id, m.role, u.name, u.phone_verified,
           p.route_version, m.pool_consent_at is not null as is_pool_agreed,
           coalesce(u.status = 'ACTIVE', false) as is_active,
           case when m.invite_status = 'PENDING' and date_trunc('second', m.invite_expires_at) <= moment.checked_at then 'EXPIRED'
                else m.invite_status end as invite_status,
           own.dropoff_name, own.dropoff_address, st_y(own.dropoff::geometry) as lat, st_x(own.dropoff::geometry) as lng
      from moment
     cross join members me
      join sessions s on s.member_id = me.member_id and s.session_id = %s and s.revoked_at is null and s.expires_at > moment.checked_at
      left join parties p on p.party_id = %s and p.party_status = 'ACTIVE'
      left join party_members mine on mine.party_id = p.party_id and mine.member_id = me.member_id and mine.invite_status = 'ACCEPTED'
      left join party_members m on m.party_id = mine.party_id and m.invite_status in ('ACCEPTED', 'PENDING')
      left join members u on u.member_id = m.member_id
      left join party_members own on own.participant_id = m.participant_id and own.participant_id = mine.participant_id
     where me.member_id = %s and me.status = 'ACTIVE'
     order by m.invite_seq, m.participant_id"""


@router.get("/groups/{group_id}/members")
async def list_members(request: Request, user: Customer, group_id: str) -> Envelope[GroupMembers]:
    """수락한 사람만 본다. 대표에게는 제외할 수 있는 줄(기한이 지난 것까지 답을 기다리는 초대, 이용할 수 없게 된 수락자)도 상태와 ID만 준다."""
    async with db.connection() as conn:
        found = await rows(conn, MEMBERS, request.state.session_id, group_id, user)
    if not found:
        raise unauthorized()
    my_id = found[0]["my_id"]
    if not found[0]["group_id"]:
        raise ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    if not my_id:
        raise ApiError(403, "NOT_GROUP_MEMBER", "지금은 이 일행의 구성원이 아닙니다.")
    accepted =[m for m in found if m["invite_status"] == "ACCEPTED"]
    active = [m for m in accepted if m["is_active"]]
    # 제외할 권한과 같은 기준이다. 수락한 대표가 정확히 한 명이어야 한다
    is_rep = [m["participant_id"] for m in accepted if m["role"] == "REPRESENTATIVE"] == [my_id]

    def show(m: dict) -> dict:
        is_shown = m in active
        dropoff = {"name": m["dropoff_name"], "address": m["dropoff_address"], "lat": m["lat"], "lng": m["lng"]}
        return {"participant_id": m["participant_id"], "role": m["role"], "invite_status": m["invite_status"],
                "display_name": m["name"] if is_shown else None, "is_phone_verified": m["phone_verified"] if is_shown else None,
                "is_pool_agreed": m["is_pool_agreed"] if is_shown else None,
                "dropoff": None if None in dropoff.values() else dropoff}
    return ok(request, {"group_id": group_id, "route_version": found[0]["route_version"],
                        "confirmed_count": len(active), "members": [show(m) for m in (found if is_rep else active)]},
              "일행 구성원 조회를 완료했습니다.")


async def _invite(conn: AsyncConnection, user: str, session_id: str, group_id: str, phone: str) -> dict:
    """번호를 받을 사람으로 적은 초대를 만든다. 그 번호를 쓰는 회원에게는 워커가 알리고, 회원이 있는지는 답에 적지 않는다."""
    no_group = ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    # 구성원이 아니면 남의 일행을 잠그거나 기다리지 않게 먼저 거른다
    if not await row(conn, "select 1 from party_members where party_id = %s and member_id = %s and invite_status = 'ACCEPTED'", group_id, user):
        raise no_group
    party = await row(conn, f"select p.party_status, p.mode, p.ready_at, {HAS_ORIGIN} as has_origin from parties p where p.party_id = %s for update", group_id)
    people = await rows(conn, "select participant_id, member_id, role, invite_status, invite_seq from party_members where party_id = %s"
                              " order by participant_id for update", group_id)
    accepted = [p for p in people if p["invite_status"] == "ACCEPTED"]
    members = await rows(conn, "select member_id, status from members where member_id = any(%s) order by member_id for update",
                         sorted({user, *(p["member_id"] for p in accepted)}))
    await _lock_login(conn, user, session_id)
    # 접수와 겨뤘으면 일행을 잠그고 난 이 문장에서 보인다
    is_requested = await row(conn, "select 1 from calls where party_id = %s", group_id)

    me = next((p for p in accepted if p["member_id"] == user), None)
    if not me:
        raise no_group
    if [p["participant_id"] for p in accepted if p["role"] == "REPRESENTATIVE"] != [me["participant_id"]]:
        raise ApiError(403, "NOT_GROUP_REPRESENTATIVE", "대표만 일행을 초대할 수 있습니다.")
    if is_requested:
        raise ApiError(409, "GROUP_ALREADY_REQUESTED", "이미 호출을 접수한 일행입니다.")
    if party["party_status"] != "ACTIVE":
        raise no_group
    if party["ready_at"] is None:
        raise ApiError(409, "GROUP_READY_AT_REQUIRED", "출발 시각이 없는 일행입니다. 일행을 끝내고 다시 만들어 주세요.")
    if not party["has_origin"]:
        raise ApiError(400, "INVALID_REQUEST", "일행의 출발지를 확인해 주세요.")
    # 이 일행에 참여 기록이 있는 회원에게는 번호로 만든 초대가 열리지 않는다(INVITATION과 같은 기준). 번호를 내놓은 탈퇴 회원은 보지 않는다
    if await row(conn, "select 1 from party_members m join members u using (member_id) where m.party_id = %s and u.phone = %s"
                       " and u.status <> 'WITHDRAWN' limit 1", group_id, phone):
        raise ApiError(409, "ALREADY_GROUP_MEMBER", "이미 이 일행에 참여한 기록이 있는 번호입니다.")
    if len(accepted) >= SEATS[party["mode"]]:
        raise ApiError(409, "GROUP_FULL", "일행 정원이 찼습니다.")
    if any(m["status"] != "ACTIVE" for m in members):  # 이용할 수 없는 수락자가 자리를 차지하는 동안에는 초대를 만들어도 열리지 않는다
        raise ApiError(409, "GROUP_FULL", "이용할 수 없는 일행을 먼저 제외해 주세요.")

    now = await clock(conn)
    await conn.execute(
        "with ended as (update party_members set invite_status = case when date_trunc('second', invite_expires_at) <= %s then 'EXPIRED' else 'CANCELED' end"
        " where party_id = %s and invite_status = 'PENDING' and invite_channel = 'PHONE' and invite_phone = %s returning participant_id, invite_status)"
        " insert into invitation_events (participant_id, action, occurred_at) select participant_id, invite_status, %s from ended",
        (now, group_id, phone, now))
    made = await row(
        conn, "insert into party_members (party_id, role, invite_status, invite_seq, invite_channel, invite_phone, invite_expires_at)"
        " values (%s, 'MEMBER', 'PENDING', %s, 'PHONE', %s, date_trunc('second', %s::timestamptz) + interval '1 hour')"
        " returning participant_id, invitation_id, invite_status, invite_expires_at",
        group_id, max(p["invite_seq"] for p in people) + 1, phone, now)
    await conn.execute("insert into invitation_events (participant_id, action, occurred_at) values (%s, 'INVITED', %s)", (made["participant_id"], now))
    await add_event(conn, "invitation.created", "INVITATION", made["invitation_id"], {}, dedupe_key=f"invitation:{made['invitation_id']}:created")
    return {"invitation_id": made["invitation_id"], "invite_status": made["invite_status"], "invite_url": f"{INVITE_URL}{made['invitation_id']}",
            "expires_at": utc_z(made["invite_expires_at"])}


COMPANIONS = """
      from party_members me
      join trip_passengers mine on mine.participant_id = me.participant_id and mine.status in ('BOARDED', 'ALIGHTED')
      join trip_passengers theirs on theirs.trip_party_id = mine.trip_party_id and theirs.status in ('BOARDED', 'ALIGHTED')
      join party_members them on them.participant_id = theirs.participant_id and them.member_id <> me.member_id
      join members u on u.member_id = them.member_id and u.status = 'ACTIVE' and u.phone_verified
     where me.member_id = %s"""


@router.get("/companions")
async def read_companions(request: Request, user: Customer) -> Envelope[Companions]:
    async with db.connection() as conn:
        items = await rows(
            conn, "select participant_id, display_name from (select distinct on (u.member_id) them.participant_id, u.name as display_name, theirs.boarded_at"
            f"{COMPANIONS} order by u.member_id, theirs.boarded_at desc nulls last) found"
            " order by boarded_at desc nulls last, participant_id limit 20", user)
    return ok(request, {"items": items}, "함께 탄 사람 조회를 완료했습니다.")


@router.post("/groups/{group_id}/invitations", status_code=201)
async def create_invitation(
    request: Request, user: Customer, group_id: str, key: IdempotencyKey, body: Annotated[InviteIn | CompanionInviteIn, Body(discriminator="channel")],
) -> Envelope[Invited]:
    async def work():
        if body.channel == "PHONE":
            phone = body.phone
        else:
            companion = await row(conn, f"select u.phone {COMPANIONS} and them.participant_id = %s", user, body.participant_id)
            if not companion:
                raise ApiError(404, "COMPANION_NOT_FOUND", "지금 초대할 수 없는 분입니다.")
            phone = companion["phone"]
        return ok(request, await _invite(conn, user, request.state.session_id, group_id, phone), "일행 초대를 완료했습니다.")

    async with db.connection() as conn, conn.transaction():
        try:
            return await once(conn, user, key, await fingerprint(request), work)
        finally:
            # 저장된 결과를 다시 줄 때도 로그인을 본다. create_group과 같다
            await _lock_login(conn, user, request.state.session_id)


# 로그인이 살아 있는지, 받은 사람인지, 열린 초대인지를 한 문장으로 읽어야 그 사이에 바뀐 상태가 섞이지 않는다.
# 줄이 없으면 로그인이 끊긴 것이고, 줄은 있는데 invitation_id가 없으면 이 회원의 초대가 아니다.
# 번호로만 받은 초대는 그 일행에 다른 참여 기록(대표, 나간 기록 포함)이 있는 회원의 것이 아니다.
# is_open은 빈 값이 끼면 null이 되고, null도 닫힌 것으로 본다.
# now()는 잠금을 기다리기 전인 거래 시작에 멈춰 있다. 실행할 때의 시각을 한 번만 구해 세션과 초대의 기한을 같은 기준으로 본다
INVITATION = f"""
    with moment as materialized (select clock_timestamp() as checked_at)
    select i.invitation_id, i.participant_id, i.party_id, i.invite_status, i.invite_expires_at, p.mode, p.ready_at, p.origin_name, p.origin_address,
           st_y(p.origin::geometry) as lat, st_x(p.origin::geometry) as lng, rep.name as inviter, rep.member_id as inviter_id,
           p.party_status = 'ACTIVE' and i.invite_status = 'PENDING' and date_trunc('second', i.invite_expires_at) > moment.checked_at
             and p.ready_at is not null and {HAS_ORIGIN}
             and rep.total = 1 and rep.is_active
             and not exists (select 1 from calls c where c.party_id = p.party_id) as is_open
      from moment
     cross join members me
      join sessions s on s.member_id = me.member_id and s.session_id = %s and s.revoked_at is null and s.expires_at > moment.checked_at
      left join (party_members i join parties p on p.party_id = i.party_id)
        on i.invitation_id = %s
       and (i.member_id = me.member_id
            or (i.member_id is null and i.invite_channel = 'PHONE' and me.phone_verified and i.invite_phone = me.phone
                and not exists (select 1 from party_members o where o.party_id = i.party_id and o.member_id = me.member_id)))
     cross join lateral (
           select count(*) filter (where r.role = 'REPRESENTATIVE') as total, min(u.name) filter (where r.role = 'REPRESENTATIVE') as name,
                  min(u.member_id) filter (where r.role = 'REPRESENTATIVE') as member_id, bool_and(u.status = 'ACTIVE') as is_active
             from party_members r join members u on u.member_id = r.member_id
            where r.party_id = i.party_id and r.invite_status = 'ACCEPTED') rep
     where me.member_id = %s and me.status = 'ACTIVE'"""


def _mask(name: str) -> str:
    return f"{name[0]}*" if len(name) > 1 else "*"


async def _find_invitation(conn: AsyncConnection, user: str, session_id: str, invitation_id: str) -> dict:
    """조회와 응답이 같은 기준으로 받은 사람을 가린다. 닫혔는지는 부르는 쪽이 is_open으로 본다."""
    found = await row(conn, INVITATION, session_id, invitation_id, user)
    if not found:
        raise unauthorized()
    if not found["invitation_id"]:
        raise ApiError(404, "INVITATION_NOT_FOUND", "초대를 찾을 수 없습니다.")
    return found


def _closed() -> ApiError:
    return ApiError(410, "INVITATION_CLOSED", "만료되었거나 취소된 초대입니다.")


@router.get("/invitations/{invitation_id}")
async def read_invitation(request: Request, user: Customer, invitation_id: str) -> Envelope[Invitation]:
    async with db.connection() as conn:
        found = await _find_invitation(conn, user, request.state.session_id, invitation_id)
    if not found["is_open"]:
        raise _closed()
    return ok(request, {
        "invitation_id": found["invitation_id"], "invite_status": found["invite_status"], "inviter_name": _mask(found["inviter"]), "mode": found["mode"],
        "origin": {"name": found["origin_name"], "address": found["origin_address"], "lat": found["lat"], "lng": found["lng"]},
        "ready_at": utc_z(found["ready_at"]), "expires_at": utc_z(found["invite_expires_at"])}, "초대 내용 조회를 완료했습니다.")


async def _lock_members(
    conn: AsyncConnection, user: str, people: list[dict]
) -> dict[str, dict]:
    ids = sorted({user, *(p["member_id"] for p in people if p["invite_status"] == "ACCEPTED")})
    return {m["member_id"]: m for m in await rows(
        conn, "select member_id, status, phone_verified, identity_verified, gender"
        " from members where member_id = any(%s) order by member_id for update", ids)}


async def _check_phone_and_terms(conn: AsyncConnection, user: str, member: dict) -> None:
    if not member["phone_verified"]:
        raise ApiError(403, "PHONE_VERIFICATION_REQUIRED", "휴대폰 인증을 먼저 해 주세요.")
    # 같은 시각에 남은 이력이 엇갈리면 동의한 것으로 보지 않는다
    agreed = await rows(conn, "select terms_code from (select terms_code, action, rank() over (partition by terms_code order by occurred_at desc) as nth"
                              " from consent_events where member_id = %s) e where nth = 1 group by terms_code having bool_and(action = 'AGREED')", user)
    if not REQUIRED_TERMS <= {term["terms_code"] for term in agreed}:
        raise ApiError(403, "REQUIRED_CONSENT_MISSING", "필수 약관에 동의해 주세요.")


def _check_group_eligibility(mode: str, members: dict[str, dict]) -> None:
    if len(members) > SEATS[mode]:
        raise ApiError(409, "GROUP_FULL", "일행 정원이 찼습니다.")
    if mode == "EXTERNAL_POOL":
        is_verified = all(
            m["phone_verified"] and m["identity_verified"] for m in members.values()
        )
        if not is_verified or len({m["gender"] for m in members.values()}) != 1:
            raise ApiError(403, "POOL_NOT_ELIGIBLE", "일행 모두 본인 확인을 마친 같은 성별이어야 합니다.")
    elif not all(m["phone_verified"] for m in members.values()):  # 접수가 일행 모두의 인증을 요구한다. 만들 때는 따지지 않으므로 여기서 막는다
        raise ApiError(403, "PHONE_VERIFICATION_REQUIRED", "일행 모두 휴대폰 인증을 마쳐야 합니다.")


async def _check_acceptable(conn: AsyncConnection, user: str, mode: str, members: dict[str, dict], body: AcceptIn) -> None:
    """members는 잠근 회원이고, 지금까지의 수락자와 이번에 수락하는 본인이다."""
    await _check_phone_and_terms(conn, user, members[user])
    await _check_free(conn, user)
    _check_group_eligibility(mode, members)
    if mode == "EXTERNAL_POOL" and not body.is_pool_agreed:
        raise ApiError(409, "POOL_CONSENT_REQUIRED", "다른 일행과 함께 타는 데 동의해 주세요.")


async def save_pool_consent(
    conn: AsyncConnection, user: str, session_id: str, group_id: str,
    route_version: int, *, replay: bool = False,
) -> dict:
    party = await row(
        conn, "select party_status, mode, route_version from parties"
        " where party_id = %s for update", group_id)
    if not party or party["party_status"] != "ACTIVE":
        raise ApiError(404, "GROUP_NOT_FOUND", "일행을 찾을 수 없습니다.")
    people = await rows(
        conn, "select participant_id, member_id, role, invite_status,"
        " pool_consent_at is not null as is_pool_agreed from party_members"
        " where party_id = %s and invite_status = 'ACCEPTED'"
        " order by participant_id for update", group_id)
    mine = [p for p in people if p["member_id"] == user]
    if len(mine) != 1:
        raise ApiError(403, "NOT_GROUP_MEMBER", "지금은 이 일행의 구성원이 아닙니다.")
    me = mine[0]
    if await row(conn, "select 1 from calls where party_id = %s", group_id):
        raise ApiError(409, "GROUP_ALREADY_REQUESTED", "이미 호출을 접수한 일행입니다.")
    if party["mode"] != "EXTERNAL_POOL":
        raise ApiError(403, "POOL_NOT_ELIGIBLE", "외부 동승 일행만 동의할 수 있습니다.")
    if (party["route_version"] != route_version or (replay and not me["is_pool_agreed"])
            or sum(p["role"] == "REPRESENTATIVE" for p in people) != 1):
        raise ApiError(409, "ROUTE_VERSION_CONFLICT", "경로가 바뀌었습니다. 다시 확인해 주세요.")
    members = await _lock_members(conn, user, people)
    await _lock_login(conn, user, session_id)
    await _check_phone_and_terms(conn, user, members[user])
    if len(members) != len(people) or any(
        m["status"] != "ACTIVE" for m in members.values()
    ):
        raise ApiError(403, "POOL_NOT_ELIGIBLE", "일행 모두 이용 가능한 회원이어야 합니다.")
    _check_group_eligibility(party["mode"], members)
    if not me["is_pool_agreed"]:
        await conn.execute(
            "update party_members set pool_consent_at = clock_timestamp()"
            " where participant_id = %s and member_id = %s and invite_status = 'ACCEPTED'",
            (me["participant_id"], user))
    return {"group_id": group_id, "participant_id": me["participant_id"],
            "route_version": route_version, "is_pool_agreed": True}


async def _accept(conn: AsyncConnection, user: str, found: dict, body: AcceptIn) -> dict:
    # 타는 사람이 바뀌었으니 앞의 경로 확인과 동의는 효력이 없다. 동의는 이번에 수락한 본인 것만 새로 남긴다
    await conn.execute("update party_members set confirmed_route_version = null, pool_consent_at = null, mixed_consent_at = null"
                       " where party_id = %s and invite_status = 'ACCEPTED'", (found["party_id"],))
    place = body.dropoff
    replied = await row(
        conn, "with moment as materialized (select clock_timestamp() as at)"
        " update party_members set member_id = %s, invite_status = 'ACCEPTED', replied_at = moment.at, confirmed_route_version = null,"
        " pool_consent_at = case when %s::boolean then moment.at end, mixed_consent_at = case when %s::boolean then moment.at end,"
        f" dropoff = {POINT}, dropoff_name = %s, dropoff_address = %s from moment where participant_id = %s returning replied_at",
        user, body.is_pool_agreed, body.is_mixed_agreed, place.lng, place.lat, place.name, place.address, found["participant_id"])
    await payments.prepare_payment(conn, member_id=user, participant_id=found["participant_id"], payment_type="CARD", method_id=body.method_id,
                                   coupon_id=None, point_amount=0)
    await conn.execute("update parties set route_version = route_version + 1 where party_id = %s", (found["party_id"],))
    return replied


async def _tell_representative(conn: AsyncConnection, found: dict, decision: str) -> None:
    """앱 안의 알림만 남긴다. channel이 APP이고 result가 SENT라서 푸시 워커는 보내지 않는다."""
    dedupe_key = f"invitation:{found['invitation_id']}:replied"
    await add_event(conn, "invitation.updated", "INVITATION", found["invitation_id"], {
        "invitation_id": found["invitation_id"], "group_id": found["party_id"], "participant_id": found["participant_id"], "invite_status": decision},
        dedupe_key=dedupe_key)
    # 대표는 초대 화면을 열 수 없으므로 이동할 대상을 비워 둔다. 거절한 사람이 누구인지도 적지 않는다
    title = "초대한 분이 일행에 들어왔어요" if decision == "ACCEPTED" else "초대한 분이 초대를 거절했어요"
    await conn.execute(
        "insert into notices (outbox_id, member_id, category, title, channel, result, recipient_dedupe_key)"
        " select outbox_id, %s, 'INVITATION', %s, 'APP', 'SENT', dedupe_key || ':' || %s::text from outbox where dedupe_key = %s",
        (found["inviter_id"], title, found["inviter_id"], dedupe_key))


async def _respond(conn: AsyncConnection, user: str, session_id: str, invitation_id: str, body: DeclineIn | AcceptIn) -> dict:
    # 받은 사람이 아니면 남의 일행을 잠그거나 기다리지 않게 먼저 거른다
    party_id = (await _find_invitation(conn, user, session_id, invitation_id))["party_id"]
    await row(conn, "select 1 from parties where party_id = %s for update", party_id)
    people = await rows(conn, "select member_id, invite_status from party_members where party_id = %s order by participant_id for update", party_id)
    members = await _lock_members(conn, user, people)
    await _lock_login(conn, user, session_id)
    if body.decision == "ACCEPTED":
        await row(conn, "select 1 from payment_methods where method_id = %s and member_id = %s for share", body.method_id, user)

    # 잠금을 모두 얻은 뒤의 시각으로 로그인, 받은 사람, 기한, 접수 여부를 다시 본다
    found = await _find_invitation(conn, user, session_id, invitation_id)
    if found["invite_status"] in ("ACCEPTED", "DECLINED"):
        raise ApiError(409, "INVITATION_ALREADY_ANSWERED", "이미 응답한 초대입니다.")
    if not found["is_open"]:
        raise _closed()
    if body.decision == "ACCEPTED":
        await _check_acceptable(conn, user, found["mode"], members, body)
        replied = await _accept(conn, user, found, body)
    else:
        replied = await row(conn, "update party_members set invite_status = 'DECLINED', replied_at = clock_timestamp() where participant_id = %s"
                                  " returning replied_at", found["participant_id"])
    await conn.execute("insert into invitation_events (participant_id, action, occurred_at) values (%s, %s, %s)",
                       (found["participant_id"], body.decision, replied["replied_at"]))
    await _tell_representative(conn, found, body.decision)
    return {"participant_id": found["participant_id"], "group_id": party_id, "invite_status": body.decision, "replied_at": utc_z(replied["replied_at"])}


@router.post("/invitations/{invitation_id}/responses")
async def respond_invitation(request: Request, user: Customer, invitation_id: str,
                             body: Annotated[DeclineIn | AcceptIn, Body(discriminator="decision")],
                             key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None) -> Envelope[Replied]:
    answered = None  # 이번에 새로 답한 참여자. 저장된 결과를 다시 주면 비어 있다

    async def work():
        nonlocal answered
        data = await _respond(conn, user, request.state.session_id, invitation_id, body)
        answered = data["participant_id"]
        return ok(request, data, "초대 응답을 완료했습니다.")

    async with db.connection() as conn, conn.transaction():
        try:
            if key is None:
                async with conn.transaction():  # once처럼 실패한 것만 되돌려야 아래에서 로그인을 볼 수 있다
                    response = await work()
            else:
                response = await once(conn, user, key, await fingerprint(request), work)
        finally:
            # 저장된 결과를 다시 줄 때도 로그인을 본다. create_group과 같다
            await _lock_login(conn, user, request.state.session_id)
        # 카드, 이력, 알림, 키를 저장하는 사이에 기한이 지났으면 전부 되돌린다. 줄은 잠겨 있어 기한은 그대로이고 시각만 흐른다
        if answered and not await row(conn, "select 1 from party_members where participant_id = %s"
                                            " and date_trunc('second', invite_expires_at) > clock_timestamp()", answered):
            raise _closed()
        return response


async def _has_left(conn: AsyncConnection, participant_id: str) -> bool:
    """스스로 나간 참여자인지. 대표가 뺀 줄도 상태는 CANCELED라서 가장 늦은 이력으로 가린다.
    같은 시각의 이력이 여럿이면 앞뒤를 알 수 없으므로 모두 LEFT일 때만 인정한다. 이력이 없으면 근거가 없는 것이다."""
    latest = await rows(conn, "select action from invitation_events where participant_id = %s"
                              " and occurred_at = (select max(occurred_at) from invitation_events where participant_id = %s)", participant_id, participant_id)
    return bool(latest) and all(event["action"] == "LEFT" for event in latest)


async def _count_confirmed(conn: AsyncConnection, group_id: str) -> int:
    """구성원 조회의 confirmed_count와 같은 기준이다. 이용할 수 없게 된 수락자는 세지 않는다."""
    return (await row(conn, "select count(*) as total from party_members m join members u using (member_id)"
                            " where m.party_id = %s and m.invite_status = 'ACCEPTED' and u.status = 'ACTIVE'", group_id))["total"]


async def _remove(conn: AsyncConnection, user: str, session_id: str, group_id: str, participant_id: str) -> int:
    """참여자를 빼고 남은 수락자 수를 준다. 이미 빠진 참여자면 아무것도 바꾸지 않는다. 권한 → 접수 여부 → 재시도 순으로 본다."""
    party = await row(conn, "select party_status from parties where party_id = %s for update", group_id)
    people = await rows(conn, "select participant_id, member_id, role, invite_status from party_members where party_id = %s"
                              " order by participant_id for update", group_id)
    await _lock_login(conn, user, session_id)
    is_requested = await row(conn, "select 1 from calls where party_id = %s", group_id)

    me = next((p for p in people if p["member_id"] == user), None)
    target = next((p for p in people if p["participant_id"] == participant_id), None)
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
        return await _count_confirmed(conn, group_id)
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
        return await _count_confirmed(conn, group_id)
    # 타는 사람이 바뀌었으니 앞의 경로 확인과 동의는 효력이 없다. 저장된 경로(route_plans)는 이력으로 둔다
    await conn.execute("update party_members set confirmed_route_version = null, pool_consent_at = null, mixed_consent_at = null"
                       " where party_id = %s and (invite_status = 'ACCEPTED' or participant_id = %s)", (group_id, participant_id))
    await conn.execute("update parties set route_version = route_version + 1, party_status = %s where party_id = %s",
                       ("CANCELED" if is_closing else "ACTIVE", group_id))
    return await _count_confirmed(conn, group_id)


@router.delete("/groups/{group_id}/members/{participant_id}")
async def remove_member(request: Request, user: Customer, group_id: str, participant_id: str) -> Envelope[Removed]:
    async with db.connection() as conn, conn.transaction():
        confirmed = await _remove(conn, user, request.state.session_id, group_id, participant_id)
    return ok(request, {"participant_id": participant_id, "invite_status": "CANCELED", "confirmed_count": confirmed}, "일행 제외·나가기를 완료했습니다.")
