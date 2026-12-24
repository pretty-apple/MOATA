"""계정·로그인 API의 요청 형식."""
from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

from core.http import text

LOGIN_ID = r"^[a-z0-9_]{4,20}$"
Password = Annotated[str, Field(min_length=8, max_length=64)]
OldPassword = Annotated[str, Field(min_length=1, max_length=64)]


def _past(day: date) -> date:
    if not date(1900, 1, 1) <= day < date.today():
        raise ValueError("생년월일이 아님")
    return day


class Term(BaseModel):
    terms_code: Literal["SERVICE", "PRIVACY", "LOCATION", "MARKETING"]
    terms_version: text(20)
    is_agreed: bool


Terms = Annotated[list[Term], Field(max_length=10)]


class PhoneIn(BaseModel):
    phone: text(20)
    purpose: Literal["SIGNUP", "PHONE_CHANGE", "POOL_ELIGIBILITY"]


class CodeIn(BaseModel):
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]


class CustomerSignup(BaseModel):
    login_id: Annotated[str, Field(pattern=LOGIN_ID)]
    password: Password
    password_confirm: OldPassword
    name: text(50)
    gender: Literal["FEMALE", "MALE"]
    birth_date: Annotated[date, AfterValidator(_past)]
    phone: text(20)
    proof: text(100)
    terms: Terms
    kakao_ticket: text(100) | None = None


class CustomerLogin(BaseModel):
    login_id: text(50)
    password: OldPassword
    device_name: text(100) | None = None


class CustomerEdit(BaseModel):
    name: text(50) | None = None
    phone: text(20) | None = None
    proof: text(100) | None = None


class Withdrawal(BaseModel):
    is_confirmed: Literal[True]
    reason: text(500, min_length=0) | None = None


class SocialLink(BaseModel):
    kakao_ticket: text(100)
    is_agreed: bool


class RefreshIn(BaseModel):
    refresh_token: Annotated[str, Field(max_length=2000)]


class DriverSignup(BaseModel):
    name: text(50)
    phone: Annotated[str, Field(pattern=r"^010[0-9]{8}$")]
    password: Password
    password_confirm: OldPassword
    terms: Terms


class DriverLogin(BaseModel):
    phone: text(20)
    password: OldPassword
    device_name: text(100) | None = None


class OperatorLogin(BaseModel):
    operator_account: text(50)
    password: OldPassword
