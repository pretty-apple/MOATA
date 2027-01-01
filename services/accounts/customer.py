from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation

from accounts import kakao, phone
from accounts.schemas import CustomerEdit, CustomerLogin, CustomerSignup, PasswordReset, PhoneProof, SocialLink, Withdrawal
from accounts.sessions import (
    check_new_password, check_terms, count_login, login_key, notify_revoked, open_session, revoke_sessions, rotate_session, save_consents)
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.passwords import check_password, hash_password
from core.redis import forget

KOREA = timezone(timedelta(hours=9))
MIN_AGE = 14
SIGNUP_CONFLICTS = {
    "members_phone_key": (409, "PHONE_ALREADY_REGISTERED", "이미 가입한 번호입니다. 기존 계정으로 로그인해 주세요."),
    "local_accounts_login_id_key": (409, "LOGIN_ID_ALREADY_EXISTS", "이미 사용 중인 아이디입니다."),
    "social_accounts_provider_provider_user_id_key": (409, "SOCIAL_ACCOUNT_ALREADY_LINKED", "다른 계정에 연결된 카카오 계정입니다."),
}


def _conflict(e: UniqueViolation) -> ApiError:
    name = e.diag.constraint_name
    if name == "verifications_pkey":
        return phone.invalid_proof()
    if name in SIGNUP_CONFLICTS:
        return ApiError(*SIGNUP_CONFLICTS[name])
    raise e


def _wrong_login() -> ApiError:
    return ApiError(401, "INVALID_CREDENTIALS", "아이디 또는 비밀번호를 확인해 주세요.")


def _check_active(status: str) -> None:
    if status != "ACTIVE":
        raise ApiError(403, "MEMBER_SUSPENDED", "이용이 정지된 계정입니다.")


async def lock_member(conn: AsyncConnection, member_id: str) -> None:
    cur = await conn.execute("select 1 from members where member_id = %s and status = 'ACTIVE' for update", (member_id,))
    if not await cur.fetchone():
        raise unauthorized()


async def has_active_call(conn: AsyncConnection, member_id: str) -> bool:
    cur = await conn.execute(
        "select exists (select 1 from party_members m join calls c using (party_id) where m.member_id = %s"
        " and m.invite_status = 'ACCEPTED' and c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED', 'BOARDED'))", (member_id,))
    return (await cur.fetchone())[0]


async def call_restricted(conn: AsyncConnection, member_id: str, now: datetime, message: str) -> ApiError:
    """제한되어 호출할 수 없다는 오류. 신청한 본인이 당일 자진 취소 때문에만 막혔으면 풀리는 시각을 알려 준다. 동행자의 제한은 알리지 않는다."""
    cur = await conn.execute(
        "select max(ends_at) from sanctions where member_id = %s and action in ('CALL_LIMIT', 'SUSPENSION') and status = 'ACTIVE' and starts_at <= %s"
        " and (ends_at is null or ends_at > %s) having bool_and(source_type = 'AUTO' and action = 'CALL_LIMIT' and ends_at is not null)", (member_id, now, now))
    if found := await cur.fetchone():
        message = f"오늘 배차된 뒤 취소한 횟수가 많아 {found[0].astimezone(KOREA):%H:%M}까지 새로 호출할 수 없습니다."
    return ApiError(403, "CALL_RESTRICTED", message)


async def unpaid_amount(conn: AsyncConnection, member_id: str) -> int:
    cur = await conn.execute(
        "select coalesce(sum(s.effective_amount), 0) from order_shares s join trip_passengers p using (ride_id)"
        " join party_members m using (participant_id)"
        " where m.member_id = %s and s.status = 'UNPAID' and s.settlement_status <> 'ESTIMATED'", (member_id,))
    return (await cur.fetchone())[0]


async def login_id_available(login_id: str) -> bool:
    async with db.connection() as conn:
        return not await (await conn.execute("select 1 from local_accounts where login_id = %s", (login_id,))).fetchone()


