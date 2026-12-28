from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, model_validator

from core.http import text

INQUIRIES = ("CALL", "POOL", "FARE", "ACCOUNT")
REPORTS = (
    "VEHICLE_MISMATCH",
    "PASSENGER_DISCOMFORT",
    "EXTRA_CHARGE",
    "EARLY_DROPOFF",
)


class CustomerCaseIn(BaseModel):
    """문의나 불편 신고. 미탑승, 이중 결제, 분실물은 다른 API로 받는다."""

    category: Literal[INQUIRIES + REPORTS]
    body: text(2000, 0) | None = None
    trip_id: text(50) | None = None
    reported_plate_number: text(20) | None = None

    @model_validator(mode="after")
    def check_report(self) -> Self:
        if self.category in REPORTS and self.trip_id is None:
            raise ValueError("신고는 어느 운행인지 있어야 한다")
        if self.reported_plate_number and self.category != "VEHICLE_MISMATCH":
            raise ValueError("차량 번호는 차량이 다를 때만 받는다")
        return self


class LostItemIn(BaseModel):
    item_name: text(100, 0) | None = None
    features: text(500, 0) | None = None
    lost_location: text(200, 0) | None = None
    lost_at: AwareDatetime | None = None
