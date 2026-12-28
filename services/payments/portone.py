"""진짜 결제사. 포트원 V2가 토스페이먼츠, KG이니시스 같은 결제사와 카드사로 이어 준다.

    카드 등록: 앱이 포트원 결제창을 연다 → 빌링키(카드 대신 쓰는 값) → 우리 서버
    결제:      우리 서버가 빌링키로 승인을 요청한다. 결제 ID는 우리 payment_id 그대로다
    입금: 승인된 돈은 결제사가 수수료를 빼고, 결제사 계약에 등록한 회사 계좌로 보낸다.
    계좌는 코드에 없다

카드 번호는 우리 서버에 오지 않는다. 테스트 채널에서 토스페이먼츠는 돈이 나가지 않고,
KG이니시스는 나갔다가 그날 밤 자동으로 취소된다.
실제 채널의 카드는 PORTONE_ALLOW_LIVE=1일 때만 받는다. 개발하다 진짜 돈이 나가는 일을
막는다.
"""

import logging
import os
import re
from urllib.parse import quote

import httpx

from payments.errors import DeclinedError, NoAnswerError

log = logging.getLogger("uvicorn.error")
URL = "https://api.portone.io"
# 응답을 기다리는 시간. service.GRACE_SECONDS보다 짧아야 한다.
# 이보다 늦은 승인은 재확인이 찾는다
TIMEOUT_SECONDS = 20
PAID = ("PAID", "PARTIAL_CANCELLED")
transport: httpx.AsyncBaseTransport | None = None


def get_settings() -> dict | None:
    names = {
        "secret": "PORTONE_V2_API_SECRET",
        "store_id": "PORTONE_STORE_ID",
        "channel_key": "PORTONE_PAYMENT_CHANNEL_KEY",
    }
    found = {name: os.getenv(env) for name, env in names.items()}
    return found if all(found.values()) else None


def needs_contact() -> bool:
    """KG이니시스는 카드 등록과 승인에 고객의 전화번호와 이메일을 꼭 받는다."""
    return os.getenv("PORTONE_PG", "").strip().lower() == "inicis"


async def _send_request(method: str, path: str, **options) -> tuple[int, dict]:
    """(상태 코드, 본문). 연결이 끊기거나 알 수 없는 답이면 NoAnswerError."""
    try:
        async with httpx.AsyncClient(
            base_url=URL, timeout=TIMEOUT_SECONDS, transport=transport
        ) as client:
            res = await client.request(
                method,
                path,
                headers={"Authorization": f"PortOne {get_settings()['secret']}"},
                **options,
            )
        body = res.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("포트원 응답 없음: %s", type(e).__name__)
        raise NoAnswerError from None
    if not isinstance(body, dict):
        raise NoAnswerError
    if res.status_code >= 400:
        log.warning(
            "포트원 오류: %s %s %s",
            res.status_code,
            body.get("type"),
            body.get("pgCode") or "",
        )
    return res.status_code, body


def _get_payment_path(payment_id: str) -> str:
    return f"/payments/{quote(payment_id, safe='')}"


def _encode_key(billing_key: str) -> str:
    return f"/billing-keys/{quote(billing_key, safe='')}"


async def _get_payment(payment_id: str) -> dict | None:
    """포트원에 있는 결제. 없으면 None."""
    status, body = await _send_request(
        "GET",
        _get_payment_path(payment_id),
        params={"storeId": get_settings()["store_id"]},
    )
    if status == 404 and body.get("type") == "PAYMENT_NOT_FOUND":
        return None
    if status != 200:
        raise NoAnswerError
    return body


async def get_card(billing_key: str, member_id: str) -> tuple[str, str] | None:
    """본인이 등록한 빌링키인지 확인하고 (카드사, 끝 네 자리)를 준다.

    남의 빌링키는 받지 않는다.
    """
    try:
        status, body = await _send_request(
            "GET",
            _encode_key(billing_key),
            params={"storeId": get_settings()["store_id"]},
        )
    except NoAnswerError:
        return None
    if (
        status != 200
        or body.get("status") != "ISSUED"
        or (body.get("customer") or {}).get("id") != member_id
    ):
        return None
    if os.getenv("PORTONE_ALLOW_LIVE") != "1" and any(
        c.get("type") != "TEST" for c in body.get("channels") or [{}]
    ):
        log.error(
            "실제 결제 채널의 카드를 거절했습니다. 진짜 돈을 받으려면"
            " PORTONE_ALLOW_LIVE=1이 필요합니다"
        )
        return None
    card = next(
        (
            m.get("card") or {}
            for m in body.get("methods") or []
            if m.get("type") == "BillingKeyPaymentMethodCard"
        ),
        None,
    )
    if card is None:
        return None
    last = re.sub(r"[^0-9*]", "", card.get("number") or "")[-4:]
    return card.get("name") or card.get("issuer") or "카드", last.rjust(4, "*")


