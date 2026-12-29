from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from backoffice.schemas import Page, PathId
from core.auth import Customer, Driver
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from core.permissions import allowed
from payments import admin_views, benefits, calls, corrections, holds, service, views
from payments.schemas import (
    CallBenefitsIn,
    CardChangeIn,
    CardEdit,
    CardIn,
    CorrectionIn,
    CouponIn,
    DriverTripQuery,
    HoldDecisionIn,
    OrderQuery,
    PaymentIn,
    ReceiptQuery,
    RecheckIn,
    RefundIn,
    RefundQuery,
    TransactionQuery,
    TripQuery,
)

router = APIRouter(prefix="/api/v1")
READ = [Depends(allowed("PAYMENT_READ"))]
Refunder = Annotated[str, Depends(allowed("PAYMENT_WRITE"))]


@router.get("/customer/payment-methods")
async def list_cards(request: Request, user: Customer):
    return ok(
        request, await service.list_cards(user), "결제수단 목록 조회를 완료했습니다."
    )


@router.get("/customer/me/payment-settings")
async def get_payment_settings(request: Request, user: Customer):
    return ok(
        request,
        await service.get_payment_settings(user),
        "결제 설정 조회를 완료했습니다.",
    )


@router.post("/customer/payment-methods", status_code=201)
async def create_card(
    request: Request, user: Customer, key: IdempotencyKey, body: CardIn
):
    return ok(
        request,
        await service.create_card(user, body, key, await fingerprint(request)),
        "결제수단 등록을 완료했습니다.",
    )


@router.patch("/customer/payment-methods/{method_id}")
async def update_card(
    request: Request, user: Customer, method_id: PathId, body: CardEdit
):
    return ok(
        request,
        await service.update_card(user, method_id, body),
        "결제수단 수정을 완료했습니다.",
    )


@router.delete("/customer/payment-methods/{method_id}")
async def delete_card(request: Request, user: Customer, method_id: PathId):
    return ok(
        request,
        await service.delete_card(user, method_id),
        "결제수단 삭제를 완료했습니다.",
    )


@router.get("/customer/me/benefits")
async def get_benefits(request: Request, user: Customer):
    return ok(
        request, await benefits.get_benefits(user), "쿠폰·포인트 조회를 완료했습니다."
    )


@router.get("/customer/me/benefits/history")
async def list_benefit_history(
    request: Request, user: Customer, query: Annotated[Page, Query()]
):
    return ok(
        request,
        await benefits.list_benefit_history(user, query),
        "혜택 이력 조회를 완료했습니다.",
    )


@router.get("/customer/calls/{call_id}/benefits")
async def get_call_benefits(request: Request, user: Customer, call_id: PathId):
    return ok(
        request,
        await calls.get_call_benefits(user, call_id),
        "호출 혜택 조회를 완료했습니다.",
    )


@router.post("/customer/calls/{call_id}/benefits")
async def change_call_benefits(
    request: Request,
    user: Customer,
    call_id: PathId,
    key: IdempotencyKey,
    body: CallBenefitsIn,
):
    return ok(
        request,
        await calls.change_benefits(
            user, call_id, body, key, await fingerprint(request)
        ),
        "호출 혜택 적용을 완료했습니다.",
    )


@router.post("/customer/me/coupons", status_code=201)
async def create_coupon(
    request: Request, user: Customer, key: IdempotencyKey, body: CouponIn
):
    return ok(
        request,
        await benefits.create_coupon(user, body, key, await fingerprint(request)),
        "쿠폰 발급을 완료했습니다.",
    )


@router.get("/customer/trips")
async def list_my_trips(
    request: Request, user: Customer, query: Annotated[TripQuery, Query()]
):
    return ok(
        request,
        await views.list_my_trips(user, query),
        "이용 내역 조회를 완료했습니다.",
    )


@router.get("/customer/orders/{order_id}")
async def get_party_order(request: Request, user: Customer, order_id: PathId):
    return ok(
        request,
        await views.get_party_order(user, order_id),
        "일행 주문 조회를 완료했습니다.",
    )


@router.get("/customer/orders/{order_id}/fare-breakdown")
async def get_party_breakdown(request: Request, user: Customer, order_id: PathId):
    return ok(
        request,
        await views.get_party_breakdown(user, order_id),
        "일행 요금 근거 조회를 완료했습니다.",
    )


