from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field

from core.http import text


class CaseIn(BaseModel):
    category: Literal["CALL", "FARE", "ACCOUNT", "APPLICATION"]
    body: text(2000, 0) | None = None
    trip_id: text(50) | None = None


class CaseQuery(BaseModel):
    status: Literal["RECEIVED", "IN_PROGRESS", "RESOLVED"] | None = None
    page: Annotated[int, Field(ge=1, le=100_000)] = 1
    size: Annotated[int, Field(ge=1, le=100)] = 20


class FoundItemIn(BaseModel):
    item_name: text(100, 0) | None = None
    features: text(500, 0) | None = None
    found_location: text(200, 0) | None = None
    found_at: AwareDatetime | None = None
