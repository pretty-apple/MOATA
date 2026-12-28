from fastapi import APIRouter, Request

from backoffice.schemas import PathId
from boarding import safety
from boarding.schemas import GuideQuery, NonBoardingIn
from core.auth import Customer
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint

router = APIRouter(prefix="/api/v1/customer")


@router.post("/calls/{call_id}/share-links", status_code=201)
async def start_share(request: Request, user: Customer, call_id: PathId):
    return ok(request, await safety.start_share(user, call_id), "보호자 공유 시작을 완료했습니다.")


@router.delete("/share-links/{share_id}")
async def stop_share(request: Request, user: Customer, share_id: PathId):
    return ok(request, await safety.stop_share(user, share_id), "보호자 공유 종료를 완료했습니다.")


@router.post("/calls/{call_id}/safety-events", status_code=201)
async def record_emergency(request: Request, user: Customer, call_id: PathId, body: GuideQuery | None = None):
    return ok(request, await safety.record_emergency(user, call_id, body or GuideQuery()), "긴급 화면 열기 기록을 완료했습니다.")


@router.post("/calls/{call_id}/non-boarding-reports", status_code=201)
async def report_non_boarding(request: Request, user: Customer, call_id: PathId, key: IdempotencyKey, body: NonBoardingIn | None = None):
    return ok(request, await safety.report_non_boarding(user, call_id, body or NonBoardingIn(), key, await fingerprint(request)), "미탑승 신고를 완료했습니다.")
