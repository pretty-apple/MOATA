from pydantic import BaseModel, Field


class RideRequest(BaseModel):
    # 한국 범위 밖 좌표는 거절
    lat: float = Field(ge=33, le=39)
    lng: float = Field(ge=124, le=132)
    dest_lat: float = Field(ge=33, le=39)
    dest_lng: float = Field(ge=124, le=132)
