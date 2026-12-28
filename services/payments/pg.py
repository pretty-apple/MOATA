"""결제사(PG)와 이야기하는 곳.

FAKE_PG=1이면 아래의 가짜 결제사, 아니면 포트원(portone.py)을 쓴다.

approve(승인), find(기존 거래 조회), cancel(취소). 가짜는 카드 토큰으로 고장을 고른다.
가짜의 거래 기록은 Redis에 둔다(api와 워커가 같이 본다).
"""

import os
import uuid

from core.redis import r
from payments import portone
from payments.errors import DeclinedError, NoAnswerError

FAKE = os.getenv("FAKE_PG") == "1"
KEEP = 7 * 24 * 3600
CARDS = {
    "fake-ok": "항상 승인",
    "fake-decline": "항상 거절",
    "fake-timeout": "승인됐지만 응답이 오지 않음",
    "fake-lost": "요청이 결제사에 닿지 않음",
    "fake-duplicate": "두 번 승인되고 응답이 오지 않음",
    "fake-cancel-decline": "승인되지만 취소를 거절",
    "fake-cancel-timeout": "승인되지만 첫 취소의 응답이 오지 않음",
}


def is_ready() -> bool:
    return FAKE or portone.get_settings() is not None


def get_public_settings() -> dict:
    """앱이 카드 등록 창을 열 때 쓰는 값. 비밀 키는 넣지 않는다."""
    if FAKE:
        return {
            "provider": "FAKE",
            "store_id": None,
            "channel_key": None,
            "needs_contact": False,
            "fake_cards": CARDS,
        }
    found = portone.get_settings()
    return {
        "provider": "PORTONE",
        "store_id": found["store_id"],
        "channel_key": found["channel_key"],
        "needs_contact": portone.needs_contact(),
        "fake_cards": {},
    }


async def get_card(token: str, member_id: str) -> tuple[str, str] | None:
    """등록할 때 받은 토큰의 (카드사, 끝 네 자리).

    카드 번호는 우리 서버에 오지 않는다.
    """
    if not FAKE:
        return await portone.get_card(token, member_id)
    return (
        ("가짜카드", f"{list(CARDS).index(token) + 1:04}") if token in CARDS else None
    )


async def delete_card(token: str) -> None:
    if not FAKE:
        await portone.delete_card(token)


async def approve_payment(
    payment_id: str, amount: int, token: str, customer: dict
) -> str:
    """승인 번호를 돌려준다."""
    if not FAKE:
        return await portone.approve_payment(payment_id, amount, token, customer)
    if token == "fake-decline":
        raise DeclinedError("한도를 초과했습니다")
    if token == "fake-lost":
        raise NoAnswerError
    refs = [
        f"{token}_{uuid.uuid4().hex}"
        for _ in range(2 if token == "fake-duplicate" else 1)
    ]
    await r.rpush(f"fakepg:{payment_id}", *refs)
    await r.expire(f"fakepg:{payment_id}", KEEP)
    if token in ("fake-timeout", "fake-duplicate"):
        raise NoAnswerError
    return refs[0]


async def list_approvals(payment_id: str) -> list[str]:
    """이 결제로 승인된 거래를 모두 찾는다. 없으면 빈 목록."""
    if not FAKE:
        return await portone.list_approvals(payment_id)
    return await r.lrange(f"fakepg:{payment_id}", 0, -1)


async def cancel_payment(ref: str, amount: int, key: str) -> str:
    """승인을 전부 또는 일부 취소한다. 같은 key로 다시 불러도 한 번만 취소된다."""
    if not FAKE:
        return await portone.cancel_payment(ref, amount, key)
    if ref.startswith("fake-cancel-decline"):
        raise DeclinedError("취소할 수 없는 거래입니다")
    is_first = await r.set(f"fakepg:cancel:{key}", amount, nx=True, ex=KEEP)
    if is_first and ref.startswith("fake-cancel-timeout"):
        raise NoAnswerError
    return f"cancel_{key}"
