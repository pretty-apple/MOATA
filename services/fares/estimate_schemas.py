from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator

Lat = Annotated[float, Field(ge=-90, le=90)]
Lng = Annotated[float, Field(ge=-180, le=180)]


class TripIn(BaseModel):
    origin_lat: Lat
    origin_lng: Lng
    dest_lat: Lat
    dest_lng: Lng


class PoolEstimateIn(TripIn):
    passenger_count: Annotated[int, Field(ge=1)]
    taxi_type: Literal["MEDIUM", "LARGE"] = "MEDIUM"


class RouteEstimateIn(TripIn):
    via_lat: Lat | None = None
    via_lng: Lng | None = None
    passenger_count: Annotated[int, Field(ge=1, le=4)] = 1
    depart_at: AwareDatetime | None = None  # 예약이면 탈 시각. 비우면 지금이다

    @model_validator(mode="after")
    def has_whole_via(self) -> Self:
        if (self.via_lat is None) != (self.via_lng is None):
            raise ValueError("경유지는 위도와 경도가 모두 있어야 한다")
        return self
