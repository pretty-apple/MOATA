from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool, StringConstraints

from core.http import text


class SettingsEdit(BaseModel):
    is_dispatch_enabled: StrictBool = None
    is_benefit_enabled: StrictBool = None
    is_case_result_enabled: StrictBool = None
    is_location_agreed: StrictBool = None


class NoticeQuery(BaseModel):
    category: Literal["INVITATION", "DISPATCH", "TRIP", "PAYMENT", "CASE", "BENEFIT"] | None = None
    is_read: bool | None = None
    page: Annotated[int, Field(ge=1, le=100_000)] = 1
    size: Annotated[int, Field(ge=1, le=100)] = 20


class NoticeRead(BaseModel):
    is_read: Literal[True]


class PushTokenIn(BaseModel):
    device_id: text(100)
    platform: Literal["IOS", "ANDROID"]
    push_token: Annotated[str, StringConstraints(max_length=2000, pattern=r"^[!-~]+$")]
    app_version: text(30) | None = None
