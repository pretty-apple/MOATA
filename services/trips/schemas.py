from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from boarding.schemas import Accuracy, Lat, Lng, ParticipantIds
from core.http import text

Meter = Annotated[int, Field(ge=0, le=2**31 - 1)]


class ArrivalIn(BaseModel):
    state_version: int
    bay_id: text(50)
    lat: Lat | None = None
    lng: Lng | None = None
    accuracy_meters: Accuracy | None = None
    is_manual: bool = False  # GPS가 잡히지 않아 기사가 확인 창에서 직접 도착을 눌렀다

    @model_validator(mode="after")
    def check_place(self) -> "ArrivalIn":
        missing = [self.lat, self.lng, self.accuracy_meters].count(None)
        if missing and not (self.is_manual and missing == 3):
            raise ValueError("위치는 빠짐없이 보내야 하고, 직접 누른 도착에서만 모두 비울 수 있습니다.")
        return self


class StartIn(BaseModel):
    state_version: int


class AlightingIn(BaseModel):
    trip_id: text(50)
    stop_sequence: int
    participant_ids: ParticipantIds
    meter_total_krw: Meter | None = None  # 비우면 운행을 끝낼 때 받은 금액을 구간 거리로 나눈다


class CompletionIn(BaseModel):
    state_version: int
    meter_total_krw: Meter


class InterruptionIn(CompletionIn):
    reason: Literal["VEHICLE_BREAKDOWN", "ACCIDENT", "ETC"]
    detail: text(500, 0) | None = None
    lat: Lat
    lng: Lng
