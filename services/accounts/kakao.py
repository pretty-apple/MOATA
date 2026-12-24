import logging
import os
import re
import secrets
from datetime import date
from urllib.parse import urlencode

import httpx

from accounts.schemas import past_date
from core.http import ApiError
from core.redis import forget, r

log = logging.getLogger("uvicorn.error")

STATE_SECONDS, TICKET_SECONDS = 600, 1800
transport: httpx.AsyncBaseTransport | None = None


def _unavailable() -> ApiError:
    return ApiError(502, "KAKAO_UNAVAILABLE", "카카오 로그인에 연결할 수 없습니다.")


def _key() -> str:
    if key := os.getenv("KAKAO_REST_API_KEY"):
        return key
    log.error("KAKAO_REST_API_KEY가 없음")
    raise _unavailable()


def _redirect_uri() -> str:
    return os.getenv("KAKAO_REDIRECT_URI") or "http://localhost:8000/api/v1/customer/auth/kakao/callback"


async def start() -> dict:
    key, state = _key(), secrets.token_urlsafe(24)
    await r.set(f"kakao:state:{state}", 1, ex=STATE_SECONDS)
    query = urlencode({"client_id": key, "redirect_uri": _redirect_uri(), "response_type": "code", "state": state})
    return {"authorize_url": f"https://kauth.kakao.com/oauth/authorize?{query}", "state": state, "redirect_uri": _redirect_uri()}


def _birth_date(account: dict) -> date | None:
    if account.get("birthday_type") == "LUNAR":
        return None
    try:
        return past_date(date.fromisoformat(account["birthyear"] + account["birthday"]))
    except (KeyError, TypeError, ValueError):
        return None


async def read_user(code: str | None, state: str, error: str | None) -> tuple[str, dict]:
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
        found = re.search(r'"(?:error_code|code)"\s*:\s*"?(KOE\d{3}|-\d{1,4})\b', e.response.text) if isinstance(e, httpx.HTTPStatusError) else None
        log.error("카카오 로그인 실패: %s %s", type(e).__name__, found[1] if found else "")
        raise _unavailable() from None
    return kakao_id, {"name": name, "gender": {"female": "FEMALE", "male": "MALE"}.get(account.get("gender")),
                      "birth_date": _birth_date(account), "phone": phone if re.fullmatch(r"010[0-9]{8}", phone) else None}


async def new_ticket(kakao_id: str, phone: str | None) -> str:
    ticket = f"kt_{secrets.token_urlsafe(24)}"
    await r.set(f"kakao:ticket:{ticket}", f"{kakao_id}:{phone or ''}", ex=TICKET_SECONDS)
    return ticket


async def read_ticket(ticket: str) -> tuple[str, str | None]:
    if saved := await r.get(f"kakao:ticket:{ticket}"):
        kakao_id, _, phone = saved.partition(":")
        return kakao_id, phone or None
    raise ApiError(400, "INVALID_REQUEST", "카카오 로그인을 다시 해 주세요.")


async def drop_ticket(ticket: str) -> None:
    await forget(f"kakao:ticket:{ticket}")
