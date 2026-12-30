import datetime as dt
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field

from backoffice.schemas import Page, PeriodQuery
from core.http import text

POINT_LIMIT = 1000  # 한 번 결제할 때 쓸 수 있는 포인트 (비즈니스 규칙 정의서)

Won = Annotated[int, Field(ge=0, le=10_000_000, strict=True)]


class CardIn(BaseModel):
    """billing_auth_key는 결제사 화면이 준 값이다. 카드 번호를 받지 않는다."""

    billing_auth_key: text(200)
    label: text(30) | None = None
    is_default: bool = False


class CardEdit(BaseModel):
    label: text(30) | None = None
    is_default: Literal[True] | None = None


class PaymentIn(BaseModel):
    """confirmed_amount_krw는 승객이 화면에서 본 금액이다.

    그사이 바뀌었으면 결제하지 않는다. 0원이면 method_id가 없어도 된다.

    coupon_id와 point_krw는 명세에 없다. 호출할 때 고르지 않은 혜택을 결제할 때 고른다.
    둘 다 보내지 않으면 잡아 둔 혜택을 그대로 쓴다.
    """

    method_id: text(50) | None = None
    confirmed_amount_krw: Won
    coupon_id: text(50) | None = None
    point_krw: Annotated[Won, Field(le=POINT_LIMIT)] = 0


class CallBenefitsIn(BaseModel):
    """호출에 쓸 혜택. 쿠폰은 null, 포인트는 0이면 쓰지 않는다."""

    coupon_id: text(50) | None = None
    point_amount: Annotated[Won, Field(le=POINT_LIMIT)]


class CardChangeIn(BaseModel):
    new_method_id: text(50)


class CorrectionIn(BaseModel):
    """현장에서도 냈다는 신고.

    파일 업로드 API가 정해지기 전이라 파일 번호는 적어만 둔다.
    """

    on_site_paid_at: AwareDatetime
    on_site_amount_krw: Annotated[Won, Field(gt=0)]
    evidence_file_ids: Annotated[list[text(50)], Field(max_length=5)] = []


class CouponIn(BaseModel):
    coupon_code: Literal["FIRST_POOL"]


class RecheckIn(BaseModel):
    reason: text(500)
    case_id: text(50) | None = None


class RefundIn(BaseModel):
    """FULL이면 남은 금액 전체, PARTIAL이면 그보다 적은 금액.

    order_id와 share_id는 다른 결제를 환불하지 않게 대조한다.
    """

    type: Literal["FULL", "PARTIAL"]
    amount_krw: Annotated[Won, Field(gt=0)]
    order_id: text(50)
    share_id: text(50)
    reason: text(500)
    case_id: text(50) | None = None


class HoldDecisionIn(BaseModel):
    decision: Literal["CHARGE", "VOID"]
    reason: text(500)


class ReceiptQuery(BaseModel):
    format: Literal["JSON", "TXT"] = "JSON"


class TripQuery(Page):
    """날짜는 한국 시간이고 to 날짜도 들어간다."""

    filter: Literal["ALL", "COMPLETED", "CANCELED"] = "ALL"
    start: Annotated[dt.date | None, Field(alias="from")] = None
    to: dt.date | None = None


class DriverTripQuery(Page):
    date: dt.date | None = None


class OrderQuery(PeriodQuery):
    keyword: text(50, 0) | None = None
    status: Literal["ESTIMATED", "FINALIZED", "BILLED", "VOIDED"] | None = None
    is_check_required: bool = False


class TransactionQuery(PeriodQuery):
    order_id: text(50, 0) | None = None
    payment_id: text(50, 0) | None = None
    kind: Literal["APPROVAL", "CANCEL", "REFUND"] | None = None
    status: Literal["PROCESSING", "CHECKING", "SUCCEEDED", "FAILED"] | None = None


class RefundQuery(Page):
    keyword: text(50, 0) | None = None
    status: (
        Literal[
            "REQUESTED", "REVIEWING", "PROCESSING", "REFUNDED", "REJECTED", "FAILED"
        ]
        | None
    ) = None
