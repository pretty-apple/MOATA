from typing import Annotated, Literal

from fastapi import Path
from pydantic import AwareDatetime, BaseModel, Field

from core.http import text


PathId = Annotated[text(50), Path()]


class Page(BaseModel):
    page: Annotated[int, Field(ge=1, le=100_000)] = 1
    size: Annotated[int, Field(ge=1, le=100)] = 20


class PeriodQuery(Page):
    start: Annotated[AwareDatetime | None, Field(alias="from")] = None
    to: AwareDatetime | None = None


class AuditQuery(PeriodQuery):
    operator_id: text(50, 0) | None = None
    action_group: Literal["LOGIN", "CHANGE", "DENIED"] | None = None
    target_type: text(50, 0) | None = None
    target_id: text(200, 0) | None = None


class DriverQuery(Page):
    keyword: text(50, 0) | None = None
    affiliation: text(50, 0) | None = None
    account_status: Literal["PENDING", "ACTIVE", "SUSPENDED", "WITHDRAWN"] | None = None
    duty_status: Literal["OFFLINE", "ONLINE", "ASSIGNED", "ON_TRIP"] | None = None


class TripQuery(PeriodQuery):
    keyword: text(50, 0) | None = None
    status: Literal["ASSIGNED", "IN_PROGRESS", "COMPLETED", "CANCELED", "INTERRUPTED"] | None = None


class PoolQuery(PeriodQuery):
    keyword: text(50, 0) | None = None
    status: Literal["PROPOSED", "MATCHED", "COMPLETED", "CLOSED"] | None = None


class RegistrationQuery(Page):
    at: AwareDatetime | None = None


class ZoneQuery(BaseModel):
    event_venue_id: text(50) | None = None


class AccuracyQuery(BaseModel):
    hours: Annotated[int, Field(ge=1, le=168)] = 24


class PaymentTaskQuery(Page):
    keyword: text(50, 0) | None = None
    kind: Literal["REFUND", "RECHECK", "DUPLICATE_CORRECTION", "CARD_CHANGE"] | None = None
    status: Literal["QUEUED", "PROCESSING", "CHECKING", "SUCCEEDED", "FAILED"] | None = None
