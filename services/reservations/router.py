from typing import Annotated

from fastapi import APIRouter, Query, Request

from backoffice.schemas import PathId
from core.auth import Customer
from core.http import ok
from core.idempotency import IdempotencyKey, fingerprint
from reservations import cancellation, service
from reservations.schemas import (
    CancellationIn,
    ReservationEdit,
    ReservationIn,
    ReservationQuery,
)

router = APIRouter(prefix="/api/v1/customer/reservations")


@router.post("", status_code=201)
async def create_reservation(
    request: Request, user: Customer, key: IdempotencyKey, body: ReservationIn
):
    return ok(
        request,
        await service.create_reservation(user, body, key, await fingerprint(request)),
        "예약 신청을 완료했습니다.",
    )


@router.get("")
async def list_reservations(
    request: Request, user: Customer, query: Annotated[ReservationQuery, Query()]
):
    return ok(
        request,
        await service.list_reservations(user, query),
        "예약 목록 조회를 완료했습니다.",
    )


@router.get("/{reservation_id}")
async def get_reservation(request: Request, user: Customer, reservation_id: PathId):
    return ok(
        request,
        await service.get_reservation(user, reservation_id),
        "예약 상세 조회를 완료했습니다.",
    )


@router.patch("/{reservation_id}")
async def update_reservation(
    request: Request, user: Customer, reservation_id: PathId, body: ReservationEdit
):
    return ok(
        request,
        await service.update_reservation(user, reservation_id, body),
        "예약 변경을 완료했습니다.",
    )


@router.post("/{reservation_id}/cancellations")
async def cancel_reservation(
    request: Request,
    user: Customer,
    reservation_id: PathId,
    key: IdempotencyKey,
    body: CancellationIn,
):
    return ok(
        request,
        await cancellation.cancel_reservation(
            user, reservation_id, body, key, await fingerprint(request)
        ),
        "예약 취소를 완료했습니다.",
    )
