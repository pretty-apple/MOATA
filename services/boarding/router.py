from typing import Annotated

from fastapi import APIRouter, Query, Request

from boarding import contacts, guide, passengers
from boarding.schemas import BoardingIn, ContactIn, GuideQuery, MessageIn, NoShowIn
from core.auth import Customer, Driver
from core.http import ok, text
from core.idempotency import IdempotencyKey, fingerprint

router = APIRouter(prefix="/api/v1")


@router.post("/customer/calls/{call_id}/contact-requests", status_code=202)
async def request_contact(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: ContactIn):
    return ok(request, await contacts.request_contact(user, call_id, body, key, await fingerprint(request)), "AI 전화 요청을 접수했습니다.")


@router.get("/customer/contact-requests/{request_id}")
async def read_contact(request: Request, user: Customer, request_id: str):
    return ok(request, await contacts.read_contact(user, request_id), "AI 전화 결과 조회를 완료했습니다.")


@router.get("/customer/calls/{call_id}/pickup-guide")
async def read_guide(request: Request, user: Customer, call_id: str, query: Annotated[GuideQuery, Query()]):
    return ok(request, await guide.read_guide(user, call_id, query), "승차 안내 조회를 완료했습니다.")


@router.post("/driver/calls/{call_id}/boarding")
async def board(request: Request, user: Driver, call_id: str, body: BoardingIn):
    return ok(request, await passengers.board(user, call_id, body), "승객 탑승 확인을 완료했습니다.")


@router.post("/driver/calls/{call_id}/no-show")
async def mark_no_show(request: Request, user: Driver, call_id: str, body: NoShowIn):
    return ok(request, await passengers.mark_no_show(user, call_id, body), "승객 미탑승 처리를 완료했습니다.")


@router.get("/driver/calls/{call_id}/messages")
async def read_messages(request: Request, user: Driver, call_id: str, after: text(50) | None = None):
    return ok(request, await contacts.read_messages(user, call_id, after), "기사 메시지 조회를 완료했습니다.")


@router.post("/driver/calls/{call_id}/messages", status_code=201)
async def send_message(request: Request, user: Driver, call_id: str, key: IdempotencyKey, body: MessageIn):
    return ok(request, await contacts.send_message(user, call_id, body.body, key, await fingerprint(request)), "기사 메시지 보내기를 완료했습니다.")
