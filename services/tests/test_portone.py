"""포트원 연동.

포트원 서버는 공식 스키마(v2.openapi.json)의 모양을 흉내 낸 것으로 바꿔 우리 쪽 처리를
확인한다.
"""

import json
import re
from urllib.parse import unquote

import httpx
import pytest
from test_boarding import key
from test_drivers import operator  # noqa: F401
from test_payments import charges, pay, receipt, refund, ride, work  # noqa: F401


class PortOne:
    """기억하는 결제와 다음 요청에 낼 고장."""

    def __init__(self):
        self.payments, self.keys, self.calls, self.broken = {}, {}, [], []

    def issue(
        self, name, member, number="43301234****123*", channel="TEST", status="ISSUED"
    ):
        self.keys[name] = {
            "status": status,
            "billingKey": name,
            "customer": {"id": member},
            "channels": [{"type": channel, "pgProvider": "TOSSPAYMENTS"}],
            "methods": [
                {
                    "type": "BillingKeyPaymentMethodCard",
                    "card": {"name": "신한카드", "number": number},
                }
            ],
        }
        return name

    def __call__(self, request):
        assert (
            request.url.host == "api.portone.io"
            and request.headers["Authorization"] == "PortOne test-secret"
        )
        body = json.loads(request.content) if request.content else {}
        assert (
            body.get("storeId") or request.url.params.get("storeId")
        ) == "store-test"
        path = unquote(request.url.path)
        self.calls.append((request.method, path, body))
        fault = self.broken.pop(0) if self.broken and request.method == "POST" else None
        if fault == "lost":
            raise httpx.ReadTimeout("끊김", request=request)
        status, answer = self.answer(request.method, path, body, fault)
        if fault == "done-but-lost":
            raise httpx.ReadTimeout("끊김", request=request)
        return httpx.Response(status, json=answer)

    def answer(self, method, path, body, fault):
        if found := re.fullmatch(r"/billing-keys/(.+)", path):
            if found[1] not in self.keys:
                return 404, {"type": "BILLING_KEY_NOT_FOUND"}
            if method == "DELETE":
                self.keys.pop(found[1])
                return 200, {"deletedAt": "2026-12-28T00:00:00Z"}
            return 200, self.keys[found[1]]
        payment_id, action = re.fullmatch(r"/payments/([^/]+)(?:/(.+))?", path).groups()
        paid = self.payments.get(payment_id)
        if method == "GET":
            return (200, paid) if paid else (404, {"type": "PAYMENT_NOT_FOUND"})
        if action == "billing-key":
            if paid and paid["status"] == "PAID":
                return 409, {"type": "ALREADY_PAID"}
            if body["billingKey"] not in self.keys:
                return 404, {"type": "BILLING_KEY_NOT_FOUND"}
            assert (
                body["currency"] == "KRW"
                and body["customer"]["id"]
                == self.keys[body["billingKey"]]["customer"]["id"]
                and body["channelKey"] == "channel-test"
            )
            if fault == "decline":
                self.payments[payment_id] = {
                    "status": "FAILED",
                    "failure": {"pgMessage": "한도초과"},
                }
                return 502, {
                    "type": "PG_PROVIDER",
                    "pgCode": "X",
                    "pgMessage": "한도초과",
                }
            self.payments[payment_id] = {
                "status": "PAID",
                "amount": {"total": body["amount"]["total"], "cancelled": 0},
                "cancellations": [],
            }
            return 200, {"payment": {"pgTxId": "tx", "paidAt": "2026-12-28T00:00:00Z"}}
        amount = paid["amount"]
        if body["currentCancellableAmount"] != amount["total"] - amount["cancelled"]:
            return 409, {"type": "CANCELLABLE_AMOUNT_CONSISTENCY_BROKEN"}
        row = {
            "status": "FAILED" if fault == "decline" else "SUCCEEDED",
            "id": f"cancel-{payment_id}-{len(paid['cancellations'])}",
            "totalAmount": body["amount"],
            "reason": body["reason"],
        }
        paid["cancellations"].append(row)
        if fault == "decline":
            return 502, {"type": "PG_PROVIDER", "pgCode": "X", "pgMessage": "불가"}
        amount["cancelled"] += body["amount"]
        paid["status"] = (
            "CANCELLED"
            if amount["cancelled"] == amount["total"]
            else "PARTIAL_CANCELLED"
        )
        return 200, {"cancellation": row}

    def posts(self, action):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith(action)]