async def delete_card(billing_key: str) -> None:
    await _send_request(
        "DELETE",
        _encode_key(billing_key),
        params={"storeId": get_settings()["store_id"]},
    )


async def _get_contact(billing_key: str) -> dict:
    """카드를 등록할 때 적은 연락처.

    포트원에만 있고 우리 DB에는 저장하지 않는다. 아직 승인을 요청하기 전이라 실패해도
    돈은 나가지 않았다.
    """
    try:
        status, body = await _send_request(
            "GET",
            _encode_key(billing_key),
            params={"storeId": get_settings()["store_id"]},
        )
    except NoAnswerError:
        raise DeclinedError(
            "결제사에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요"
        ) from None
    saved = body.get("customer") or {}
    found = {name: saved[name] for name in ("phoneNumber", "email") if saved.get(name)}
    if status != 200 or len(found) < 2:
        raise DeclinedError("카드를 다시 등록해 주세요")
    return found


async def approve_payment(
    payment_id: str, amount: int, billing_key: str, customer: dict
) -> str:
    if needs_contact():
        customer = {**customer, **await _get_contact(billing_key)}
    status, body = await _send_request(
        "POST",
        f"{_get_payment_path(payment_id)}/billing-key",
        json={
            "storeId": get_settings()["store_id"],
            "channelKey": get_settings()["channel_key"],
            "billingKey": billing_key,
            "orderName": "모아타 택시 요금",
            "customer": customer,
            "amount": {"total": amount},
            "currency": "KRW",
        },
    )
    if status == 200 or body.get("type") == "ALREADY_PAID":
        return payment_id
    if status in (400, 401, 403, 404, 409):  # 카드사까지 가지 않았다
        raise DeclinedError(
            "카드를 다시 등록해 주세요"
            if str(body.get("type")).startswith("BILLING_KEY")
            else "결제를 진행하지 못했습니다"
        )
    # 결제사 오류. 거절인지 모르는 것인지 기록을 보고 정한다
    paid = await _get_payment(payment_id)
    if paid and paid.get("status") in PAID:
        return payment_id
    if paid and paid.get("status") == "FAILED":
        failure = paid.get("failure") or {}
        raise DeclinedError(
            failure.get("pgMessage") or failure.get("reason") or "카드사가 거절했습니다"
        )
    raise NoAnswerError


async def list_approvals(payment_id: str) -> list[str]:
    """승인된 거래. 아직 진행 중이면 NoAnswerError."""
    paid = await _get_payment(payment_id)
    if paid is None or paid.get("status") in ("FAILED", "CANCELLED"):
        return []
    if paid.get("status") in PAID:
        return [payment_id]
    raise NoAnswerError


def _parse_cancellation(row: dict) -> str:
    if row.get("status") == "SUCCEEDED":
        return row["id"]
    if row.get("status") == "FAILED":
        raise DeclinedError("결제사가 취소를 거절했습니다")
    raise NoAnswerError


async def cancel_payment(ref: str, amount: int, key: str) -> str:
    """취소 사유에 key를 남긴다.

    다시 부르면 먼저 그 사유로 찾아, 이미 처리한 취소를 또 하지 않는다.
    """
    paid = await _get_payment(ref)
    if paid is None:
        raise DeclinedError("결제사에 결제 기록이 없습니다")
    for row in paid.get("cancellations") or []:
        if key in (row.get("reason") or ""):
            return _parse_cancellation(row)
    try:
        left = paid["amount"]["total"] - paid["amount"]["cancelled"]
    except (KeyError, TypeError):
        raise NoAnswerError from None
    # 앞 요청이 늦게 처리됐으면 남은 금액이 달라져 거절된다. 그러면 다음 차례에 위에서
    # 찾는다
    status, body = await _send_request(
        "POST",
        f"{_get_payment_path(ref)}/cancel",
        json={
            "storeId": get_settings()["store_id"],
            "amount": amount,
            "currentCancellableAmount": left,
            "reason": f"모아타 환불 {key}",
        },
    )
    if status == 200:
        return _parse_cancellation(body.get("cancellation") or {})
    if (
        status in (400, 401, 403, 404, 409)
        and body.get("type") != "CANCELLABLE_AMOUNT_CONSISTENCY_BROKEN"
    ):
        raise DeclinedError("결제사가 취소를 거절했습니다")
    raise NoAnswerError
