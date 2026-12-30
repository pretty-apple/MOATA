from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from calls.schemas import Place
from core.http import text
from reservations.schemas import Won

Tag = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z_]{0,29}$")]


class DestinationIn(BaseModel):
    destination: Place
    confirmed_fare_estimate_krw: Won


class ReviewIn(BaseModel):
    """tags는 앱이 정한 이름이다(예: SAFE_DRIVING). 목록이 정해지지 않아 모양만 본다."""

    rating: Annotated[int, Field(ge=1, le=5, strict=True)] | None = None
    tags: Annotated[list[Tag], Field(max_length=10)] = []
    comment: text(300, 0) | None = None
