from typing import Annotated, Literal

from pydantic import BaseModel, Field

from boarding.schemas import Accuracy, Lat, Lng, ParticipantIds
from core.http import text

Meter = Annotated[int, Field(ge=0, le=2**31 - 1)]


class ArrivalIn(BaseModel):
    state_version: int
    bay_id: text(50)
    lat: Lat
    lng: Lng
    accuracy_meters: Accuracy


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