@router.get("/customer/orders/{order_id}/shares")
async def list_party_shares(request: Request, user: Customer, order_id: PathId):
    return ok(
        request,
        await views.list_party_shares(user, order_id),
        "일행 납부 상태 조회를 완료했습니다.",
    )


@router.get("/customer/orders/{order_id}/shares/me")
async def get_my_share(request: Request, user: Customer, order_id: PathId):
    return ok(
        request,
        await views.get_my_share(user, order_id),
        "내 분담금 조회를 완료했습니다.",
    )


@router.get("/customer/order-shares/{share_id}/breakdown")
async def get_share_breakdown(request: Request, user: Customer, share_id: PathId):
    return ok(
        request,
        await views.get_share_breakdown(user, share_id),
        "내 분담금 계산 근거 조회를 완료했습니다.",
    )


@router.get("/customer/trips/{trip_id}/receipt")
async def get_trip_receipt(request: Request, user: Customer, trip_id: PathId):
    return ok(
        request,
        await views.get_trip_receipt(user, trip_id),
        "분담금과 영수증 조회를 완료했습니다.",
    )


@router.post("/customer/order-shares/{share_id}/payments", status_code=201)
async def create_payment(
    request: Request,
    user: Customer,
    share_id: PathId,
    key: IdempotencyKey,
    body: PaymentIn,
):
    return ok(
        request,
        await service.create_payment(
            user, share_id, body, key, await fingerprint(request)
        ),
        "분담금 결제·재결제를 완료했습니다.",
    )


@router.get("/customer/payments/{payment_id}")
async def get_payment(request: Request, user: Customer, payment_id: PathId):
    return ok(
        request,
        await service.get_payment(user, payment_id),
        "결제 결과 조회를 완료했습니다.",
    )


@router.get("/customer/payments/{payment_id}/receipt")
async def get_payment_receipt(
    request: Request,
    user: Customer,
    payment_id: PathId,
    query: Annotated[ReceiptQuery, Query()],
):
    receipt = await views.get_payment_receipt(user, payment_id)
    if query.format == "TXT":
        return Response(
            views.format_receipt(receipt),
            media_type="text/plain",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="moata-{receipt["trip_no"]}.txt"'
                )
            },
        )
    return ok(request, receipt, "영수증 조회를 완료했습니다.")


@router.post("/customer/payments/{payment_id}/card-changes", status_code=202)
async def create_card_change(
    request: Request,
    user: Customer,
    payment_id: PathId,
    key: IdempotencyKey,
    body: CardChangeIn,
):
    return ok(
        request,
        await service.create_card_change(
            user, payment_id, body, key, await fingerprint(request)
        ),
        "카드 변경 요청을 접수했습니다.",
    )


@router.get("/customer/payments/{payment_id}/adjustments")
async def list_adjustments(request: Request, user: Customer, payment_id: PathId):
    return ok(
        request,
        await views.list_adjustments(user, payment_id),
        "결제 정정 내역 조회를 완료했습니다.",
    )


@router.post("/customer/payments/{payment_id}/corrections", status_code=202)
async def create_correction(
    request: Request,
    user: Customer,
    payment_id: PathId,
    key: IdempotencyKey,
    body: CorrectionIn,
):
    return ok(
        request,
        await corrections.create_correction(
            user, payment_id, body, key, await fingerprint(request)
        ),
        "이중 결제 확인 요청을 접수했습니다.",
    )


@router.get("/customer/payment-tasks/{task_id}")
async def get_payment_task(request: Request, user: Customer, task_id: PathId):
    return ok(
        request,
        await views.get_payment_task(user, task_id),
        "결제 작업 결과 조회를 완료했습니다.",
    )


@router.get("/driver/trips")
async def list_driver_trips(
    request: Request, user: Driver, query: Annotated[DriverTripQuery, Query()]
):
    return ok(
        request,
        await views.list_driver_trips(user, query),
        "기사 운행 내역 조회를 완료했습니다.",
    )


@router.get("/driver/trips/{trip_id}/fares")
async def get_driver_fares(request: Request, user: Driver, trip_id: PathId):
    return ok(
        request,
        await views.get_driver_fares(user, trip_id),
        "일행별 운임 조회를 완료했습니다.",
    )


