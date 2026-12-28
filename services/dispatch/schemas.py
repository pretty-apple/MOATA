from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictInt

from core.http import text


class CancelIn(BaseModel):
    reason: Literal["CHANGE_OF_PLAN", "LONG_WAIT", "OTHER_TRANSPORT", "ETC"]
    detail: text(500, 0) | None = None
    confirmed_fee_krw: Annotated[StrictInt, Field(ge=0)]
    state_version: StrictInt | None = None
    trip_id: text(50) | None = None
