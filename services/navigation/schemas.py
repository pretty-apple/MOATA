from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Status = Literal["OK", "NO_ROUTE", "TIMEOUT", "ERROR"]
Heading = Annotated[int, Field(ge=0, le=360)]


class Coordinate(BaseModel):
    lat: Annotated[float, Field(ge=-90, le=90)]
    lng: Annotated[float, Field(ge=-180, le=180)]


class RoutePoint(Coordinate):
    point_id: str
    heading_degrees: Heading | None = None


class RouteIn(BaseModel):
    depart_at: AwareDatetime
    origin: RoutePoint
    waypoints: list[RoutePoint] = []
    destination: RoutePoint


class Leg(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    distance_meters: int
    duration_seconds: int


class Maneuver(Coordinate):
    type: Literal["turn", "fork", "arrive"]
    modifier: Literal["left", "right", "uturn"] | None = None
    name: str
    along_meters: int
    point_id: str | None = None


class RouteOut(BaseModel):
    status: Status
    distance_meters: int | None = None
    duration_seconds: int | None = None
    legs: list[Leg] = []
    polyline: list[Coordinate] = []
    maneuvers: list[Maneuver] = []
    traffic_at: str | None = None


class TrackLeg(Coordinate):
    to: str
    begin: Annotated[float, Field(allow_inf_nan=False)]
    finish: Annotated[float, Field(allow_inf_nan=False)]
    states: Annotated[list[int], Field(max_length=10_000)]


class Track(BaseModel):
    map_version: str
    legs: Annotated[list[TrackLeg], Field(max_length=30)]
    turns_at_start: bool = False


class TrackedRoute(RouteOut):
    track: Track | None = None


class FasterRouteIn(BaseModel):
    track: Track
    along_meters: Annotated[float, Field(allow_inf_nan=False)]


class FasterRouteOut(BaseModel):
    status: Literal["FASTER", "SAME", "NO_TRAFFIC", "STALE", "TIMEOUT", "ERROR"]
    saved_seconds: int | None = None
    current_legs: list[Leg] = []
    route: TrackedRoute | None = None
    traffic_at: str | None = None


class Pickup(Coordinate):
    pickup_point_id: str
    heading_degrees: Heading | None = None  # 주면 이 방향으로 들어오는 경로만 찾는다


class Candidate(Coordinate):
    driver_id: str
    vehicle_id: str
    recorded_at: AwareDatetime
    heading_degrees: Heading | None = None


class PickupEtasIn(BaseModel):
    depart_at: AwareDatetime
    pickup: Pickup
    candidates: Annotated[list[Candidate], Field(min_length=1, max_length=30)]


class PickupEta(BaseModel):
    driver_id: str
    vehicle_id: str
    pickup_point_id: str
    status: Status
    distance_meters: int | None = None
    duration_seconds: int | None = None
    eta: str | None = None


class PickupEtasOut(BaseModel):
    results: list[PickupEta]
