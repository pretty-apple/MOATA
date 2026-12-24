"""카카오 로그인: 인가 주소 만들기, 코드로 회원번호 확인, 가입·연결에 쓸 참조값."""
import logging
import os
import re
import secrets
from urllib.parse import urlencode

import httpx

from core.http import ApiError
from core.redis import forget, r

log = logging.getLogger("uvicorn.error")

STATE_SECONDS, TICKET_SECONDS = 600, 1800
transport: httpx.AsyncBaseTransport | None = None  # 테스트에서 가짜 카카오 서버로 바꾼다


def _unavailable() -> ApiError:
    return ApiError(502, "KAKAO_UNAVAILABLE", "카카오 로그인에 연결할 수 없습니다.")


def _key() -> str:
    if key := os.getenv("KAKAO_REST_API_KEY"):
        return key
    log.error("KAKAO_REST_API_KEY가 없음")
    raise _unavailable()


def _redirect_uri() -> str:
    # 앱이 이 주소로 가는 이동을 가로채므로 실제로 열리지 않아도 된다. 카카오 콘솔에 등록한 주소와 같아야 한다
    return os.getenv("KAKAO_REDIRECT_URI") or "http://localhost:8000/api/v1/customer/auth/kakao/callback"


async def start() -> dict:
    key, state = _key(), secrets.token_urlsafe(24)
    await r.set(f"kakao:state:{state}", 1, ex=STATE_SECONDS)
    query = urlencode({"client_id": key, "redirect_uri": _redirect_uri(), "response_type": "code", "state": state})
    return {"authorize_url": f"https://kauth.kakao.com/oauth/authorize?{query}", "state": state, "redirect_uri": _redirect_uri()}


async def read_user(code: str | None, state: str, error: str | None) -> tuple[str, dict]:
    """콜백 값을 확인하고 (카카오 회원번호, 가입 화면에 미리 채울 값)을 준다."""
    if not await r.getdel(f"kakao:state:{state}"):
        raise ApiError(401, "INVALID_OAUTH_STATE", "로그인을 다시 시작해 주세요.")
    if error or not code:
        raise ApiError(400, "KAKAO_LOGIN_CANCELED", "카카오 로그인을 취소했습니다.")
    form = {"grant_type": "authorization_code", "client_id": _key(), "redirect_uri": _redirect_uri(), "code": code}
    if secret := os.getenv("KAKAO_CLIENT_SECRET"):
        form["client_secret"] = secret
    try:
        async with httpx.AsyncClient(timeout=5, transport=transport) as client:
            token = (await client.post("https://kauth.kakao.com/oauth/token", data=form)).raise_for_status().json()["access_token"]
            user = (await client.get("https://kapi.kakao.com/v2/user/me", headers={"Authorization": f"Bearer {token}"})).raise_for_status().json()
        kakao_id, account = str(int(user["id"])), user.get("kakao_account") or {}
        name, phone = account.get("name"), re.sub(r"^82", "0", re.sub(r"[^0-9]", "", account.get("phone_number") or ""))
    except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as e:
        log.error("카카오 로그인 실패: %s", type(e).__name__)
        raise _unavailable() from None
    return kakao_id, {"name": name, "phone": phone if re.fullmatch(r"010[0-9]{8}", phone) else None}


async def new_ticket(kakao_id: str) -> str:
    ticket = f"kt_{secrets.token_urlsafe(24)}"
    await r.set(f"kakao:ticket:{ticket}", kakao_id, ex=TICKET_SECONDS)
    return ticket


async def read_ticket(ticket: str) -> str:
    if kakao_id := await r.get(f"kakao:ticket:{ticket}"):
        return kakao_id
    raise ApiError(400, "INVALID_REQUEST", "카카오 로그인을 다시 해 주세요.")


async def drop_ticket(ticket: str) -> None:
    await forget(f"kakao:ticket:{ticket}")
