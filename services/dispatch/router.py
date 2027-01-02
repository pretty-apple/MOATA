from fastapi import APIRouter, Request

from core.auth import Customer
from core.db import db
from core.http import ApiError, ok
from core.idempotency import IdempotencyKey, fingerprint
from core.redis import r
from dispatch import cancel, driver_eta, views
from dispatch.schemas import CancelIn

router = APIRouter(prefix="/api/v1/customer")


@router.post("/calls/{call_id}/cancellations")
async def cancel_call(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: CancelIn):
    started = getattr(request.state, "started", None)
    data = await cancel.cancel_call(user, call_id, body, key, await fingerprint(request), started=started)
    return ok(request, data, "호출 취소를 완료했습니다.")


NOT_ASSIGNED = {
    "CALL_NOT_FOUND": (404, "호출을 찾을 수 없습니다."),
    "NOT_CALL_MEMBER": (403, "이 호출의 일행만 볼 수 있습니다."),
    "ASSIGNMENT_NOT_READY": (409, "확정된 배차가 없습니다."),
}


@router.get("/calls/{call_id}/assignment")
async def read_assignment(request: Request, user: Customer, call_id: str):
    try:
        async with db.connection() as conn:
            data = await views.assignment(conn, user, call_id)
    except views.ViewError as e:
        status, message = NOT_ASSIGNED[e.reason]
        raise ApiError(status, e.reason, message) from None
    data["driver_eta_seconds"] = await driver_eta.find_seconds(db.connection, r, data["trip_id"])
    return ok(request, data, "배정 조회를 완료했습니다.")


@router.get("/calls/{call_id}/cancellation-estimate")
async def estimate_cancellation(request: Request, user: Customer, call_id: str):
    started = getattr(request.state, "started", None)
    return ok(request, await cancel.estimate(user, call_id, started=started), "취소 수수료 조회를 완료했습니다.")
