import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from psycopg import AsyncConnection

from accounts.schemas import Term
from core.auth import create_access_token, create_token, keyed_hash, read_token, sign_token, unauthorized
from core.http import ApiError, utc_z
from core.redis import REVOKED, r

log = logging.getLogger("uvicorn.error")

REFRESH_LIFETIME = timedelta(days=30)
REFRESH_GRACE = timedelta(seconds=60)
MAX_LOGINS, LOGIN_WINDOW = 10, 300
COMMON_PASSWORDS = {
    "12345678", "123456789", "1234567890", "12345678910", "abcdefgh", "qwerty12", "87654321", "password", "password1", "password123",
    "password1234", "qwer1234", "1234qwer", "qwerty123", "qwerty1234",
    "qwertyuiop",
    "1q2w3e4r", "1q2w3e4r5t", "asdf1234", "abcd1234", "abc12345", "a1234567", "a12345678", "q1w2e3r4", "12341234", "iloveyou", "asdfasdf", "qwerqwer"}
OWNER = {"customer": "member_id", "driver": "driver_id"}
ALIVE = {"customer": "members u where u.status = 'ACTIVE'", "driver": "drivers u where u.status in ('PENDING', 'ACTIVE')"}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _tokens(app: str, user_id: str, session_id: str, refresh_token: str) -> dict:
    access_token, expires_at = create_access_token(app, user_id, session_id)
    return {OWNER[app]: user_id, "access_token": access_token, "refresh_token": refresh_token,
            "token_type": "Bearer", "expires_at": utc_z(expires_at)}


async def open_session(conn: AsyncConnection, app: str, user_id: str, device: str | None = None) -> dict:
    session_id = f"ses_{uuid4().hex}"
    refresh_token, expires_at = create_token(f"{app}:refresh", user_id, session_id, REFRESH_LIFETIME)
    cur = await conn.execute(
        f"insert into sessions (session_id, {OWNER[app]}, device, refresh_token_hash, expires_at)"
        f" select %s, u.{OWNER[app]}, %s, %s, %s from {ALIVE[app]} and u.{OWNER[app]} = %s for share",
        (session_id, device, _hash(refresh_token), expires_at, user_id))
    if cur.rowcount == 0:
        raise unauthorized()
    return _tokens(app, user_id, session_id, refresh_token)


async def rotate_session(conn: AsyncConnection, app: str, refresh_token: str) -> dict:
    invalid = ApiError(401, "INVALID_REFRESH_TOKEN", "다시 로그인해 주세요.")
    try:
        old = read_token(f"{app}:refresh", refresh_token)
    except ApiError:
        raise invalid from None
    used = _hash(refresh_token)
    row = await (await conn.execute(
        f"select s.refresh_token_hash = %s, s.expires_at from sessions s, {ALIVE[app]} and u.{OWNER[app]} = s.{OWNER[app]}"
        " and s.session_id = %s and s.revoked_at is null and s.expires_at > now()"
        " and (s.refresh_token_hash = %s or (s.previous_token_hash = %s and s.rotated_at > now() - %s)) for update of s",
        (used, old["sid"], used, used, REFRESH_GRACE))).fetchone()
    if not row:
        reused = await (await conn.execute(
            "select 1 from sessions where session_id = %s and refresh_token_hash <> %s and rotated_at <= now() - %s and revoked_at is null",
            (old["sid"], used, REFRESH_GRACE))).fetchone()
        if reused:
            revoked = await revoke_sessions(conn, app, old["sub"], old["sid"])
            await conn.commit()
            await notify_revoked(revoked)
        raise invalid
    is_first, expires_at = row
    if is_first:
        expires_at = datetime.now(timezone.utc) + REFRESH_LIFETIME
    new_token = sign_token(f"{app}:refresh", old["sub"], old["sid"], used, expires_at)
    await conn.execute(
        "update sessions set refresh_token_hash = %s, expires_at = %s, previous_token_hash = %s,"
        " rotated_at = case when %s then now() else rotated_at end where session_id = %s",
        (_hash(new_token), expires_at, used, is_first, old["sid"]))
    return _tokens(app, old["sub"], old["sid"], new_token)


async def revoke_sessions(conn: AsyncConnection, app: str, user_id: str, session_id: str | None = None) -> list[str]:
    cur = await conn.execute(
        f"update sessions set revoked_at = now() where {OWNER[app]} = %s and revoked_at is null"
        " and (%s::text is null or session_id = %s) returning session_id", (user_id, session_id, session_id))
    revoked = [row[0] for row in await cur.fetchall()]
    await conn.execute("delete from push_tokens where session_id = any(%s)", (revoked,))
    return revoked


async def notify_revoked(session_ids: list[str]) -> None:
    try:
        for session_id in session_ids:
            await r.publish(REVOKED, session_id)
    except Exception:
        log.exception("세션 폐기 알림을 보내지 못함")


def login_key(app: str, account: str) -> str:
    return f"login:{app}:{keyed_hash(account)}"


async def count_login(app: str, account: str) -> str:
    key = login_key(app, account)
    async with r.pipeline() as p:
        _, tries = await p.set(key, 0, ex=LOGIN_WINDOW, nx=True).incr(key).execute()
    if tries > MAX_LOGINS:
        raise ApiError(429, "TOO_MANY_ATTEMPTS", "로그인 시도가 많습니다. 잠시 후 다시 시도해 주세요.")
    return key


def check_new_password(password: str, confirm: str, *personal: str, mismatch: str = "PASSWORD_MISMATCH") -> None:
    if password != confirm:
        raise ApiError(400, mismatch, "비밀번호가 일치하지 않습니다.")
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS or len(set(lowered)) == 1 or any(p in lowered or p in re.sub("[^0-9]", "", lowered) for p in personal):
        raise ApiError(400, "WEAK_PASSWORD", "쉽게 알아낼 수 있는 비밀번호입니다. 다른 비밀번호를 써 주세요.")


def check_terms(terms: list[Term], required: set[str]) -> None:
    if not required <= {t.terms_code for t in terms if t.is_agreed}:
        raise ApiError(400, "REQUIRED_TERMS_NOT_AGREED", "필수 약관에 동의해 주세요.")


async def save_consents(conn: AsyncConnection, app: str, user_id: str, terms: list[Term]) -> None:
    async with conn.cursor() as cur:
        await cur.executemany(
            f"insert into consent_events ({OWNER[app]}, terms_code, terms_version, action) values (%s, %s, %s, 'AGREED')",
            [(user_id, t.terms_code, t.terms_version) for t in terms if t.is_agreed])
