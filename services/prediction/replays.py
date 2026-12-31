from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from psycopg import AsyncConnection
from pydantic import AwareDatetime, BaseModel, Field

from backoffice.schemas import PathId
from core.audit import audit
from core.db import db
from core.http import ApiError, ok, text, utc_z
from core.permissions import allowed
from dispatch import repository as repo
from prediction.egress import Session, forecast_egress
from prediction.scenarios import SCENARIOS, Scenario, shift_scenario

router = APIRouter(prefix="/api/v1/admin")
Writer = Annotated[str, Depends(allowed("EVENT_WRITE"))]
DAY = timedelta(days=1)
REPLAY = "replay_id, scenario_id, event_venue_id, story_started_at, started_at, extra_taxi_count, ended_at"


class ReplayIn(BaseModel):
    scenario_id: text(50)
    event_venue_id: text(50)
    started_at: AwareDatetime
    extra_taxi_count: Annotated[int, Field(ge=0, le=100)] = 0


class ClockIn(BaseModel):
    story_at: AwareDatetime


class VenueQuery(BaseModel):
    event_venue_id: text(50)


@router.post("/event-sessions/replays", status_code=201)
async def start_replay(request: Request, user: Writer, body: ReplayIn):
    async with db.connection() as conn:
        return ok(request, await _start(conn, user, body), "지난 행사 재생을 시작했습니다.")


@router.put("/event-sessions/replays/{replay_id}/clock")
async def move_clock(request: Request, user: Writer, replay_id: PathId, body: ClockIn):
    async with db.connection() as conn:
        return ok(request, await _move_clock(conn, user, replay_id, body.story_at), "재생 시각을 옮겼습니다.")


@router.post("/event-sessions/replays/{replay_id}/end")
async def end_replay(request: Request, user: Writer, replay_id: PathId):
    async with db.connection() as conn:
        return ok(request, await _end(conn, user, replay_id), "지난 행사 재생을 끝냈습니다.")


@router.get("/egress-forecasts", dependencies=[Depends(allowed("TRIP_READ"))])
async def read_egress_forecast(request: Request, query: Annotated[VenueQuery, Query()]):
    async with db.connection() as conn:
        return ok(request, await load_egress_forecast(conn, query.event_venue_id), "나올 사람 예측 조회를 완료했습니다.")


async def load_egress_forecast(conn: AsyncConnection, event_venue_id: str) -> dict:
    await conn.execute("select 1 from event_venues where event_venue_id = %s for share", (event_venue_id,))
    replay = await repo.row(
        conn, f"select {REPLAY} from event_replays where event_venue_id = %s and ended_at is null for share", event_venue_id)
    now = await repo.clock(conn)
    if not replay:
        return {"computed_at": utc_z(now), "is_replay": False, "sessions": [], "zones": []}
    scenario = SCENARIOS[replay["scenario_id"]]
    shares = await _load_shares(conn, event_venue_id, scenario)
    rows = await _load_sessions(conn, replay["replay_id"])
    sessions = [Session(r["event_session_id"], r["name"], r["kind"], r["attendance"], r["expected_end_at"], r["score_gap"], r["inning"])
                for r in rows]
    hours = shift_scenario(scenario, replay["story_started_at"], replay["started_at"]).hours
    return forecast_egress(sessions, list(hours), {s.event_session_id: shares[s.name] for s in sessions}, now, True)


async def _start(conn: AsyncConnection, operator: str, body: ReplayIn) -> dict:
    scenario = SCENARIOS.get(body.scenario_id)
    if not scenario:
        raise ApiError(404, "SCENARIO_NOT_FOUND", "지난 행사를 찾을 수 없습니다.")
    if not await repo.row(conn, "select 1 from event_venues where event_venue_id = %s for no key update", body.event_venue_id):
        raise ApiError(404, "EVENT_VENUE_NOT_FOUND", "행사장을 찾을 수 없습니다.")
    now = await repo.clock(conn)
    _check_day(body.started_at, now)
    await _load_shares(conn, body.event_venue_id, scenario)
    await conn.execute("update event_replays set ended_at = %s where event_venue_id = %s and ended_at is null", (now, body.event_venue_id))
    replay = await repo.row(
        conn, "insert into event_replays (scenario_id, event_venue_id, story_started_at, started_at, extra_taxi_count, created_at)"
        f" values (%s, %s, %s, %s, %s, %s) returning {REPLAY}",
        scenario.scenario_id, body.event_venue_id, scenario.story_started_at, body.started_at, body.extra_taxi_count, now)
    gap = body.started_at - scenario.story_started_at
    for s in scenario.sessions:
        await conn.execute(
            "insert into event_sessions (event_venue_id, replay_id, name, kind, starts_at, expected_end_at, attendance, inning, score_gap)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (body.event_venue_id, replay["replay_id"], s.name, s.kind, scenario.sessions_started_at + gap, s.expected_end_at + gap,
             s.attendance, s.inning, s.score_gap))
    await audit(conn, operator, "REPLAY_START", "CHANGE", "EVENT_REPLAY", replay["replay_id"], after=body.model_dump(mode="json"))
    return await _view(conn, replay)


