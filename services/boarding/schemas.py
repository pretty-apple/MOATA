from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, StrictBool, model_validator

from core.http import text

Lat = Annotated[float, Field(ge=-90, le=90)]
Lng = Annotated[float, Field(ge=-180, le=180)]
Accuracy = Annotated[float, Field(ge=0, allow_inf_nan=False)]
ParticipantIds = Annotated[list[text(50)], Field(min_length=1, max_length=20)]


class BoardingIn(BaseModel):
    trip_id: text(50)
    pin: Annotated[str, Field(pattern=r"^[0-9]{4}$")] | None = None
    participant_ids: ParticipantIds


class ScanIn(BaseModel):
    trip_id: text(50)
    proposal_id: text(50)
    vehicle_code: text(50)
    is_all_on_board: StrictBool
    lat: Lat
    lng: Lng
    accuracy_meters: Accuracy
    located_at: AwareDatetime


class NoShowIn(BaseModel):
    trip_id: text(50)
    participant_ids: ParticipantIds
    is_contact_attempted: bool


class NonBoardingIn(BaseModel):
    description: text(2000, 0) | None = None


class MessageIn(BaseModel):
    body: text(500)


class ConfirmedLocation(BaseModel):
    lat: Lat
    lng: Lng
    description: text(200, 0) | None = None


class ContactIn(BaseModel):
    purpose: Literal["FIND_VEHICLE", "ASK_TO_WAIT", "ROAD_BLOCKED"]
    message: text(300, 0)
    is_approved: bool
    confirmed_location: ConfirmedLocation | None = None


class AnswerIn(BaseModel):
    turn: Annotated[int, Field(ge=1, le=2)]
    choice: Literal["WAIT", "CANNOT_WAIT", "AT_PICKUP", "ON_THE_WAY"] | None = None
    sample_rate: Annotated[int, Field(ge=8000, le=32000)] | None = None


class LiveStart(BaseModel):
    access_token: str
    turn: Annotated[int, Field(ge=1, le=2)]
    sample_rate: Annotated[int, Field(ge=8000, le=32000)]
    is_auto: bool = False


class LiveIn(BaseModel):
    type: Literal["start"]
    data: LiveStart


class LocationIn(BaseModel):
    lat: Lat
    lng: Lng
    note: text(200, 0) | None = None


class SafeNumberIn(BaseModel):
    trip_id: text(50)


class GuideQuery(BaseModel):
    lat: Lat | None = None
    lng: Lng | None = None

    @model_validator(mode="after")
    def both_or_neither(self) -> Self:
        if (self.lat is None) != (self.lng is None):
            raise ValueError("위도와 경도는 함께 보내야 한다")
        return self


class CheckInIn(GuideQuery):
    proposal_id: text(50)