def _check_age(born: date) -> None:
    today = datetime.now(KOREA).date()
    if today.year - born.year - ((today.month, today.day) < (born.month, born.day)) < MIN_AGE:
        raise ApiError(400, "UNDER_MINIMUM_AGE", "만 14세 이상만 가입할 수 있습니다.")


async def _open_checked(member_id: str, password_hash: str | None, device: str | None = None) -> dict:
    async with db.connection() as conn, conn.transaction():
        tokens = await open_session(conn, "customer", member_id, device)
        if password_hash and not await (await conn.execute(
                "select 1 from local_accounts where member_id = %s and password_hash = %s", (member_id, password_hash))).fetchone():
            raise _wrong_login()
    return tokens


async def sign_up(body: CustomerSignup, key: UUID, request_hash: str) -> dict:
    check_terms(body.terms, {"SERVICE", "PRIVACY", "LOCATION"})
    _check_age(body.birth_date)
    if body.password:
        check_new_password(body.password, body.password_confirm, body.login_id, body.phone)
    password_hash = await hash_password(body.password) if body.password else None
    created = False

    async def work():
        nonlocal created
        if body.kakao_ticket:
            kakao_id, number = await kakao.read_ticket("customer", body.kakao_ticket)
        else:
            verification_id, number = await phone.check_proof(body.proof, body.phone, "SIGNUP", None), body.phone
        cur = await conn.execute(
            "insert into members (phone, name, gender, birth_date, phone_verified) values (%s, %s, %s, %s, %s) returning member_id",
            (number, body.name, body.gender, body.birth_date, number is not None))
        member_id = (await cur.fetchone())[0]
        if body.kakao_ticket:
            await conn.execute("insert into social_accounts (member_id, provider, provider_user_id) values (%s, 'KAKAO', %s)", (member_id, kakao_id))
        else:
            await phone.save_verification(conn, verification_id, member_id)
            await conn.execute("insert into local_accounts (member_id, login_id, password_hash) values (%s, %s, %s)",
                               (member_id, body.login_id, password_hash))
        await save_consents(conn, "customer", member_id, body.terms)
        created = True
        return {"member_id": member_id}

    async with db.connection() as conn:
        try:
            member_id = (await once(conn, "signup:customer", key, request_hash, work))["member_id"]
        except UniqueViolation as e:
            raise _conflict(e) from None
        cur = await conn.execute(
            "select a.password_hash, m.status, m.phone_verified, m.identity_verified"
            " from members m left join local_accounts a using (member_id) where m.member_id = %s", (member_id,))
        row = await cur.fetchone()
    if created:
        if body.proof:
            await phone.drop_proof(body.proof)
    else:
        if body.kakao_ticket:
            await kakao.read_ticket("customer", body.kakao_ticket)
        elif not await check_password(body.password, row[0]):
            raise _wrong_login()
        _check_active(row[1])
    tokens = await _open_checked(member_id, row[0])
    return {**tokens, "phone_verified": row[2], "identity_verified": row[3]}


async def log_in(body: CustomerLogin) -> dict:
    tries = await count_login("customer", body.login_id)
    async with db.connection() as conn:
        row = await (await conn.execute(
            "select a.member_id, a.password_hash, m.status from local_accounts a join members m using (member_id) where a.login_id = %s",
            (body.login_id,))).fetchone()
        is_driver = False
        if not row:
            row = await (await conn.execute(
                "select driver_id, password_hash, status from drivers where phone = %s and status <> 'WITHDRAWN'", (body.login_id,))).fetchone()
            is_driver = bool(row)
    if not await check_password(body.password, row and row[1]):
        raise _wrong_login()
    if is_driver:
        raise ApiError(403, "NOT_PASSENGER_ACCOUNT", "기사 전용 계정입니다. 승객 계정으로 로그인해 주세요.")
    _check_active(row[2])
    tokens = await _open_checked(row[0], row[1], body.device_name)
    await forget(tries)
    return tokens


def _no_account() -> ApiError:
    return ApiError(404, "ACCOUNT_NOT_FOUND", "이 번호로 가입한 계정이 없습니다.")


