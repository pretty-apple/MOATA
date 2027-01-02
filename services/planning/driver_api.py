from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

from core.auth import Driver
from core.db import db
from core.http import ApiError, ok, utc_z
from core.idempotency import IdempotencyKey, fingerprint, once
from dispatch import repository as repo
from planning.contract import PlanningError
from planning.supply import ledger, offers

router = APIRouter(prefix="/api/v1/driver/zone-recommendations")
DECISIONS = {"ACCEPT": "ACCEPTED", "DECLINE": "DECLINED"}
REFUSED = {
    "NOT_FOUND": (404, "RECOMMENDATION_NOT_FOUND", "추천을 찾을 수 없습니다."),
    "EXPIRED": (409, "RECOMMENDATION_EXPIRED", "답할 시간이 지난 추천입니다."),
    "CLOSED": (409, "RECOMMENDATION_CLOSED", "이미 끝난 추천입니다."),
    "DRIVER_BUSY": (409, "DRIVER_BUSY", "먼저 온 배차 요청에 답해 주세요."),
}
UNAVAILABLE = (503, "DISPATCH_UNAVAILABLE", "지금은 처리할 수 없습니다. 잠시 후 다시 시도해 주세요.")


class Reply(BaseModel):
    decision: Literal["ACCEPT", "DECLINE"]


@router.get("/current")
async def read_current(request: Request, user: Driver):
    async with db.connection() as conn:
        r = await offers.read_current(conn, user)
    data = r and {
        "recommendation_id": r["recommendation_id"], "status": r["status"], "expires_at": utc_z(r["expires_at"]),
        "pickup_zone": {"pickup_zone_id": r["zone_id"], "name": r["name"], "lat": r["lat"], "lng": r["lng"]},
        "reasons": r["reasons"], "expected_people": None, "distance_meters": r["distance_meters"], "drive_seconds": r["drive_seconds"],
        "is_replay": False}
    return ok(request, data, "추천 조회를 완료했습니다.")


@router.post("/{recommendation_id}/responses")
async def reply(request: Request, user: Driver, recommendation_id: str, key: IdempotencyKey, body: Reply):
    decision = DECISIONS[body.decision]
    async with db.connection() as conn:
        async with conn.transaction():
            is_saved = await repo.row(conn, "select 1 from idempotency_keys where user_id = %s and key = %s", user, key)
        if not is_saved:  # respond는 끝낸 기록을 커밋한 뒤 오류를 알린다. once 안에서 부르면 그 기록까지 되돌아간다
            try:
                await ledger.respond(conn, recommendation_id, user, decision)
            except PlanningError as e:
                raise ApiError(*REFUSED.get(str(e), UNAVAILABLE)) from None

        async def work():
            return ok(request, {"recommendation_id": recommendation_id, "status": decision}, "추천 응답을 완료했습니다.")
        return await once(conn, user, key, await fingerprint(request), work)