async def _move_clock(conn: AsyncConnection, operator: str, replay_id: str, story_at: datetime) -> dict:
    replay = await _lock(conn, replay_id)
    if replay["ended_at"]:
        raise ApiError(409, "REPLAY_ENDED", "이미 끝난 재생입니다.")
    _check_day(story_at, replay["story_started_at"])
    started_at = await repo.clock(conn) - (story_at - replay["story_started_at"])
    shift = started_at - replay["started_at"]
    await conn.execute("update event_replays set started_at = %s where replay_id = %s", (started_at, replay_id))
    await conn.execute(
        "update event_sessions set starts_at = starts_at + %s, expected_end_at = expected_end_at + %s where replay_id = %s",
        (shift, shift, replay_id))
    await audit(conn, operator, "REPLAY_CLOCK", "CHANGE", "EVENT_REPLAY", replay_id,
                before={"started_at": utc_z(replay["started_at"])}, after={"started_at": utc_z(started_at)})
    return await _view(conn, {**replay, "started_at": started_at})


async def _end(conn: AsyncConnection, operator: str, replay_id: str) -> dict:
    replay = await _lock(conn, replay_id)
    if not replay["ended_at"]:
        replay = await repo.row(
            conn, f"update event_replays set ended_at = clock_timestamp() where replay_id = %s returning {REPLAY}", replay_id)
        await audit(conn, operator, "REPLAY_END", "CHANGE", "EVENT_REPLAY", replay_id)
    return await _view(conn, replay)


async def _lock(conn: AsyncConnection, replay_id: str) -> dict:
    replay = await repo.row(conn, f"select {REPLAY} from event_replays where replay_id = %s for update", replay_id)
    if not replay:
        raise ApiError(404, "REPLAY_NOT_FOUND", "재생을 찾을 수 없습니다.")
    return replay


def _check_day(at: datetime, base: datetime) -> None:
    if abs(at - base) > DAY:
        raise ApiError(400, "INVALID_REQUEST", "유효하지 않은 요청입니다.")


async def _load_shares(conn: AsyncConnection, event_venue_id: str, scenario: Scenario) -> dict[str, dict[str, float]]:
    zones = {r["zone_id"] for r in await repo.rows(conn, "select zone_id from zones where event_venue_id = %s", event_venue_id)}
    shares = {s.name: {zone: share for zone, share in scenario.zone_shares[s.event_session_id].items() if zone in zones}
              for s in scenario.sessions}
    if not all(sum(found.values()) for found in shares.values()):
        raise ApiError(409, "PICKUP_ZONES_NOT_READY", "예측에 쓸 승차장이 등록되지 않았습니다.")
    return shares


async def _load_sessions(conn: AsyncConnection, replay_id: str) -> list[dict]:
    return await repo.rows(
        conn, "select event_session_id, name, kind, attendance, starts_at, expected_end_at, inning, score_gap from event_sessions"
        " where replay_id = %s order by expected_end_at, event_session_id", replay_id)


async def _view(conn: AsyncConnection, replay: dict) -> dict:
    sessions = await _load_sessions(conn, replay["replay_id"])
    return {"replay_id": replay["replay_id"], "scenario_id": replay["scenario_id"], "event_venue_id": replay["event_venue_id"],
            "status": "ENDED" if replay["ended_at"] else "RUNNING", "story_started_at": utc_z(replay["story_started_at"]),
            "started_at": utc_z(replay["started_at"]), "extra_taxi_count": replay["extra_taxi_count"],
            "sessions": [{**s, "starts_at": utc_z(s["starts_at"]), "expected_end_at": utc_z(s["expected_end_at"])} for s in sessions]}
