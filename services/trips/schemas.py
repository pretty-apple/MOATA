from typing import Annotated

from pydantic import BaseModel, Field

from boarding.schemas import Lat, Lng
from core.http import text


class ArrivalIn(BaseModel):
    state_version: int
    bay_id: text(50)
    lat: Lat
    lng: Lng
    accuracy_meters: Annotated[float, Field(ge=0, allow_inf_nan=False)]


class StartIn(BaseModel):
    state_version: int
