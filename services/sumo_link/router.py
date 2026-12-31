"""기존 API의 로컬 연동 라우터. 일반 빌드에서는 등록하지 않는다."""
import time
from pydantic import BaseModel, Field
from boarding import contacts, passengers
from boarding.schemas import BoardingIn
from fastapi import APIRouter, Request

from core.auth import Customer, Driver
from core.db import db
from core.http import ApiError, ok
from dispatch import presence, repository as repo
from sumo_link import live
from sumo_link.seed import DRIVER, SOLO, TEAM, FRIEND, ORIGINS, GOALS, EAST, ident

router = APIRouter(prefix="/api/v1", include_in_schema=False)


def link(user, request):
    if user not in (DRIVER, SOLO, TEAM) or not live.room:
        raise ApiError(403, "SUMO_FORBIDDEN", "지정한 잠실 연습 계정만 연결할 수 있어요.")
    room = live.room
    room.seen[user] = time.monotonic()
    if user == DRIVER:
        room.session = request.state.session_id
    return room


@router.get("/driver/sumo")
async def driver(request: Request, user: Driver):
    return ok(request, link(user, request).driver(), "현재 차량 위치")


@router.get("/driver/sumo/route")
async def approach(request: Request, user: Driver):
    return ok(request, link(user, request).world.approach(), "석촌호수에서 동문까지")


@router.post("/driver/sumo/guide")
async def guide(request: Request, user: Driver):
    room = link(user, request)
    async with db.connection() as conn:
        if not await presence.open_shift_id(conn, user):
            raise ApiError(409, "SHIFT_REQUIRED", "배차 대기를 시작해 주세요.")
    room.guide()
    return ok(request, room.driver(), "동문으로 이동합니다.")


@router.get("/customer/sumo")
async def passenger(request: Request, user: Customer):
    room = link(user, request)
    size = room.size if user == TEAM else 1
    call = dict(origin=ORIGINS[user], destination=GOALS[user], taxi_type="MEDIUM", headcount=size,
                mode="EXTERNAL_POOL", wait_limit_minutes=15, walk_limit_minutes=8, detour_limit_minutes=10, max_size=3,
                preferred_zone_id=EAST, payment_type="CARD", method_id=ident(user), gender_rule="SAME_GENDER")
    async with db.connection() as conn:
        group = await repo.row(conn, """
            select p.party_id as group_id, a.route_plan_id from parties p join party_members m using (party_id)
            join route_plans a using (party_id) where m.member_id=%s and p.party_status='ACTIVE'
            and a.status='CONFIRMED' order by p.created_at desc limit 1""", user)
    if group:
        call.update(group)
    # 두 연습 계정의 사전 지정된 역 이름만 쓴다. 일반 매칭 API의 목적지 비공개 정책은 유지한다.
    stations = {"mine": GOALS[user]["name"], "other": GOALS[TEAM if user == SOLO else SOLO]["name"]}
    return ok(request, {"call": call, "stations": stations, "ready": room.near() and not room.trip and room.online(DRIVER),
                        "walker": room.walker(user), "car": {k: room.payload[k] for k in ("lat","lng")} if room.trip else None,
                        "meters": room.payload["meters"], "guided": room.world.leg >= 0},
              "잠실 최근 목적지")


@router.post("/driver/sumo/calls/{call_id}/boarding")
async def board(request: Request, user: Driver, call_id: str, body: BoardingIn):
    room = link(user, request)
    async with db.connection() as conn, conn.transaction():
        trip = await passengers._locked_trip(conn, user, call_id, body.trip_id)
        if not (room.trip and room.trip["trip_id"] == body.trip_id and trip.shift_id == room.shift
                and trip.is_arrived and room.world.stopped and room.world.leg == 0 and room.arrived):
            raise ApiError(409, "NOT_PARKED", "동문 2번 칸 도착을 먼저 확인해 주세요.")
        roster = await repo.rows(conn, """
            select m.member_id, m.participant_id from calls c join party_members m using (party_id)
            where c.call_id=%s and m.invite_status='ACCEPTED' order by m.invite_seq""", call_id)
        ids = set(body.participant_ids)
        actual = [p["member_id"] for p in roster]
        if (actual not in ([SOLO], [TEAM, FRIEND][:room.size]) or ids != {p["participant_id"] for p in roster}
                or len(ids) != len(body.participant_ids)):
            raise ApiError(409, "PARTY_MISMATCH", "배정된 일행 전원을 확인해 주세요.")
        if not room.online(actual[0]) or not room.nearby(actual[0]):
            raise ApiError(409, "TOO_FAR", "승객 앱이 열려 있고 일행이 동문에 도착했는지 확인해 주세요.")
        await passengers._check_waiting(conn, trip, ids)
        result = await passengers.board_passengers(conn, trip, call_id, ids, "DRIVER")
    return ok(request, result, "일행의 탑승을 확인했습니다.")


class Speech(BaseModel):
    turn: int = Field(ge=1, le=2)
    heard: str = Field(min_length=1, max_length=200)


@router.post("/driver/sumo/contact-requests/{request_id}/answers")
async def answer(request: Request, user: Driver, request_id: str, body: Speech):
    link(user, request)
    async with db.connection() as conn:
        question = await contacts._question(conn, user, request_id, body.turn)
        if question.is_late or question.purpose != "FIND_VEHICLE":
            raise ApiError(409, "CONTACT_ALREADY_ENDED", "차량 찾기 질문을 다시 확인해 주세요.")
    data = await contacts.answer(user, request_id, body.turn, heard=body.heard.strip())
    return ok(request, data, "기사님의 답변을 전달했습니다.")
