"""운영자 로그인. 갱신 토큰 없이 8시간짜리 세션 하나를 쓴다."""
from datetime import datetime, timedelta
from uuid import uuid4

from accounts.schemas import OperatorLogin
from accounts.sessions import count_login
from core.audit import audit
from core.auth import create_token
from core.db import db
from core.http import ApiError, utc_z
from core.passwords import check_password
from core.permissions import PERMISSIONS
from core.redis import forget

LIFETIME = timedelta(hours=8)


def _profile(operator_id: str, display_name: str, role: str, expires_at: datetime) -> dict:
    return {"operator_id": operator_id, "display_name": display_name, "role": role,
            "permissions": PERMISSIONS.get(role, []), "expires_at": utc_z(expires_at)}


def _inactive() -> ApiError:
    return ApiError(403, "OPERATOR_INACTIVE", "사용할 수 없는 계정입니다.")


async def log_in(body: OperatorLogin) -> dict:
    try:
        tries = await count_login("admin", body.operator_account)
    except ApiError as e:  # 막힌 시도도 작업 이력에 남긴다
        async with db.connection() as conn:
            await audit(conn, None, "LOGIN", "LOGIN", "OPERATOR", body.operator_account, "FAILED", e.error)
        raise
    async with db.connection() as conn:
        row = await (await conn.execute("select operator_id, password_hash, display_name, role, status from operators where auth_subject = %s",
                                        (body.operator_account,))).fetchone()
    failure = None
    if not await check_password(body.password, row and row[1]):
        failure = ApiError(401, "INVALID_CREDENTIALS", "계정 또는 비밀번호를 확인해 주세요.")
    elif row[4] != "ACTIVE":
        failure = _inactive()
    operator_id = row and row[0]
    async with db.connection() as conn:
        if not failure:
            session_id = f"ads_{uuid4().hex}"
            token, expires_at = create_token("admin", operator_id, session_id, LIFETIME)
            # 비밀번호를 확인하는 사이에 비활성화됐을 수 있어 상태를 다시 본다
            cur = await conn.execute(
                "with o as (update operators set last_login_at = now() where operator_id = %s and status = 'ACTIVE' returning operator_id, role)"
                " insert into admin_sessions (admin_session_id, operator_id, role, expires_at) select %s, operator_id, role, %s from o",
                (operator_id, session_id, expires_at))
            if cur.rowcount == 0:
                failure = _inactive()
        await audit(conn, operator_id, "LOGIN", "LOGIN", "OPERATOR", operator_id or body.operator_account,
                    "FAILED" if failure else "SUCCEEDED", failure and failure.error)
    if failure:  # 연결 블록 밖에서 던져야 실패 기록이 저장된다
        raise failure
    await forget(tries)
    return {**_profile(operator_id, row[2], row[3], expires_at), "access_token": token, "token_type": "Bearer"}


async def read_session(operator_id: str, session_id: str) -> dict:
    async with db.connection() as conn:
        cur = await conn.execute("select o.display_name, o.role, s.expires_at from operators o join admin_sessions s using (operator_id)"
                                 " where o.operator_id = %s and s.admin_session_id = %s", (operator_id, session_id))
        return _profile(operator_id, *await cur.fetchone())


async def log_out(operator_id: str, session_id: str) -> dict:
    async with db.connection() as conn:
        cur = await conn.execute("update admin_sessions set revoked_at = now(), status = 'UNAUTHENTICATED'"
                                 " where admin_session_id = %s and revoked_at is null", (session_id,))
        if cur.rowcount:
            await audit(conn, operator_id, "LOGOUT", "LOGIN", "OPERATOR", operator_id)
    return {"revoked_at": utc_z()}
