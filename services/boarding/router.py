from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from boarding import contacts, guide, passengers, shares
from boarding.current import invalid
from boarding.schemas import AnswerIn, BoardingIn, ContactIn, GuideQuery, LocationIn, MessageIn, NoShowIn, SafeNumberIn
from core.auth import Customer, Driver
from core.http import ok, text
from core.idempotency import IdempotencyKey, fingerprint

router = APIRouter(prefix="/api/v1")
AUDIO_SECONDS, FORM_BYTES = 15, 4096


@router.post("/customer/calls/{call_id}/contact-requests", status_code=202)
async def request_contact(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: ContactIn):
    return ok(request, await contacts.request_contact(user, call_id, body, key, await fingerprint(request)), "AI 전화 요청을 접수했습니다.")


@router.get("/customer/contact-requests/{request_id}")
async def read_contact(request: Request, user: Customer, request_id: str):
    return ok(request, await contacts.read_contact(user, request_id), "AI 전화 결과 조회를 완료했습니다.")


@router.get("/customer/calls/{call_id}/pickup-guide")
async def read_guide(request: Request, user: Customer, call_id: str, query: Annotated[GuideQuery, Query()]):
    return ok(request, await guide.read_guide(user, call_id, query), "승차 안내 조회를 완료했습니다.")


@router.get("/driver/calls/{call_id}/boarding")
async def read_boarding(request: Request, user: Driver, call_id: str):
    return ok(request, await passengers.read_boarding(user, call_id), "승객 탑승 상태 조회를 완료했습니다.")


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


@router.get("/driver/calls/{call_id}/contact-requests")
async def read_questions(request: Request, user: Driver, call_id: str):
    return ok(request, await contacts.read_questions(user, call_id), "승객 질문 조회를 완료했습니다.")


@router.post("/driver/contact-requests/{request_id}/answers")
async def answer_question(request: Request, user: Driver, request_id: str):
    length = request.headers.get("content-length", "")
    if (not length.isdecimal() or int(length) > AUDIO_SECONDS * 32000 * 2 + FORM_BYTES
            or not request.headers.get("content-type", "").startswith("multipart/form-data")):
        raise invalid()
    try:
        async with request.form(max_files=1, max_fields=3) as form:
            file = form.get("audio")
            body = AnswerIn(turn=form.get("turn"), choice=form.get("choice"), sample_rate=form.get("sample_rate"))
            audio = await file.read() if isinstance(file, UploadFile) else None
    except (HTTPException, ValidationError):
        raise invalid() from None
    if (audio is None) == (body.choice is None) or (audio is None) != (body.sample_rate is None):
        raise invalid()
    if audio is not None and (not audio or len(audio) % 2 or len(audio) > AUDIO_SECONDS * body.sample_rate * 2):
        raise invalid()
    return ok(request, await contacts.answer(user, request_id, body.turn, body.choice, audio, body.sample_rate or 0),
              "승객 질문에 답하기를 완료했습니다.")


@router.post("/driver/calls/{call_id}/safe-number-calls", status_code=201)
async def connect_safe_number(request: Request, user: Driver, call_id: str, key: IdempotencyKey, body: SafeNumberIn):
    return ok(request, await shares.connect_safe_number(user, call_id, body.trip_id, key, await fingerprint(request)), "안심번호 연결을 완료했습니다.")


@router.get("/driver/calls/{call_id}/location-shares")
async def read_locations(request: Request, user: Driver, call_id: str):
    return ok(request, await shares.read_locations(user, call_id), "승객 위치 조회를 완료했습니다.")


@router.post("/customer/calls/{call_id}/location-shares", status_code=201)
async def share_location(request: Request, user: Customer, call_id: str, body: LocationIn):
    return ok(request, await shares.share_location(user, call_id, body), "내 위치 보내기를 완료했습니다.")


@router.get("/public/share-links/{share_token}")
async def read_guardian_page(request: Request, share_token: str):
    return ok(request, await shares.read_guardian_page(share_token), "보호자 공유 화면 조회를 완료했습니다.")
