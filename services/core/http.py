"""/api/v1 공통 응답 형식과 오류 처리. 규칙은 노션 API 명세서의 "공통 규칙"이다.

    @router.post("", status_code=201)
    async def create(request: Request, user: Customer, body: CallIn) -> Envelope[CallOut]:
        raise ApiError(409, "ACTIVE_CALL_EXISTS", "진행 중인 호출이 있습니다.")   # 실패
        return ok(request, call, "호출 신청을 완료했습니다.")                     # 성공
"""
import logging
import time
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StringConstraints
from starlette.exceptions import HTTPException

log = logging.getLogger("uvicorn.error")


def utc_z(at: datetime | None = None) -> str:
    """명세의 시각 표기: UTC, 초까지, 끝에 Z."""
    return (at or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(max_length: int, min_length: int = 1):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=min_length, max_length=max_length, pattern=r"^[^\x00]*$")]


class Envelope[T](BaseModel):
    status_code: int
    timestamp: str
    path: str
    message: str
    data: T | None
    error: str | None


class ApiError(Exception):
    def __init__(self, status_code: int, error: str, message: str):
        super().__init__(error)
        self.status_code, self.error, self.message = status_code, error, message


def _envelope(request: Request, status_code: int, message: str, data: Any = None, error: str | None = None) -> dict:
    return {"status_code": status_code, "timestamp": utc_z(), "path": request.url.path,
            "message": message, "data": data, "error": error}


def ok(request: Request, data: Any, message: str) -> dict:
    return _envelope(request, request.scope["route"].status_code or 200, message, data)


def _failed(request: Request, status_code: int, error: str, message: str, headers=None) -> JSONResponse:
    return JSONResponse(_envelope(request, status_code, message, error=error), status_code, headers)


def _is_v1(request: Request) -> bool:
    return request.url.path.startswith("/api/v1/")


def install(app: FastAPI) -> None:
    @app.middleware("http")
    async def refuse_nul(request: Request, call_next):
        request.state.started = time.monotonic()  # 인증·연결 대기 전의 수신 시각. 배차 응답 마감에 쓴다
        if "\x00" in request.scope["path"]:
            return _failed(request, 400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, e: ApiError):
        return _failed(request, e.status_code, e.error, e.message)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, e: RequestValidationError):
        if not _is_v1(request):
            return await request_validation_exception_handler(request, e)
        # 어느 칸이 틀렸는지는 로그에만 남긴다. 입력값은 비밀번호일 수 있어 적지 않는다
        log.warning("400 %r %s", request.url.path, [(x["loc"], x["type"]) for x in e.errors()])
        return _failed(request, 400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, e: HTTPException):
        if not _is_v1(request):
            return await http_exception_handler(request, e)
        return _failed(request, e.status_code, HTTPStatus(e.status_code).name, str(e.detail), e.headers)

    @app.exception_handler(Exception)  # 오류 내용은 서버 로그에만 남는다
    async def crashed(request: Request, e: Exception):
        return _failed(request, 500, "INTERNAL_SERVER_ERROR", "서버 오류가 발생했습니다.")