async def find_login_id(body: PhoneProof) -> dict:
    await phone.check_proof(body.proof, body.phone, "PASSWORD_RESET", None)
    async with db.connection() as conn:
        row = await (await conn.execute(
            "select a.login_id, exists (select 1 from social_accounts s where s.member_id = m.member_id and s.provider = 'KAKAO')"
            " from members m left join local_accounts a using (member_id) where m.phone = %s and m.status <> 'WITHDRAWN'", (body.phone,))).fetchone()
    if not row:
        raise _no_account()
    return {"login_id": row[0], "is_kakao_linked": row[1]}


async def reset_password(body: PasswordReset, key: UUID, request_hash: str) -> dict:
    revoked, unlocked = [], []

    async def work():
        row = await (await conn.execute(
            "select a.member_id, a.login_id, m.status from local_accounts a join members m using (member_id) where m.phone = %s for update of m",
            (body.phone,))).fetchone()
        await phone.check_proof(body.proof, body.phone, "PASSWORD_RESET", None)
        if not row:
            raise _no_account()
        _check_active(row[2])
        check_new_password(body.password, body.password_confirm, row[1], body.phone)
        await conn.execute("update local_accounts set password_hash = %s where member_id = %s", (await hash_password(body.password), row[0]))
        revoked.extend(await revoke_sessions(conn, "customer", row[0]))
        unlocked.append(login_key("customer", row[1]))
        await phone.use_up_proof(body.proof)
        return {"reset_at": utc_z()}

    async with db.connection() as conn:
        done = await once(conn, "password-reset:customer", key, request_hash, work)
    await notify_revoked(revoked)
    if unlocked:
        await forget(*unlocked)
    return done


async def refresh(token: str) -> dict:
    async with db.connection() as conn:
        return await rotate_session(conn, "customer", token)


