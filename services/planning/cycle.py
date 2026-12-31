"""한 장소의 계획을 한 번 계산한다: 한 시점의 스냅샷 → 예측 → 승차 지점과 목표 → 도착 시간 → 추천.

DB 연결은 읽을 때와 저장할 때만 쥔다. 예측·보행·길찾기는 연결 없이 돌고, 저장하기 직전에 통제·세대·기사 자격을 다시 본다.
실제 호출의 배차는 dispatch가 한다. 여기서는 운행을 만들지 않는다.
"""
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta

from core.http import utc_z
from dispatch import repository as repo
from dispatch import rules
from planning.contract import SLOT_SECONDS, PlanningError, check_document
from planning.spatial import site_map
from planning.spatial.curb import split_candidate_id
from planning.spatial.zones import build_zones
from planning.supply import calls, fleet, ledger

log = logging.getLogger("uvicorn.error")
LIFETIME = timedelta(minutes=2)  # 예측이 계획의 유효 기간으로 적을 시간
LEAD = timedelta(minutes=10)  # 추천받은 차가 올 시간. 이보다 가까운 구간은 이미 앞에서 계산했다

Forecast = Callable[[dict], Awaitable[dict]]

# 현장에서 재기 전의 가정값이다. 도보·회전·동승 성사율은 측정한 뒤 바꾼다
DEFAULTS = {"pool_success": 0.0, "walk_limit_s": 360, "bays": 2, "turn_sec": 60, "shared_limit": 15,
            "max_pool_seats": rules.MAX_POOL_SEATS, "is_walk_aligned": True}


def window_start(now: datetime) -> datetime:
    """now에서 LEAD가 지난 뒤 처음 오는 5분 경계."""
    at = now + LEAD
    over = (at.minute * 60 + at.second) % SLOT_SECONDS + at.microsecond / 1_000_000
    return at if not over else at + timedelta(seconds=SLOT_SECONDS - over)


async def _snapshot(conn, venue_id: str, origins: list[str]) -> dict:
    """회차·통제·호출·공급을 같은 시점에서 읽는다. 격리 수준을 여기서 정하므로 트랜잭션 밖에서 부른다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)
        saved = await repo.row(conn, "select control_version, blocks from planning_controls where event_venue_id = %s", venue_id)
        if not saved:
            raise PlanningError("CONTROL_UNKNOWN")  # 통제를 한 번도 읽지 못했으면 열려 있다고 보지 않는다
        replay = await repo.row(conn, "select replay_id from event_replays where event_venue_id = %s and ended_at is null", venue_id)
        scope = "REPLAY" if replay else "SHADOW", replay and replay["replay_id"]
        last = await repo.row(conn, "select plan_id, generation from planning_runs where event_venue_id = %s and mode = %s"
                                    " and replay_id is not distinct from %s order by generation desc limit 1", venue_id, *scope)
        points = await repo.rows(conn, "select distinct candidate_id from planning_targets where plan_id = %s", last["plan_id"]) if last else []
        start, centers = window_start(now), await site_map.read_centers(conn, origins)
        return {"now": now, "start": start, "mode": scope[0], "replay_id": scope[1], "control_version": saved["control_version"],
                "generation": last["generation"] + 1 if last else 1, "centers": centers,
                "previous": dict(filter(None, (split_candidate_id(p["candidate_id"]) for p in points))),
                "map": await site_map.read(conn, venue_id, start, saved["blocks"]), "fleet": await fleet.read(conn, now),
                "ledger": await calls.read_ledger(conn, venue_id, start, centers), "assigned": await calls.read_assigned(conn)}


def _request(venue_id: str, s: Mapping) -> dict:
    """예측에 넘기는 값. 답의 context가 이 값과 같아야 받는다."""
    return {"venue_id": venue_id, "mode": s["mode"], "replay_id": s["replay_id"], "generation": s["generation"], "control_version": s["control_version"],
            "map_version": s["map"]["map_version"], "fleet_id": s["fleet"]["snapshot_id"], "issued_at": utc_z(s["now"]), "bucket_at": utc_z(s["start"]),
            "origins": list(s["centers"])}


async def run(connect, venue_id: str, origins: list[str], forecast: Forecast, estimate, *, walk=None, settings: Mapping | None = None):
    """(zones 문서, Decision). 저장하지 못할 이유가 있으면 PlanningError이고 아무것도 저장하지 않는다.

    forecast에는 {context, ledger, assigned}를 넘기고 forecast 문서를 받는다. estimate는 dispatch.eta의 것이다.
    """
    if walk is None:
        from navigation.walking import find_walk_route as walk
    async with connect() as conn:
        s = await _snapshot(conn, venue_id, origins)
    asked = _request(venue_id, s)
    doc = await forecast({"context": asked, "ledger": s["ledger"], "assigned": s["assigned"]})
    context = check_document(doc, "forecast")
    if any(context.get(k) != v for k, v in asked.items()):
        raise PlanningError("FORECAST_MISMATCH")
    geo = await site_map.build(s["map"], s["centers"], walk)
    zones = build_zones(doc, {**DEFAULTS, **(settings or {})}, geo, previous=s["previous"])
    supply = await fleet.locate(s["fleet"], zones, estimate, s["now"])
    async with connect() as conn:
        made = await ledger.publish(conn, zones, supply)
        if context["mode"] == "REPLAY":  # 비교 모드는 승객의 약속을 바꾸지 않는다
            await calls.save_review(conn, zones)
    log.info("승차 지점 계획: %s 세대 %d, 목표 %d대, 확보 %d대, 새 추천 %d건, 후보 부족 %d대", venue_id, context["generation"],
             *(sum(r[k] for r in made.rows) for k in ("target", "secured")), len(made.offers), sum(r["no_candidate"] for r in made.rows))
    return zones, made