@pytest.fixture
def portone(monkeypatch, no_fakes):
    from payments import portone as module
    from payments import service

    server = PortOne()
    for name, value in {
        "PORTONE_V2_API_SECRET": "test-secret",
        "PORTONE_STORE_ID": "store-test",
        "PORTONE_PAYMENT_CHANNEL_KEY": "channel-test",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PORTONE_ALLOW_LIVE", raising=False)
    monkeypatch.delenv("PORTONE_PG", raising=False)
    monkeypatch.setattr(module, "transport", httpx.MockTransport(server))
    service.retry_times.clear()
    return server


@pytest.fixture
def trip(ride):  # noqa: F811
    # 외부 동승은 진짜 결제사로 청구하지 않아 일행끼리 탄 운행을 쓴다
    return ride(parties=[{"민지": 1, "윤서": 2, "지호": 3}])


@pytest.fixture
def admin(operator):  # noqa: F811
    return operator("ADMIN")


def register(api, portone, trip, who, status=201, error=None, **options):
    name = portone.issue(
        f"billing-key-{len(portone.keys)}-{trip.id}",
        options.pop("member", trip.people[who].member),
        **options,
    )
    found = api(
        "POST",
        "/customer/payment-methods",
        trip.token[who],
        status,
        error,
        headers=key(),
        json={"billing_auth_key": name},
    )
    return found and found["method_id"]


def again(work):  # noqa: F811
    """기다리지 않고 바로 다시 묻는다."""
    from payments import service

    service.retry_times.clear()
    work()


def test_real_payment_and_refund(api, portone, trip, admin, work):  # noqa: F811
    settings = api("GET", "/customer/me/payment-settings", trip.token["민지"])
    assert (settings["provider"], settings["store_id"], settings["customer"]["id"]) == (
        "PORTONE",
        "store-test",
        trip.people["민지"].member,
    )
    assert "test-secret" not in json.dumps(settings)
    method = register(api, portone, trip, "민지")
    assert (
        api("GET", "/customer/payment-methods", trip.token["민지"])["items"][0][
            "last_four"
        ]
        == "123*"
    )
    paid = pay(api, trip, "민지", method_id=method)
    assert (paid["status"], paid["amount_krw"]) == ("APPROVED", 6000)
    assert portone.payments[paid["payment_id"]]["amount"]["total"] == 6000
    for amount in (1000, 2000):  # 앞의 환불이 끝나야 다음 환불을 받는다
        refund(api, admin, paid["payment_id"], amount)
        work()
    assert portone.payments[paid["payment_id"]]["amount"]["cancelled"] == 3000
    assert charges(api, paid["share_id"]) == 3000


def test_inicis_needs_contact(api, portone, trip, monkeypatch):  # noqa: F811
    def settings():
        return api("GET", "/customer/me/payment-settings", trip.token["민지"])[
            "needs_contact"
        ]

    assert settings() is False
    method = register(api, portone, trip, "민지")
    monkeypatch.setenv("PORTONE_PG", "inicis")
    assert settings() is True
    # 연락처 없이 등록된 카드(토스페이먼츠 때 등록)로는 승인을 요청하지 않는다
    failed = pay(api, trip, "민지", method_id=method)
    assert (failed["status"], failed["fail_reason"], portone.posts("billing-key")) == (
        "FAILED",
        "카드를 다시 등록해 주세요",
        [],
    )
    # 등록할 때 적은 연락처를 승인에도 보낸다
    contact = {"phoneNumber": "01000000000", "email": "a@example.com"}
    [saved] = portone.keys.values()
    saved["customer"].update(contact)
    assert pay(api, trip, "민지", method_id=method)["status"] == "APPROVED"
    [(_, _, sent)] = portone.posts("billing-key")
    assert sent["customer"] == {
        "id": trip.people["민지"].member,
        "name": sent["customer"]["name"],
        **contact,
    }


def test_no_answer_before_approval_is_failure(api, portone, trip, monkeypatch):  # noqa: F811
    method = register(api, portone, trip, "민지")
    monkeypatch.setenv("PORTONE_PG", "inicis")
    from payments import portone as module

    def cut(request):
        raise httpx.ConnectError("끊김", request=request)

    monkeypatch.setattr(module, "transport", httpx.MockTransport(cut))
    # 승인을 요청하기 전이라 확인 중으로 두지 않는다
    assert pay(api, trip, "민지", method_id=method)["status"] == "FAILED"


def test_same_request_charges_once(api, portone, trip):  # noqa: F811
    method, headers = register(api, portone, trip, "민지"), key()
    first, second = (
        pay(api, trip, "민지", method_id=method, headers=headers) for _ in range(2)
    )
    assert (
        first["payment_id"] == second["payment_id"]
        and len(portone.posts("billing-key")) == 1
    )


def test_card_company_declines_then_other_card(api, portone, trip):  # noqa: F811
    method = register(api, portone, trip, "민지")
    portone.broken = ["decline"]
    failed = pay(api, trip, "민지", method_id=method)
    assert (failed["status"], failed["fail_reason"]) == ("FAILED", "한도초과")
    assert pay(api, trip, "민지", method_id=method)["status"] == "APPROVED"


def test_lost_answer_is_checked_not_failed(api, portone, trip, work):  # noqa: F811
    method = register(api, portone, trip, "민지")
    portone.broken = ["done-but-lost"]
    unknown = pay(api, trip, "민지", method_id=method)
    assert unknown["status"] == "CHECKING"
    again(work)
    assert (
        receipt(api, trip, "민지")["status"] == "PAID"
        and len(portone.posts("billing-key")) == 1
    )


def test_request_that_never_arrived_fails_after_waiting(api, portone, trip, work):  # noqa: F811
    method = register(api, portone, trip, "민지")
    portone.broken = ["lost"]
    lost = pay(api, trip, "민지", method_id=method)["payment_id"]
    again(work)
    # 늦게 도착할 수 있다
    assert (
        api("GET", f"/customer/payments/{lost}", trip.token["민지"])["status"]
        == "CHECKING"
    )
    api.sql(
        "update payments set requested_at = now() - interval '2 minutes' where"
        " payment_id = %s",
        lost,
    )
    again(work)
    assert (
        api("GET", f"/customer/payments/{lost}", trip.token["민지"])["status"]
        == "FAILED"
    )


def test_lost_refund_is_not_repeated(api, portone, trip, admin, work):  # noqa: F811
    paid = pay(api, trip, "민지", method_id=register(api, portone, trip, "민지"))[
        "payment_id"
    ]
    refund(api, admin, paid, 2000)
    portone.broken = ["done-but-lost"]
    work()
    work()  # 5초가 지나기 전에는 다시 묻지 않는다
    assert len(portone.posts("cancel")) == 1 and api.sql(
        "select status from refunds where payment_id = %s", paid
    ) == [("PROCESSING",)]
    again(work)
    assert api.sql("select status from refunds where payment_id = %s", paid) == [
        ("REFUNDED",)
    ]
    assert (
        len(portone.posts("cancel")) == 1
        and portone.payments[paid]["amount"]["cancelled"] == 2000
    )


def test_refused_refund_can_be_requested_again(api, portone, trip, admin, work):  # noqa: F811
    paid = pay(api, trip, "민지", method_id=register(api, portone, trip, "민지"))[
        "payment_id"
    ]
    refund(api, admin, paid, 6000)
    portone.broken = ["decline"]
    work()
    again(work)
    assert api.sql("select status from refunds where payment_id = %s", paid) == [
        ("FAILED",)
    ]
    refund(api, admin, paid, 6000)
    again(work)
    assert portone.payments[paid]["status"] == "CANCELLED"


def test_only_my_own_test_card_is_accepted(api, portone, trip, monkeypatch):  # noqa: F811
    refused = dict(status=422, error="CARD_REJECTED")
    register(api, portone, trip, "민지", member=trip.people["윤서"].member, **refused)
    register(api, portone, trip, "민지", channel="LIVE", **refused)
    api(
        "POST",
        "/customer/payment-methods",
        trip.token["민지"],
        422,
        "CARD_REJECTED",
        headers=key(),
        json={"billing_auth_key": "없는 키"},
    )
    monkeypatch.setenv("PORTONE_ALLOW_LIVE", "1")
    register(api, portone, trip, "민지", channel="LIVE")
    name = list(portone.keys)[-1]
    api(
        "POST",
        "/customer/payment-methods",
        trip.token["민지"],
        409,
        "CARD_ALREADY_REGISTERED",
        headers=key(),
        json={"billing_auth_key": name},
    )


def test_removed_card_is_deleted_at_portone(api, portone, trip):  # noqa: F811
    method, _ = (
        register(api, portone, trip, "민지"),
        register(api, portone, trip, "민지"),
    )
    api("DELETE", f"/customer/payment-methods/{method}", trip.token["민지"])
    assert len(portone.keys) == 1


def test_without_keys_payment_is_unavailable(api, portone, trip, monkeypatch):  # noqa: F811
    monkeypatch.delenv("PORTONE_V2_API_SECRET")
    api(
        "GET",
        "/customer/me/payment-settings",
        trip.token["민지"],
        503,
        "PAYMENT_UNAVAILABLE",
    )
