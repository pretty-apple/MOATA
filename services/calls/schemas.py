import re
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from core.http import text

UTC_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)")


def _read_utc(value: Any) -> datetime:
    if not isinstance(value, str) or not UTC_TIME.fullmatch(value):
        raise ValueError("UTC ISO 시각이 아니다")
    return datetime.fromisoformat(value)


Id = text(100)
UtcTime = Annotated[datetime, BeforeValidator(_read_utc)]


def _whole(low: int, high: int):
    return Annotated[int, Field(strict=True, ge=low, le=high)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Place(Strict):
    name: text(100)
    address: text(200)
    lat: Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
    lng: Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]


class CallIn(Strict):
    """형식만 본다. 서로 맞지 않는 조건과 준비 시각은 create에서 본다."""
    mode: Literal["SOLO", "PARTY_ONLY", "EXTERNAL_POOL"]
    origin: Place
    destination: Place
    taxi_type: Literal["MEDIUM", "LARGE", "DELUXE"]
    headcount: _whole(1, 100)
    ready_at: UtcTime
    wait_limit_minutes: _whole(1, 120)
    payment_type: Literal["CARD", "ON_SITE"]
    parent_call_id: Id | None = None  # 배차에 실패한 예약을 이어서 부를 때만 보낸다
    group_id: Id | None = None
    route_plan_id: Id | None = None
    via: Place | None = None
    preferred_zone_id: Id | None = None
    gender_rule: Literal["SAME_GENDER", "ANY"] | None = None
    walk_limit_minutes: _whole(0, 60) | None = None
    detour_limit_minutes: _whole(0, 120) | None = None
    max_size: _whole(1, 100) | None = None
    method_id: Id | None = None
    coupon_id: Id | None = None
    point_amount: _whole(0, 1000) | None = 0

    @model_validator(mode="after")
    def _has_required(self) -> Self:
        if (self.group_id is None) != (self.route_plan_id is None) or self.mode == "PARTY_ONLY" and self.group_id is None:
            raise ValueError("초대 일행은 일행과 경로가 모두 있어야 한다")
        if self.mode == "EXTERNAL_POOL" and self.gender_rule is None:
            raise ValueError("외부 동승은 성별 조건이 있어야 한다")
        if self.payment_type == "CARD" and self.method_id is None:
            raise ValueError("카드 결제는 카드가 있어야 한다")
        return self


class ConversionQuery(Strict):
    target_mode: Literal["SOLO", "PARTY_ONLY"]
    route_plan_id: Id | None = None

    @model_validator(mode="after")
    def _has_no_solo_route(self) -> Self:
        if self.target_mode == "SOLO" and self.route_plan_id is not None:
            raise ValueError("혼자 타기에는 일행 경로가 없다")
        return self


class ConversionIn(ConversionQuery):
    confirmed_fare_estimate_krw: _whole(0, 2**31 - 1)  # 화면에 보인 총액
    quote_id: Annotated[str, Field(pattern=r"^cq_[0-9a-f]{32}$")]

    @model_validator(mode="after")
    def _has_party_route(self) -> Self:
        if self.target_mode == "PARTY_ONLY" and self.route_plan_id is None:
            raise ValueError("일행 전용은 모두가 확인한 경로가 있어야 한다")
        return self
