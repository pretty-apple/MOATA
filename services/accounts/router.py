import re

from fastapi import APIRouter, Request

from accounts import customer, driver, kakao, operator, phone
from accounts.schemas import (CodeIn, CustomerEdit, CustomerLogin, CustomerSignup, DriverLogin, DriverSignup, LOGIN_ID, OperatorLogin,
                              PasswordReset, PhoneIn, PhoneProof, RefreshIn, SocialLink, Withdrawal)
from core.auth import Admin, Bearer, Customer, Driver, authenticate
from core.http import ApiError, ok
from core.idempotency import IdempotencyKey, fingerprint

router = APIRouter(prefix="/api/v1")


@router.post("/customer/phone-verifications", status_code=201)
async def send_code(request: Request, body: PhoneIn, sent: Bearer):
    member_id = None if body.purpose in ("SIGNUP", "PASSWORD_RESET") else await authenticate("customer", request, sent)
    ip = request.headers.get("x-forwarded-for", request.client.host).split(",")[-1].strip()
    return ok(request, await phone.send_code(body.phone, body.purpose, member_id, ip), "인증 문자 발송을 완료했습니다.")


@router.post("/customer/phone-verifications/{verification_id}/verify")
async def verify_code(request: Request, verification_id: str, body: CodeIn):
    return ok(request, await phone.verify_code(verification_id, body.code), "인증번호 확인을 완료했습니다.")


@router.post("/customer/accounts", status_code=201)
async def sign_up_customer(request: Request, key: IdempotencyKey, body: CustomerSignup):
    return ok(request, await customer.sign_up(body, key, await fingerprint(request)), "승객 회원가입을 완료했습니다.")


@router.get("/customer/accounts/login-id-availability")
async def login_id_availability(request: Request, login_id: str):
    if not re.fullmatch(LOGIN_ID, login_id):
        raise ApiError(400, "INVALID_LOGIN_ID", "아이디 형식을 확인해 주세요.")
    return ok(request, {"login_id": login_id, "is_available": await customer.login_id_available(login_id)}, "아이디 중복 확인을 완료했습니다.")


@router.get("/customer/accounts/me")
async def read_me(request: Request, user: Customer):
    return ok(request, await customer.read_me(user), "내 정보 조회를 완료했습니다.")


@router.patch("/customer/accounts/me")
async def edit_me(request: Request, user: Customer, body: CustomerEdit):
    return ok(request, await customer.edit_me(user, body), "내 정보 수정을 완료했습니다.")


@router.get("/customer/accounts/me/login-history")
async def login_history(request: Request, user: Customer):
    return ok(request, await customer.login_history(user, request.state.session_id), "로그인 이력 조회를 완료했습니다.")


@router.post("/customer/accounts/me/withdrawals")
async def withdraw(request: Request, user: Customer, body: Withdrawal):
    return ok(request, await customer.withdraw(user, body), "승객 회원탈퇴를 완료했습니다.")


@router.post("/customer/auth/sessions")
async def log_in_customer(request: Request, body: CustomerLogin):
    return ok(request, await customer.log_in(body), "승객 로그인을 완료했습니다.")


@router.post("/customer/auth/tokens")
async def refresh_customer(request: Request, body: RefreshIn):
    return ok(request, await customer.refresh(body.refresh_token), "승객 토큰 갱신을 완료했습니다.")


@router.post("/customer/auth/login-id-lookups")
async def find_login_id(request: Request, body: PhoneProof):
    return ok(request, await customer.find_login_id(body), "아이디 찾기를 완료했습니다.")


@router.post("/customer/auth/password-resets")
async def reset_password(request: Request, key: IdempotencyKey, body: PasswordReset):
    return ok(request, await customer.reset_password(body, key, await fingerprint(request)), "비밀번호 재설정을 완료했습니다.")


@router.get("/customer/auth/me")
async def read_customer_session(request: Request, user: Customer):
    return ok(request, await customer.read_session(user), "승객 세션 확인을 완료했습니다.")


@router.delete("/customer/auth/sessions/current")
async def log_out_customer(request: Request, user: Customer):
    return ok(request, await customer.log_out(user, request.state.session_id), "승객 로그아웃을 완료했습니다.")


@router.get("/customer/auth/kakao/start")
async def start_kakao(request: Request):
    return ok(request, await kakao.start("customer"), "카카오 로그인 시작을 완료했습니다.")


@router.get("/customer/auth/kakao/callback")
async def kakao_callback(request: Request, state: str, code: str | None = None, error: str | None = None):
    return ok(request, await customer.kakao_callback(code, state, error), "카카오 로그인 콜백을 완료했습니다.")


@router.post("/customer/auth/social-links")
async def link_kakao(request: Request, user: Customer, body: SocialLink):
    return ok(request, await customer.link_kakao(user, body), "카카오 계정 연결을 완료했습니다.")


@router.post("/driver/accounts", status_code=201)
async def sign_up_driver(request: Request, key: IdempotencyKey, body: DriverSignup):
    return ok(request, await driver.sign_up(body, key, await fingerprint(request)), "기사 회원가입을 완료했습니다.")


@router.post("/driver/auth/sessions")
async def log_in_driver(request: Request, body: DriverLogin):
    return ok(request, await driver.log_in(body), "기사 로그인을 완료했습니다.")


@router.get("/driver/auth/kakao/start")
async def start_driver_kakao(request: Request):
    return ok(request, await kakao.start("driver"), "카카오 로그인 시작을 완료했습니다.")


@router.get("/driver/auth/kakao/callback")
async def driver_kakao_callback(request: Request, state: str, code: str | None = None, error: str | None = None):
    return ok(request, await driver.kakao_callback(code, state, error), "카카오 로그인 콜백을 완료했습니다.")


@router.post("/driver/auth/social-links")
async def link_driver_kakao(request: Request, user: Driver, body: SocialLink):
    return ok(request, await driver.link_kakao(user, body), "카카오 계정 연결을 완료했습니다.")


@router.post("/driver/auth/tokens")
async def refresh_driver(request: Request, body: RefreshIn):
    return ok(request, await driver.refresh(body.refresh_token), "기사 토큰 갱신을 완료했습니다.")


@router.delete("/driver/auth/sessions/current")
async def log_out_driver(request: Request, user: Driver):
    return ok(request, await driver.log_out(user, request.state.session_id), "기사 로그아웃을 완료했습니다.")


@router.post("/driver/auth/password-resets")
async def reset_driver_password(request: Request, key: IdempotencyKey, body: PasswordReset):
    return ok(request, await driver.reset_password(body, key, await fingerprint(request)), "비밀번호 재설정을 완료했습니다.")


@router.post("/driver/accounts/me/withdrawals")
async def withdraw_driver(request: Request, user: Driver, body: Withdrawal):
    return ok(request, await driver.withdraw(user, body), "기사 회원탈퇴를 완료했습니다.")


@router.post("/admin/auth/sessions")
async def log_in_operator(request: Request, body: OperatorLogin):
    return ok(request, await operator.log_in(body), "운영자 로그인을 완료했습니다.")


@router.get("/admin/auth/me")
async def read_operator_session(request: Request, user: Admin):
    return ok(request, await operator.read_session(user, request.state.session_id), "운영자 세션·권한 조회를 완료했습니다.")


@router.delete("/admin/auth/sessions/current")
async def log_out_operator(request: Request, user: Admin):
    return ok(request, await operator.log_out(user, request.state.session_id), "운영자 로그아웃을 완료했습니다.")
