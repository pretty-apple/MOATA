import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from boarding import contacts, guide, passengers, riders, shares
from boarding.current import invalid
from boarding.schemas import AnswerIn, BoardingIn, CheckInIn, ContactIn, GuideQuery, LiveIn, LocationIn, MessageIn, NoShowIn, SafeNumberIn, ScanIn
from core.auth import Customer, Driver, check_session, read_token
from core.http import ApiError, ok, text
from core.idempotency import IdempotencyKey, fingerprint

router = APIRouter(prefix="/api/v1")
AUDIO_SECONDS, FORM_BYTES, START_SECONDS, CONFIRM_SECONDS = 15, 4096, 5, 3


@router.post("/customer/calls/{call_id}/contact-requests", status_code=202)
async def request_contact(request: Request, user: Customer, call_id: str, key: IdempotencyKey, body: ContactIn):
    return ok(request, await contacts.request_contact(user, call_id, body, key, await fingerprint(request)), "AI 전화 요청을 접수했습니다.")


@router.get("/customer/contact-requests/{request_id}")
async def read_contact(request: Request, user: Customer, request_id: str):
    return ok(request, await contacts.read_contact(user, request_id), "AI 전화 결과 조회를 완료했습니다.")


@router.get("/customer/calls/{call_id}/pickup-guide")
async def read_guide(request: Request, user: Customer, call_id: str, query: Annotated[GuideQuery, Query()]):
    return ok(request, await guide.read_guide(user, call_id, query), "승차 안내 조회를 완료했습니다.")


@router.get("/customer/calls/{call_id}/boarding")
async def read_my_boarding(request: Request, user: Customer, call_id: str):
    return ok(request, await riders.read_boarding(user, call_id), "탑승 상태 조회를 완료했습니다.")


@router.post("/customer/calls/{call_id}/boarding")
async def scan_vehicle(request: Request, user: Customer, call_id: str, body: ScanIn):
    return ok(request, await riders.scan_vehicle(user, call_id, body), "탑승 확인을 완료했습니다.")


@router.get("/customer/calls/{call_id}/boarding-info")
async def read_boarding_info(request: Request, user: Customer, call_id: str):
    return ok(request, await riders.read_info(user, call_id), "동승 정보 조회를 완료했습니다.")


@router.post("/customer/calls/{call_id}/check-ins")
async def check_in(request: Request, user: Customer, call_id: str, body: CheckInIn):
    return ok(request, await riders.check_in(user, call_id, body), "승차장 도착 체크인을 완료했습니다.")


@router.get("/customer/calls/{call_id}/check-ins")
async def read_check_ins(request: Request, user: Customer, call_id: str):
    return ok(request, await riders.read_check_ins(user, call_id), "승차장 도착 현황 조회를 완료했습니다.")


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


@router.get("/driver/contact-requests")
async def read_all_questions(request: Request, user: Driver):
    return ok(request, await contacts.read_all_questions(user), "기다리는 승객 질문 조회를 완료했습니다.")


@router.get("/driver/contact-requests/{request_id}/speech")
async def read_speech(request: Request, user: Driver, request_id: str, voice: Literal["WOMAN", "MAN"] = "WOMAN"):
    return ok(request, await contacts.read_speech(user, request_id, voice), "AI 목소리 조회를 완료했습니다.")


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


async def _pieces(ws: WebSocket, limit: int) -> AsyncIterator[bytes]:
    size = 0
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1005))
        if message.get("text") is not None:
            with suppress(ValueError):
                if size and json.loads(message["text"]) == {"type": "end"}:
                    return
            raise invalid()
        piece = message["bytes"]
        size += len(piece)
        if not piece or len(piece) % 2 or size > limit:
            raise invalid()
        yield piece


@router.websocket("/driver/contact-requests/{request_id}/voice")
async def answer_live(ws: WebSocket, request_id: str):
    await ws.accept()
    try:
        async with asyncio.timeout(START_SECONDS):
            start = LiveIn.model_validate(await ws.receive_json()).data
        claims = read_token("driver", start.access_token)
        await check_session("driver", claims["sub"], claims["sid"])
    except WebSocketDisconnect:
        return
    except TimeoutError:
        return await ws.close(code=4408)
    except (ApiError, KeyError, ValueError):
        return await ws.close(code=4401)
    try:
        pieces = _pieces(ws, (AUDIO_SECONDS + CONFIRM_SECONDS + 2 if start.is_auto else AUDIO_SECONDS) * start.sample_rate * 2)

        async def confirm():
            await ws.send_json({"type": "heard"})
            async with asyncio.timeout(CONFIRM_SECONDS):
                async for _ in pieces:
                    pass
        reply = {"type": "answer", "data": await contacts.answer_live(
            claims["sub"], request_id, start.turn, pieces, start.sample_rate, confirm if start.is_auto else None)}
    except (WebSocketDisconnect, RuntimeError):
        return
    except ApiError as e:
        reply = {"type": "error", "data": {"code": e.error, "message": e.message}}
    with suppress(WebSocketDisconnect, RuntimeError):
        await ws.send_json(reply)
        await ws.close()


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
