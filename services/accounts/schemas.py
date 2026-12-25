from datetime import date
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, Field, model_validator

from core.http import text

LOGIN_ID = r"^[a-z0-9_]{4,20}$"
Password = Annotated[str, Field(min_length=8, max_length=64)]
OldPassword = Annotated[str, Field(min_length=1, max_length=64)]


def past_date(day: date) -> date:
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
    purpose: Literal["SIGNUP", "PHONE_CHANGE", "POOL_ELIGIBILITY", "PASSWORD_RESET"]


class CodeIn(BaseModel):
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]


class CustomerSignup(BaseModel):
    login_id: Annotated[str, Field(pattern=LOGIN_ID)] | None = None
    password: Password | None = None
    password_confirm: OldPassword | None = None
    name: text(50)
    gender: Literal["FEMALE", "MALE"]
    birth_date: Annotated[date, AfterValidator(past_date)]
    phone: text(20) | None = None
    proof: text(100) | None = None
    terms: Terms
    kakao_ticket: text(100) | None = None

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        own = [self.login_id, self.password, self.password_confirm, self.phone, self.proof]
        if any(own) if self.kakao_ticket else not all(own):
            raise ValueError("아이디 가입과 카카오 가입 중 하나만 된다")
        return self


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
    phone: Annotated[str, Field(pattern=r"^010[0-9]{8}$")] | None = None
    proof: text(100) | None = None
    password: Password | None = None
    password_confirm: OldPassword | None = None
    terms: Terms
    kakao_ticket: text(100) | None = None

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        if any([self.password, self.password_confirm]) if self.kakao_ticket else not all([self.phone, self.proof, self.password, self.password_confirm]):
            raise ValueError("비밀번호 가입과 카카오 가입 중 하나만 된다")
        return self


class PhoneProof(BaseModel):
    phone: Annotated[str, Field(pattern=r"^010[0-9]{8}$")]
    proof: text(100)


class PasswordReset(PhoneProof):
    password: Password
    password_confirm: OldPassword


class DriverLogin(BaseModel):
    phone: text(20)
    password: OldPassword
    device_name: text(100) | None = None


class OperatorLogin(BaseModel):
    operator_account: text(50)
    password: OldPassword
