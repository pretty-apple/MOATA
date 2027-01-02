import re
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, Field, model_validator

from core.http import text

Kind = Literal["DRIVER_LICENSE", "TAXI_LICENSE", "VEHICLE_REGISTRATION", "DRIVER_PHOTO"]
ApplicationType = Literal["SIGNUP", "VEHICLE_CHANGE"]
Decision = Literal["APPROVED", "NEEDS_INFO", "REJECTED"]
DocumentIds = Annotated[list[text(50)], Field(max_length=4)]


def _plate(value: str) -> str:
    found = re.fullmatch(r"([가-힣]{2})\s*([0-9]{2,3})\s*([가-힣])\s*([0-9]{4})", value)
    if not found:
        raise ValueError("차량번호 모양이 아니다")
    region, front, letter, back = found.groups()
    return f"{region} {front}{letter} {back}"


class ApplicationIn(BaseModel):
    type: ApplicationType
    previous_application_id: text(50) | None = None
    taxi_license_no: text(30) | None = None
    plate_number: Annotated[text(20), AfterValidator(_plate)]
    taxi_type: Literal["MEDIUM", "LARGE", "DELUXE"]
    capacity: Annotated[int, Field(ge=1, le=10)]
    ownership: Literal["PERSONAL", "CORPORATE"] = "PERSONAL"
    company_name: text(50) | None = None
    model: text(30) | None = None
    color: text(20) | None = None
    document_ids: DocumentIds

    @model_validator(mode="after")
    def _company(self) -> Self:
        if (self.ownership == "CORPORATE") != bool(self.company_name):
            raise ValueError("소속 회사는 법인택시만 쓴다")
        return self


class DecisionIn(BaseModel):
    decision: Decision
    reason: text(500, 0) | None = None
    resubmit_document_ids: DocumentIds = []
    version: int


class ApplicationQuery(BaseModel):
    keyword: text(50, 0) | None = None
    type: ApplicationType | None = None
    status: Literal["SUBMITTED", "NEEDS_INFO", "APPROVED", "REJECTED"] | None = None
    start: Annotated[AwareDatetime | None, Field(alias="from")] = None
    to: AwareDatetime | None = None
    page: Annotated[int, Field(ge=1, le=100_000)] = 1
    size: Annotated[int, Field(ge=1, le=100)] = 20