@router.get("/admin/orders", dependencies=READ)
async def list_orders(request: Request, query: Annotated[OrderQuery, Query()]):
    return ok(
        request, await admin_views.list_orders(query), "주문 검색을 완료했습니다."
    )


@router.get("/admin/orders/{order_id}", dependencies=READ)
async def get_order(request: Request, order_id: PathId):
    return ok(
        request, await admin_views.get_order(order_id), "주문 상세 조회를 완료했습니다."
    )


@router.get("/admin/orders/{order_id}/fare-breakdown", dependencies=READ)
async def get_order_breakdown(request: Request, order_id: PathId):
    return ok(
        request,
        await admin_views.get_order_breakdown(order_id),
        "주문 요금 근거 조회를 완료했습니다.",
    )


@router.get("/admin/orders/{order_id}/payments", dependencies=READ)
async def list_order_payments(request: Request, order_id: PathId):
    return ok(
        request,
        await admin_views.list_order_payments(order_id),
        "주문 결제 시도 조회를 완료했습니다.",
    )


@router.get("/admin/payments/{payment_id}/transactions", dependencies=READ)
async def list_payment_transactions(request: Request, payment_id: PathId):
    return ok(
        request,
        await admin_views.list_payment_transactions(payment_id),
        "결제별 거래 조회를 완료했습니다.",
    )


@router.get("/admin/transactions", dependencies=READ)
async def list_transactions(
    request: Request, query: Annotated[TransactionQuery, Query()]
):
    return ok(
        request,
        await admin_views.list_transactions(query),
        "거래 내역 검색을 완료했습니다.",
    )


@router.get("/admin/transactions/{transaction_id}", dependencies=READ)
async def get_transaction(request: Request, transaction_id: PathId):
    return ok(
        request,
        await admin_views.get_transaction(transaction_id),
        "거래 상세 조회를 완료했습니다.",
    )


@router.get("/admin/payment-tasks/{task_id}", dependencies=READ)
async def get_admin_payment_task(request: Request, task_id: PathId):
    return ok(
        request,
        await admin_views.get_payment_task(task_id),
        "환불·재확인 결과 조회를 완료했습니다.",
    )


@router.post("/admin/payments/{payment_id}/rechecks", status_code=202)
async def create_recheck(
    request: Request,
    operator_id: Refunder,
    payment_id: PathId,
    key: IdempotencyKey,
    body: RecheckIn,
):
    return ok(
        request,
        await service.create_recheck(
            operator_id, payment_id, body, key, await fingerprint(request)
        ),
        "거래 재확인을 접수했습니다.",
    )


@router.get("/admin/refunds", dependencies=READ)
async def list_refunds(request: Request, query: Annotated[RefundQuery, Query()]):
    return ok(
        request, await admin_views.list_refunds(query), "환불 목록 조회를 완료했습니다."
    )


@router.get("/admin/calls/{call_id}/fare-policy", dependencies=READ)
async def get_call_policy(request: Request, call_id: PathId):
    return ok(
        request,
        await admin_views.get_call_policy(call_id),
        "적용 정책 조회를 완료했습니다.",
    )


@router.get("/admin/policies/{policy_id}", dependencies=READ)
async def get_policy(request: Request, policy_id: PathId):
    return ok(
        request,
        await admin_views.get_policy(policy_id),
        "적용 정책 조회를 완료했습니다.",
    )


@router.post("/admin/payments/{payment_id}/refunds", status_code=202)
async def create_refund(
    request: Request,
    operator_id: Refunder,
    payment_id: PathId,
    key: IdempotencyKey,
    body: RefundIn,
):
    return ok(
        request,
        await service.create_refund(
            operator_id, payment_id, body, key, await fingerprint(request)
        ),
        "환불 요청을 접수했습니다.",
    )


@router.post("/admin/order-shares/{share_id}/hold-decisions")
async def decide_hold(
    request: Request,
    operator_id: Refunder,
    share_id: PathId,
    key: IdempotencyKey,
    body: HoldDecisionIn,
):
    return ok(
        request,
        await holds.decide_hold(
            operator_id, share_id, body, key, await fingerprint(request)
        ),
        "청구 보류를 처리했습니다.",
    )
