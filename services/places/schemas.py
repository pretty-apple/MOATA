from typing import Annotated

from pydantic import BaseModel, Field

from core.http import text


class PlaceQuery(BaseModel):
    """검색어나 지도 핀 중 하나는 있어야 한다. 둘 다 오면 검색어로 찾는다."""

    query: text(100, 0) = ""
    lat: Annotated[float, Field(ge=-90, le=90)] | None = None
    lng: Annotated[float, Field(ge=-180, le=180)] | None = None