async def log_out(member_id: str, session_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        await lock_member(conn, member_id)
        if await has_active_call(conn, member_id):
            raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 이용이 있어 로그아웃할 수 없습니다.")
        revoked = await revoke_sessions(conn, "customer", member_id, session_id)
    await notify_revoked(revoked)
    return {"revoked_at": utc_z()}


async def read_session(member_id: str) -> dict:
    data = await read_me(member_id)
    return {k: data[k] for k in ("member_id", "name", "phone_verified", "identity_verified", "is_kakao_linked")}


async def read_me(member_id: str) -> dict:
    async with db.connection() as conn:
        cur = await conn.execute(
            "select a.login_id, m.name, m.gender, m.birth_date, m.phone, m.phone_verified, m.identity_verified, m.joined_at,"
            " exists (select 1 from social_accounts s where s.member_id = m.member_id and s.provider = 'KAKAO')"
            " from members m left join local_accounts a using (member_id) where m.member_id = %s", (member_id,))
        login_id, name, gender, birth_date, number, phone_verified, identity_verified, joined_at, linked = await cur.fetchone()
        return {"member_id": member_id, "login_id": login_id, "name": name, "gender": gender, "birth_date": birth_date,
                "phone": number and f"{number[:3]}-****-{number[-4:]}", "phone_verified": phone_verified, "identity_verified": identity_verified,
                "is_kakao_linked": linked, "unpaid_amount_krw": await unpaid_amount(conn, member_id), "joined_at": utc_z(joined_at)}


async def edit_me(member_id: str, body: CustomerEdit) -> dict:
    try:
        async with db.connection() as conn, conn.transaction():
            await lock_member(conn, member_id)
            if body.phone:
                await phone.save_verification(conn, await phone.check_proof(body.proof, body.phone, "PHONE_CHANGE", member_id), member_id)
            await conn.execute(
                "update members set name = coalesce(%(name)s, name), phone = coalesce(%(phone)s, phone),"
                " phone_verified = phone_verified or %(phone)s::text is not null, updated_at = now(),"
                " identity_verified = identity_verified and name = coalesce(%(name)s, name) and phone is not distinct from coalesce(%(phone)s, phone)"
                " where member_id = %(id)s", {"name": body.name, "phone": body.phone, "id": member_id})
    except UniqueViolation as e:
        if e.diag.constraint_name == "members_phone_key":
            raise ApiError(409, "PHONE_ALREADY_REGISTERED", "이미 가입한 번호입니다.") from None
        raise _conflict(e) from None
    if body.phone:
        await phone.drop_proof(body.proof)
    return await read_me(member_id)


async def login_history(member_id: str, session_id: str) -> dict:
    async with db.connection() as conn:
        cur = await conn.execute(
            "select session_id, device, issued_at from sessions where member_id = %s order by issued_at desc limit 10", (member_id,))
        return {"items": [{"session_id": sid, "device_name": device, "issued_at": utc_z(at), "is_current": sid == session_id}
                          for sid, device, at in await cur.fetchall()]}


async def withdraw(member_id: str, body: Withdrawal) -> dict:
    async with db.connection() as conn, conn.transaction():
        await lock_member(conn, member_id)
        if await has_active_call(conn, member_id):
            raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 이용이 끝난 뒤 탈퇴할 수 있습니다.")
        if await unpaid_amount(conn, member_id):
            raise ApiError(409, "UNPAID_SHARE_EXISTS", "미결제 금액을 먼저 결제해 주세요.")
        cur = await conn.execute(
            "update members set status = 'WITHDRAWN', withdrawn_at = now(), withdrawal_reason = %s, updated_at = now()"
            " where member_id = %s returning withdrawn_at", (body.reason or None, member_id))
        withdrawn_at = (await cur.fetchone())[0]
        await conn.execute("delete from local_accounts where member_id = %s", (member_id,))
        await conn.execute("delete from social_accounts where member_id = %s", (member_id,))
        revoked = await revoke_sessions(conn, "customer", member_id)
    await notify_revoked(revoked)
    return {"member_status": "WITHDRAWN", "withdrawn_at": utc_z(withdrawn_at)}


async def kakao_callback(code: str | None, state: str, error: str | None) -> dict:
    kakao_id, prefill = await kakao.read_user("customer", code, state, error)
    async with db.connection() as conn:
        row = await (await conn.execute(
            "select m.member_id, m.status from social_accounts s join members m using (member_id)"
            " where s.provider = 'KAKAO' and s.provider_user_id = %s", (kakao_id,))).fetchone()
        if row:
            _check_active(row[1])
            session = await open_session(conn, "customer", row[0])
            return {"result": "LOGGED_IN", "session": session, "kakao_ticket": None, "prefill": None}
        cur = await conn.execute("select 1 from members where phone = %s and status <> 'WITHDRAWN'", (prefill["phone"],))
        result = "LINK_REQUIRED" if await cur.fetchone() else "SIGNUP_REQUIRED"
    return {"result": result, "session": None, "kakao_ticket": await kakao.new_ticket("customer", kakao_id, prefill["phone"]), "prefill": prefill}


async def link_kakao(member_id: str, body: SocialLink) -> dict:
    if not body.is_agreed:
        raise ApiError(400, "LINK_CONSENT_REQUIRED", "연결 동의가 필요합니다.")
    kakao_id, _ = await kakao.read_ticket("customer", body.kakao_ticket)
    async with db.connection() as conn, conn.transaction():
        await lock_member(conn, member_id)
        await conn.execute("insert into social_accounts (member_id, provider, provider_user_id) values (%s, 'KAKAO', %s) on conflict do nothing",
                           (member_id, kakao_id))
        row = await (await conn.execute("select linked_at from social_accounts where provider = 'KAKAO' and provider_user_id = %s and member_id = %s",
                                        (kakao_id, member_id))).fetchone()
        if not row:
            raise ApiError(409, "SOCIAL_ACCOUNT_ALREADY_LINKED", "다른 계정에 연결된 카카오 계정입니다.")
    return {"provider": "KAKAO", "linked_at": utc_z(row[0])}
