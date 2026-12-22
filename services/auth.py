"""우리 JWT: 30분짜리 접속 토큰. 오래 가는 새로 고침 토큰은 api가 Redis에 둔다 (끊을 수 있게)."""
import os
import time

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

SECRET = os.environ["JWT_SECRET"]  # 없으면 뜨지 않는다. AWS는 Secrets Manager nmm/app
ACCESS_SECONDS = 30 * 60
REFRESH_SECONDS = 30 * 24 * 3600
WATCHERS = {"operator", "loadtest"}  # 모든 조의 이벤트를 보고 확정할 수 있다 (백오피스, 부하 테스트)
bearer = HTTPBearer(auto_error=False)


def issue(sub: str, role: str) -> str:
    return jwt.encode({"sub": sub, "role": role, "exp": int(time.time()) + ACCESS_SECONDS}, SECRET, algorithm="HS256")


def verify(token: str) -> dict:
    """틀리거나 만료되면 jwt.InvalidTokenError."""
    return jwt.decode(token, SECRET, algorithms=["HS256"], options={"require": ["sub", "role", "exp"]})


async def current_user(cred: HTTPAuthorizationCredentials | None = Depends(bearer)) -> dict:
    try:
        return verify(cred.credentials if cred else "")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "다시 로그인해 주세요.")
