from typing import Annotated, Literal

from pydantic import BaseModel, Field

from core.http import text

Label = Literal["HOME", "WORK", "SCHOOL", "ETC"]


class PlaceFields(BaseModel):
    """빈 장소는 400 INVALID_PLACE로 답하므로 여기서는 비어 있어도 받는다."""

    name: text(100, 0) | None = None
    address: text(200, 0) | None = None
    lat: Annotated[float, Field(ge=-90, le=90)] | None = None
    lng: Annotated[float, Field(ge=-180, le=180)] | None = None


class FavoriteIn(PlaceFields):
    label: Label


class FavoriteEdit(PlaceFields):
    """보낸 칸만 바꾼다."""

    label: Label | None = None
