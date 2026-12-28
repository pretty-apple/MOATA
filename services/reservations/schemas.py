from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StringConstraints,
    model_validator,
)

from backoffice.schemas import Page
from core.http import text

Won = Annotated[int, Field(ge=0, le=10_000_000, strict=True)]


class Place(BaseModel):
    name: text(100)
    address: text(200)
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-180, le=180)]


class ReservationIn(BaseModel):
    """parent_call_id는 배차에 실패하거나 취소한 호출을 이어서 다시 예약할 때만 보낸다."""

    origin: Place
    destination: Place
    via: Place | None = None
    scheduled_at: AwareDatetime
    taxi_type: Literal["MEDIUM", "DELUXE"]
    headcount: Annotated[int, Field(ge=1, le=4, strict=True)]
    method_id: text(50)
    parent_call_id: text(50) | None = None

    @model_validator(mode="after")
    def check_via(self) -> Self:
        if self.via and self.taxi_type != "MEDIUM":
            raise ValueError("경유는 일반 택시만 된다")
        return self


class ReservationQuery(Page):
    status: (
        Literal[
            "REQUESTED",
            "PROVISIONAL",
            "CONFIRMED",
            "BOARDED",
            "COMPLETED",
            "CANCELED",
            "UNMATCHED",
            "NO_SHOW",
        ]
        | None
    ) = None


class ReservationEdit(BaseModel):
    """바꿀 것만 보낸다. confirmed_fare_estimate_krw는 승객이 화면에서 본 새 금액이다."""

    scheduled_at: AwareDatetime | None = None
    origin: Place | None = None
    destination: Place | None = None
    confirmed_fare_estimate_krw: Won

    @model_validator(mode="after")
    def check_change(self) -> Self:
        if not (self.scheduled_at or self.origin or self.destination):
            raise ValueError("바꿀 것이 하나는 있어야 한다")
        return self


class CancellationIn(BaseModel):
    """reason은 앱이 정한 이름이다(예: CHANGE_OF_PLAN)."""

    reason: Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z_]{0,49}$")]
    confirmed_fee_krw: Won
