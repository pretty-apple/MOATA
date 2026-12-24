"""앱별 토큰과 세션 확인 (자체 JWT). 승객·기사·운영자 토큰은 서로 바꿔 쓸 수 없다 (aud로 구분).

엔드포인트에 `user: Customer`(또는 Driver, Admin)를 적으면 토큰과 세션을 검사하고 사용자 ID를 준다.
세션 번호는 `request.state.session_id`에 있다. 로그아웃·정지·탈퇴는 요청마다 DB를 보므로 바로 먹힌다.
"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.db import db
from core.http import ApiError

LIFETIME = timedelta(hours=1)

# 살아 있는 세션인지 묻는 SQL. 심사 중인 기사(PENDING)도 로그인할 수 있다
SESSIONS = {
    "customer": "select 1 from sessions s join members u using (member_id) where s.session_id = %s and u.member_id = %s"
                " and u.status = 'ACTIVE' and s.revoked_at is null and s.expires_at > now()",
    "driver": "select 1 from sessions s join drivers u using (driver_id) where s.session_id = %s and u.driver_id = %s"
              " and u.status in ('PENDING', 'ACTIVE') and s.revoked_at is null and s.expires_at > now()",
    "admin": "select 1 from admin_sessions s join operators u using (operator_id) where s.admin_session_id = %s and u.operator_id = %s"
             " and u.status = 'ACTIVE' and s.revoked_at is null and s.expires_at > now()",
}


def _secret() -> str:
    secret = os.getenv("JWT_SECRET", "")
    if len(secret) < 32:  # 비었거나 짧으면 누구나 토큰을 만들 수 있다
        raise RuntimeError("JWT_SECRET이 없거나 32자보다 짧아요")
    return secret


def keyed_hash(data: str | bytes) -> str:
    """짧은 값(인증번호, 비밀번호가 든 요청)은 그냥 해시하면 하나씩 넣어 보고 맞힐 수 있어 서버 키를 섞는다."""
    return hmac.new(_secret().encode(), data.encode() if isinstance(data, str) else data, hashlib.sha256).hexdigest()


def unauthorized() -> ApiError:
    return ApiError(401, "UNAUTHORIZED", "인증 정보가 유효하지 않습니다.")


def create_token(aud: str, user_id: str, session_id: str, lifetime: timedelta) -> tuple[str, datetime]:
    expires_at = datetime.now(timezone.utc) + lifetime
    # jti가 없으면 같은 초에 만든 토큰이 똑같아진다
    return jwt.encode({"sub": user_id, "aud": aud, "sid": session_id, "jti": secrets.token_hex(8), "exp": expires_at},
                      _secret(), "HS256"), expires_at


def create_access_token(app: str, user_id: str, session_id: str) -> tuple[str, datetime]:
    return create_token(app, user_id, session_id, LIFETIME)


def read_token(aud: str, token: str) -> dict:
    """서명과 만료만 본다. 세션이 살아 있는지는 check_session이 본다."""
    try:
        return jwt.decode(token, _secret(), algorithms=["HS256"], audience=aud,
                          options={"require": ["sub", "aud", "sid", "exp"]})
    except jwt.InvalidTokenError:
        raise unauthorized() from None


async def check_session(app: str, user_id: str, session_id: str) -> None:
    async with db.connection() as conn:
        if not await (await conn.execute(SESSIONS[app], (session_id, user_id))).fetchone():
            raise unauthorized()


Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


async def authenticate(app: str, request: Request, sent: HTTPAuthorizationCredentials | None) -> str:
    claims = read_token(app, sent.credentials if sent else "")
    await check_session(app, claims["sub"], claims["sid"])
    request.state.session_id = claims["sid"]
    return claims["sub"]


def _require(app: str):
    async def user_id(request: Request, sent: Bearer) -> str:
        return await authenticate(app, request, sent)
    return user_id


Customer = Annotated[str, Depends(_require("customer"))]
Driver = Annotated[str, Depends(_require("driver"))]
Admin = Annotated[str, Depends(_require("admin"))]
