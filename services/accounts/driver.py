"""기사 계정: 가입, 로그인, 로그아웃."""
from uuid import UUID

from psycopg.errors import UniqueViolation

from accounts.schemas import DriverLogin, DriverSignup
from accounts.sessions import check_signup, count_login, notify_revoked, open_session, revoke_sessions, rotate_session, save_consents
from core.auth import unauthorized
from core.db import db
from core.http import ApiError, utc_z
from core.idempotency import once
from core.passwords import check_password, hash_password
from core.redis import forget


async def _open(column: str, value: str, password: str, device: str | None = None) -> dict:
    """비밀번호와 상태를 확인하고 세션을 연다. 비밀번호 계산은 느려서 그동안 DB 연결을 잡지 않는다."""
    async with db.connection() as conn:
        row = await (await conn.execute("select driver_id, password_hash, status, approval_status from drivers"
                                        f" where {column} = %s and status <> 'WITHDRAWN'", (value,))).fetchone()
    if not await check_password(password, row and row[1]):
        raise ApiError(401, "INVALID_CREDENTIALS", "휴대폰 번호 또는 비밀번호를 확인해 주세요.")
    if row[2] == "SUSPENDED":
        raise ApiError(403, "DRIVER_SUSPENDED", "이용이 정지된 계정입니다.")
    async with db.connection() as conn:
        return {**await open_session(conn, "driver", row[0], device), "approval_status": row[3]}


async def sign_up(body: DriverSignup, key: UUID, request_hash: str) -> dict:
    # 기사 앱 화면(D02)에는 약관이 하나로 묶여 있어 SERVICE만 필수로 본다. 문자 인증을 할지는 팀이 정한다
    check_signup(body.password, body.password_confirm, body.terms, {"SERVICE"}, mismatch="INVALID_REQUEST")
    password_hash = await hash_password(body.password)

    async def work():
        cur = await conn.execute("insert into drivers (phone, name, password_hash) values (%s, %s, %s) returning driver_id",
                                 (body.phone, body.name, password_hash))
        driver_id = (await cur.fetchone())[0]
        await save_consents(conn, "driver", driver_id, body.terms)
        return {"driver_id": driver_id}  # 토큰은 넣지 않는다. 이 값은 idempotency_keys에 남는다

    async with db.connection() as conn:
        try:
            driver_id = (await once(conn, "signup:driver", key, request_hash, work))["driver_id"]
        except UniqueViolation as e:
            if e.diag.constraint_name != "drivers_phone_key":
                raise
            raise ApiError(409, "PHONE_ALREADY_REGISTERED", "이미 가입한 번호입니다.") from None
    return await _open("driver_id", driver_id, body.password)  # 같은 요청이 다시 와도 지금의 비밀번호와 상태를 본다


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
