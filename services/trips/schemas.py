from typing import Annotated

from pydantic import BaseModel, Field

from boarding.schemas import Lat, Lng, ParticipantIds
from core.http import text

Meter = Annotated[int, Field(ge=0, le=2**31 - 1)]


class ArrivalIn(BaseModel):
    state_version: int
    bay_id: text(50)
    lat: Lat
    lng: Lng
    accuracy_meters: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class StartIn(BaseModel):
    state_version: int


class AlightingIn(BaseModel):
    trip_id: text(50)
    stop_sequence: int
    participant_ids: ParticipantIds
    meter_total_krw: Meter
