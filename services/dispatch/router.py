from fastapi import APIRouter, Request

from core.auth import Customer
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from dispatch import cancel
from dispatch.schemas import CancelIn

router = APIRouter(prefix="/api/v1/customer")


@router.post("/calls/{call_id}/cancellations")
async def cancel_call(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: CancelIn):
    return ok(request, await cancel.cancel_call(user, call_id, body, key, await fingerprint(request)), "호출 취소를 완료했습니다.")
