import asyncio
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from core.auth import Driver, unauthorized
from core.http import ApiError, ok
from core.idempotency import IdempotencyKey, fingerprint
from core.permissions import allowed
from drivers import applications, files, reviews
from drivers.schemas import ApplicationIn, ApplicationQuery, DecisionIn, Kind

MAX_BYTES = 10 * 1024 * 1024
FORM_BYTES = 64 * 1024
uploading = asyncio.Semaphore(4)

router = APIRouter(prefix="/api/v1")
Reviewer = Annotated[str, Depends(allowed("DRIVER_REVIEW"))]


def _too_large() -> ApiError:
    return ApiError(413, "FILE_TOO_LARGE", "파일이 너무 큽니다.")


@router.post("/driver/documents", status_code=201)
async def upload_document(request: Request, user: Driver):
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise applications.invalid()
    if int(length) > MAX_BYTES + FORM_BYTES:
        raise _too_large()
    await applications.check_unused(user)
    try:
        async with request.form(max_files=1, max_fields=1) as form:
            kind, file = form.get("kind"), form.get("file")
            if kind not in get_args(Kind) or not isinstance(file, UploadFile):
                raise applications.invalid()
            async with uploading:
                data = await file.read()
                if len(data) > MAX_BYTES:
                    raise _too_large()
                if files.suffix(data) not in ((".jpg", ".png") if kind == "DRIVER_PHOTO" else (".jpg", ".png", ".pdf")):
                    raise ApiError(415, "UNSUPPORTED_FILE_TYPE", "지원하지 않는 파일입니다.")
                saved = await applications.save_document(user, kind, data)
    except HTTPException:
        raise applications.invalid() from None
    return ok(request, saved, "심사 서류 업로드를 완료했습니다.")


@router.post("/driver/applications", status_code=201)
async def submit_application(request: Request, user: Driver, key: IdempotencyKey, body: ApplicationIn):
    return ok(request, await applications.submit(user, body, key, await fingerprint(request)), "가입·차량 심사 신청을 완료했습니다.")


@router.get("/driver/applications/current")
async def read_current_application(request: Request, user: Driver):
    return ok(request, await applications.read_current(user), "심사 상태 조회를 완료했습니다.")


@router.get("/driver/vehicle-registrations/current")
async def read_current_vehicle(request: Request, user: Driver):
    return ok(request, await applications.read_vehicle(user), "현재 차량 조회를 완료했습니다.")


@router.get("/admin/applications")
async def read_applications(request: Request, user: Reviewer, query: Annotated[ApplicationQuery, Query()]):
    return ok(request, await reviews.read_list(query), "심사 신청 목록 조회를 완료했습니다.")


@router.get("/admin/applications/{application_id}")
async def read_application(request: Request, user: Reviewer, application_id: str):
    return ok(request, await reviews.read_detail(user, application_id), "심사 신청 상세 조회를 완료했습니다.")


@router.post("/admin/applications/{application_id}/decisions")
async def decide_application(request: Request, user: Reviewer, application_id: str, key: IdempotencyKey, body: DecisionIn):
    return ok(request, await reviews.decide(user, application_id, body, key, await fingerprint(request)), "심사 결정을 완료했습니다.")


@router.get("/local-files/{token}", include_in_schema=False)
async def read_local_file(token: str):
    path = files.read_local(token)
    if not path.is_file():
        raise unauthorized()
    return FileResponse(path, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
