from uuid import UUID

from psycopg.errors import UniqueViolation

from accounts import phone
from accounts.schemas import DriverLogin, DriverSignup, PasswordReset, Withdrawal
from accounts.sessions import check_new_password, check_terms, count_login, login_key, notify_revoked, open_session, revoke_sessions, rotate_session, save_consents
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.passwords import check_password, hash_password
from core.redis import forget
from drivers.registrations import close_registrations


def _wrong_login() -> ApiError:
    return ApiError(401, "INVALID_CREDENTIALS", "휴대폰 번호 또는 비밀번호를 확인해 주세요.")


async def _open(column: str, value: str, password: str, device: str | None = None) -> dict:
    async with db.connection() as conn:
        row = await (await conn.execute("select driver_id, password_hash, status, approval_status from drivers"
                                        f" where {column} = %s and status <> 'WITHDRAWN'", (value,))).fetchone()
    if not await check_password(password, row and row[1]):
        raise _wrong_login()
    if row[2] == "SUSPENDED":
        raise ApiError(403, "DRIVER_SUSPENDED", "이용이 정지된 계정입니다.")
    async with db.connection() as conn:
        if not await (await conn.execute("select 1 from drivers where driver_id = %s and password_hash = %s for share", (row[0], row[1]))).fetchone():
            raise _wrong_login()
        return {**await open_session(conn, "driver", row[0], device), "approval_status": row[3]}


async def sign_up(body: DriverSignup, key: UUID, request_hash: str) -> dict:
    check_terms(body.terms, {"SERVICE", "PRIVACY"})
    check_new_password(body.password, body.password_confirm, body.phone, mismatch="INVALID_REQUEST")
    password_hash = await hash_password(body.password)

    async def work():
        await phone.check_proof(body.proof, body.phone, "SIGNUP", None)
        cur = await conn.execute("insert into drivers (phone, name, password_hash) values (%s, %s, %s) returning driver_id",
                                 (body.phone, body.name, password_hash))
        driver_id = (await cur.fetchone())[0]
        await save_consents(conn, "driver", driver_id, body.terms)
        return {"driver_id": driver_id}

    async with db.connection() as conn:
        try:
            driver_id = (await once(conn, "signup:driver", key, request_hash, work))["driver_id"]
        except UniqueViolation as e:
            if e.diag.constraint_name != "drivers_phone_key":
                raise
            raise ApiError(409, "PHONE_ALREADY_REGISTERED", "이미 가입한 번호입니다.") from None
    await phone.drop_proof(body.proof)
    return await _open("driver_id", driver_id, body.password)


async def log_in(body: DriverLogin) -> dict:
    tries = await count_login("driver", body.phone)
    tokens = await _open("phone", body.phone, body.password, body.device_name)
    await forget(tries)
    return tokens


async def refresh(token: str) -> dict:
    async with db.connection() as conn:
        tokens = await rotate_session(conn, "driver", token)
        cur = await conn.execute("select approval_status from drivers where driver_id = %s", (tokens["driver_id"],))
        return {**tokens, "approval_status": (await cur.fetchone())[0]}


async def log_out(driver_id: str, session_id: str) -> dict:
    async with db.connection() as conn, conn.transaction():
        cur = await conn.execute("select 1 from drivers where driver_id = %s and status in ('PENDING', 'ACTIVE') for update", (driver_id,))
        if not await cur.fetchone():
            raise unauthorized()
        cur = await conn.execute("select 1 from shifts where driver_id = %s and offline_at is null", (driver_id,))
        if await cur.fetchone():
            raise ApiError(409, "SHIFT_ACTIVE", "영업을 종료한 뒤 로그아웃해 주세요.")
        revoked = await revoke_sessions(conn, "driver", driver_id, session_id)
    await notify_revoked(revoked)
    return {"revoked_at": utc_z()}


async def reset_password(body: PasswordReset, key: UUID, request_hash: str) -> dict:
    check_new_password(body.password, body.password_confirm, body.phone)
    revoked, unlocked = [], []

    async def work():
        row = await (await conn.execute("select driver_id from drivers where phone = %s and status <> 'WITHDRAWN' for update", (body.phone,))).fetchone()
        await phone.check_proof(body.proof, body.phone, "PASSWORD_RESET", None)
        if not row:
            raise phone.invalid_proof()
        await conn.execute("update drivers set password_hash = %s where driver_id = %s", (await hash_password(body.password), row[0]))
        revoked.extend(await revoke_sessions(conn, "driver", row[0]))
        unlocked.append(login_key("driver", body.phone))
        await phone.use_up_proof(body.proof)
        return {"reset_at": utc_z()}

    async with db.connection() as conn:
        done = await once(conn, "password-reset:driver", key, request_hash, work)
    await notify_revoked(revoked)
    if unlocked:
        await forget(*unlocked)
    return done


async def withdraw(driver_id: str, body: Withdrawal) -> dict:
    async with db.connection() as conn, conn.transaction():
        if not await (await conn.execute("select 1 from drivers where driver_id = %s and status in ('PENDING', 'ACTIVE') for update", (driver_id,))).fetchone():
            raise unauthorized()
        if await (await conn.execute("select 1 from trips join shifts using (shift_id) where driver_id = %s and status in ('ASSIGNED', 'IN_PROGRESS') limit 1",
                                     (driver_id,))).fetchone():
            raise ApiError(409, "WITHDRAWAL_BLOCKED_BY_TRIP", "진행 중인 운행이 끝난 뒤 탈퇴할 수 있습니다.")
        if await (await conn.execute("select 1 from shifts where driver_id = %s and offline_at is null", (driver_id,))).fetchone():
            raise ApiError(409, "WITHDRAWAL_BLOCKED_BY_SHIFT", "영업을 종료한 뒤 탈퇴해 주세요.")
        cur = await conn.execute("update drivers set status = 'WITHDRAWN', withdrawn_at = clock_timestamp(), withdrawal_reason = %s where driver_id = %s"
                                 " returning withdrawn_at", (body.reason or None, driver_id))
        withdrawn_at = (await cur.fetchone())[0]
        await close_registrations(conn, driver_id, withdrawn_at)
        revoked = await revoke_sessions(conn, "driver", driver_id)
    await notify_revoked(revoked)
    return {"driver_status": "WITHDRAWN", "withdrawn_at": utc_z(withdrawn_at)}
