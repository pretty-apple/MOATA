"""승객·기사 로그인 세션과, 세 앱이 같이 쓰는 로그인 규칙."""
import hashlib
import logging
from datetime import timedelta
from uuid import uuid4

from psycopg import AsyncConnection

from accounts.schemas import Term
from core.auth import create_access_token, create_token, keyed_hash, read_token, unauthorized
from core.http import ApiError, utc_z
from core.redis import REVOKED, r

log = logging.getLogger("uvicorn.error")

REFRESH_LIFETIME = timedelta(days=30)
MAX_LOGINS, LOGIN_WINDOW = 10, 300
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
    # 비밀번호를 확인하는 사이에 탈퇴·정지했을 수 있다. 계정 줄을 잠그고 다시 본다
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
    new_token, expires_at = create_token(f"{app}:refresh", old["sub"], old["sid"], REFRESH_LIFETIME)
    # 한 문장이라 같은 토큰을 동시에 써도 하나만 성공한다
    cur = await conn.execute(
        f"update sessions s set refresh_token_hash = %s, expires_at = %s from {ALIVE[app]}"
        f" and u.{OWNER[app]} = s.{OWNER[app]} and s.session_id = %s and s.refresh_token_hash = %s and s.revoked_at is null and s.expires_at > now()",
        (_hash(new_token), expires_at, old["sid"], _hash(refresh_token)))
    if cur.rowcount == 0:
        raise invalid
    return _tokens(app, old["sub"], old["sid"], new_token)


async def revoke_sessions(conn: AsyncConnection, app: str, user_id: str, session_id: str | None = None) -> list[str]:
    """세션(없으면 그 사람의 전부)을 폐기하고 그 기기의 푸시 토큰을 지운다. 커밋한 뒤 notify_revoked를 부른다."""
    cur = await conn.execute(
        f"update sessions set revoked_at = now() where {OWNER[app]} = %s and revoked_at is null"
        " and (%s::text is null or session_id = %s) returning session_id", (user_id, session_id, session_id))
    revoked = [row[0] for row in await cur.fetchall()]
    await conn.execute("delete from push_tokens where session_id = any(%s)", (revoked,))
    return revoked


async def notify_revoked(session_ids: list[str]) -> None:
    """realtime 서버가 그 연결을 닫게 한다. 알림이 실패해도 폐기는 끝났고, 연결은 토큰 만료 때 닫힌다."""
    try:
        for session_id in session_ids:
            await r.publish(REVOKED, session_id)
    except Exception:
        log.exception("세션 폐기 알림을 보내지 못함")


async def count_login(app: str, account: str) -> str:
    """5분에 10번 넘게 시도하면 막는다. 로그인에 성공하면 돌려준 키를 지운다."""
    key = f"login:{app}:{keyed_hash(account)}"
    async with r.pipeline() as p:  # 두 명령이 함께 실행돼야 만료 시각 없는 키가 남지 않는다
        _, tries = await p.set(key, 0, ex=LOGIN_WINDOW, nx=True).incr(key).execute()
    if tries > MAX_LOGINS:
        raise ApiError(429, "TOO_MANY_ATTEMPTS", "로그인 시도가 많습니다. 잠시 후 다시 시도해 주세요.")
    return key


def check_signup(password: str, confirm: str, terms: list[Term], required: set[str], mismatch: str = "PASSWORD_MISMATCH") -> None:
    if not required <= {t.terms_code for t in terms if t.is_agreed}:
        raise ApiError(400, "REQUIRED_TERMS_NOT_AGREED", "필수 약관에 동의해 주세요.")
    if password != confirm:
        raise ApiError(400, mismatch, "비밀번호가 일치하지 않습니다.")


async def save_consents(conn: AsyncConnection, app: str, user_id: str, terms: list[Term]) -> None:
    async with conn.cursor() as cur:
        await cur.executemany(
            f"insert into consent_events ({OWNER[app]}, terms_code, terms_version, action) values (%s, %s, %s, 'AGREED')",
            [(user_id, t.terms_code, t.terms_version) for t in terms if t.is_agreed])
