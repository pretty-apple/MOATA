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
    return hmac.new(_secret().encode(), data.encode() if isinstance(data, str) else data, hashlib.sha256).hexdigest()


def unauthorized() -> ApiError:
    return ApiError(401, "UNAUTHORIZED", "인증 정보가 유효하지 않습니다.")


def sign_token(aud: str, user_id: str, session_id: str, token_id: str, expires_at: datetime) -> str:
    return jwt.encode({"sub": user_id, "aud": aud, "sid": session_id, "jti": token_id, "exp": expires_at}, _secret(), "HS256")


def create_token(aud: str, user_id: str, session_id: str, lifetime: timedelta) -> tuple[str, datetime]:
    expires_at = datetime.now(timezone.utc) + lifetime
    return sign_token(aud, user_id, session_id, secrets.token_hex(8), expires_at), expires_at


def create_access_token(app: str, user_id: str, session_id: str) -> tuple[str, datetime]:
    return create_token(app, user_id, session_id, LIFETIME)


def read_token(aud: str, token: str) -> dict:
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
