"""휴대폰 문자 인증. 번호와 증표는 Redis에 잠깐 두고, 쓴 증표만 verifications 표에 남긴다."""
import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from hashlib import sha256
from hmac import new as hmac_new
from uuid import uuid4

import httpx
from psycopg import AsyncConnection

from core.auth import keyed_hash
from core.http import ApiError
from core.redis import forget, r

log = logging.getLogger("uvicorn.error")

CODE_SECONDS, RESEND_SECONDS, PROOF_SECONDS = 180, 30, 1800
MAX_PER_PHONE_DAY, MAX_PER_IP_HOUR = 10, 100  # 남의 돈으로 문자를 계속 보내지 못하게 한다

# 확인·횟수·삭제·증표 발급을 한 번에 해야 같은 번호로 증표가 두 개 나오지 않는다
VERIFY = """
local saved = redis.call('HGET', KEYS[1], 'code')
if not saved then return 'EXPIRED' end
if saved == ARGV[1] then
  redis.call('DEL', KEYS[1])
  redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
  return 'VERIFIED'
end
if redis.call('HINCRBY', KEYS[1], 'tries', 1) >= 5 then
  redis.call('DEL', KEYS[1])
  return 'EXCEEDED'
end
return 'MISMATCH'
"""
FAILURES = {
    "EXPIRED": (410, "CODE_EXPIRED", "인증번호가 만료됐습니다. 새 번호를 요청해 주세요."),
    "MISMATCH": (400, "CODE_MISMATCH", "인증번호가 일치하지 않습니다."),
    "EXCEEDED": (429, "CODE_ATTEMPTS_EXCEEDED", "5회 틀렸습니다. 새 번호를 요청해 주세요."),
}


async def send_sms(to: str, text: str) -> None:
    key, secret, sender = (os.getenv(n, "") for n in ("SOLAPI_API_KEY", "SOLAPI_API_SECRET", "SOLAPI_SENDER"))
    if not (key and secret and sender):
        if os.getenv("SMS_TO_LOG") == "1":  # 로컬 전용. AWS 설정에는 넣지 않는다
            return log.warning("문자 대신 로그: %s %s", to, text)
        log.error("SOLAPI 키가 없어 문자를 보내지 못함")
        raise ApiError(502, "SMS_SEND_FAILED", "문자를 보내지 못했습니다.")
    date, salt = datetime.now(timezone.utc).isoformat(), secrets.token_hex(16)
    signature = hmac_new(secret.encode(), (date + salt).encode(), sha256).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            res = await client.post(
                "https://api.solapi.com/messages/v4/send", json={"message": {"to": to, "from": sender, "text": text}},
                headers={"Authorization": f"HMAC-SHA256 apiKey={key}, date={date}, salt={salt}, signature={signature}"})
            res.raise_for_status()
    except httpx.HTTPError as e:
        log.error("문자 발송 실패: %s", type(e).__name__)  # 오류 내용에는 전화번호가 있을 수 있다
        raise ApiError(502, "SMS_SEND_FAILED", "문자를 보내지 못했습니다.") from None


async def _count(key: str, seconds: int) -> int:
    async with r.pipeline() as p:
        return (await p.set(key, 0, ex=seconds, nx=True).incr(key).execute())[1]


async def send_code(phone: str, purpose: str, member_id: str | None, ip: str) -> dict:
    if not re.fullmatch(r"010[0-9]{8}", phone):
        raise ApiError(400, "INVALID_PHONE", "휴대폰 번호를 확인해 주세요.")
    too_early = ApiError(429, "RESEND_TOO_EARLY", "잠시 후 다시 요청해 주세요.")
    if not await r.set(f"sms:wait:{phone}", 1, ex=RESEND_SECONDS, nx=True):
        raise too_early
    if await _count(f"sms:ip:{ip}", 3600) > MAX_PER_IP_HOUR or await _count(f"sms:day:{phone}", 86400) > MAX_PER_PHONE_DAY:
        raise too_early

    verification_id, code = f"ver_{uuid4().hex}", f"{secrets.randbelow(10**6):06d}"
    old = await r.set(f"sms:last:{phone}", verification_id, ex=CODE_SECONDS, get=True)
    async with r.pipeline() as p:
        if old:
            p.delete(f"sms:code:{old}")
        # 번호가 지워진 뒤에도 "없는 요청"과 "만료된 요청"을 구별하려고 요청 정보는 더 오래 둔다
        p.set(f"sms:request:{verification_id}", json.dumps({"phone": phone, "purpose": purpose, "member_id": member_id}), ex=3600)
        p.hset(f"sms:code:{verification_id}", "code", keyed_hash(f"{verification_id}:{code}"))
        p.expire(f"sms:code:{verification_id}", CODE_SECONDS)
        await p.execute()
    try:
        await send_sms(phone, f"[모아타] 인증번호 {code}")
    except ApiError:
        await forget(f"sms:wait:{phone}", f"sms:code:{verification_id}")
        raise
    return {"verification_id": verification_id, "expires_in_seconds": CODE_SECONDS, "resend_after_seconds": RESEND_SECONDS}


async def verify_code(verification_id: str, code: str) -> dict:
    asked = await r.get(f"sms:request:{verification_id}")
    if not asked:
        raise ApiError(404, "VERIFICATION_NOT_FOUND", "인증 요청을 찾을 수 없습니다.")
    proof = f"pf_{secrets.token_urlsafe(24)}"
    result = await r.eval(VERIFY, 2, f"sms:code:{verification_id}", f"sms:proof:{proof}",
                          keyed_hash(f"{verification_id}:{code}"), json.dumps({**json.loads(asked), "verification_id": verification_id}),
                          PROOF_SECONDS)
    if result != "VERIFIED":
        raise ApiError(*FAILURES[result])
    return {"result": "VERIFIED", "proof": proof}


def invalid_proof() -> ApiError:
    return ApiError(400, "INVALID_PHONE_PROOF", "휴대폰 인증을 다시 해 주세요.")


async def check_proof(proof: str | None, phone: str, purpose: str, asked_by: str | None) -> str:
    """증표가 이 번호·용도·회원(가입 때는 None)의 것인지 보고 인증 요청 번호를 준다. 저장까지 끝나면 drop_proof를 부른다."""
    saved = json.loads(await r.get(f"sms:proof:{proof}") or "{}")
    if (saved.get("phone"), saved.get("purpose"), saved.get("member_id")) != (phone, purpose, asked_by):
        raise invalid_proof()
    return saved["verification_id"]


async def save_verification(conn: AsyncConnection, verification_id: str, member_id: str) -> None:
    """인증 이력을 남긴다. 같은 증표를 또 쓰면 기본 키(verifications_pkey)가 막는다."""
    await conn.execute(
        "insert into verifications (verification_id, member_id, verification_type, provider, result, verified_at)"
        " values (%s, %s, 'SMS', 'SOLAPI', 'VERIFIED', now())", (verification_id, member_id))


async def drop_proof(proof: str) -> None:
    await forget(f"sms:proof:{proof}")
