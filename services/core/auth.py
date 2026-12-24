"""앱별 access token (자체 JWT). 승객·기사·운영자 토큰은 서로 바꿔 쓸 수 없다 (aud로 구분).

엔드포인트에 `user: Customer`(또는 Driver, Admin)를 적으면 토큰을 검사하고 사용자 ID를 준다.
shortcut: 서명과 만료만 본다. 로그아웃·정지가 바로 먹히게 하려면 로그인 기능에서 세션 확인을 더한다.
"""
import os
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.http import ApiError

LIFETIME = timedelta(hours=1)


def _secret() -> str:
    secret = os.getenv("JWT_SECRET", "")
    if len(secret) < 32:  # 비었거나 짧으면 누구나 토큰을 만들 수 있다
        raise RuntimeError("JWT_SECRET이 없거나 32자보다 짧아요")
    return secret


def create_access_token(app: str, user_id: str) -> tuple[str, datetime]:
    expires_at = datetime.now(timezone.utc) + LIFETIME
    return jwt.encode({"sub": user_id, "aud": app, "exp": expires_at}, _secret(), "HS256"), expires_at


def read_access_token(app: str, token: str) -> str:
    try:
        return jwt.decode(token, _secret(), algorithms=["HS256"], audience=app,
                          options={"require": ["sub", "aud", "exp"]})["sub"]
    except jwt.InvalidTokenError:
        raise ApiError(401, "UNAUTHORIZED", "인증 정보가 유효하지 않습니다.") from None


def _require(app: str):
    def user_id(sent: Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]) -> str:
        return read_access_token(app, sent.credentials if sent else "")
    return user_id


Customer = Annotated[str, Depends(_require("customer"))]
Driver = Annotated[str, Depends(_require("driver"))]
Admin = Annotated[str, Depends(_require("admin"))]
