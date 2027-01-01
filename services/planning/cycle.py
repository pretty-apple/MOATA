"""한 장소의 계획을 한 번 계산한다: 한 시점의 스냅샷 → 예측 → 승차 지점과 목표 → 도착 시간 → 추천.

DB 연결은 읽을 때와 저장할 때만 쥔다. 예측·보행·길찾기는 연결 없이 돌고, 저장하기 직전에 통제·지도·세대·기사 자격을 다시 본다.
실제 호출의 배차는 dispatch가 한다. 여기서는 운행을 만들지 않는다.
"""
import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import DEFAULTS, LIFETIME_SECONDS, SLOT_SECONDS, PlanningError, check_document
from planning.spatial import site_map
from planning.spatial.curb import generate, split_candidate_id
from planning.spatial.zones import build_zones
from planning.supply import calls, fleet, ledger

log = logging.getLogger("uvicorn.error")
LIFETIME = timedelta(seconds=LIFETIME_SECONDS)  # 예측이 계획의 유효 기간으로 적을 수 있는 가장 긴 시간
LEAD = timedelta(minutes=10)  # 추천받은 차가 올 시간. 이보다 가까운 구간은 이미 앞에서 계산했다

Forecast = Callable[[dict], Awaitable[dict]]


def window_start(now: datetime) -> datetime:
    """now에서 LEAD가 지난 뒤 처음 오는 5분 경계."""
    at = now + LEAD
    over = (at.minute * 60 + at.second) % SLOT_SECONDS + at.microsecond / 1_000_000
    return at if not over else at + timedelta(seconds=SLOT_SECONDS - over)


async def _snapshot(conn, venue_id: str, origins: list[str]) -> dict:
    """통제·호출·공급·지도를 같은 시점에서 읽는다. 격리 수준을 여기서 정하므로 트랜잭션 밖에서 부른다."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read read only")
        now = await repo.clock(conn)
        saved = await repo.row(conn, "select control_version, blocks from planning_controls where event_venue_id = %s", venue_id)
        if not saved:
            raise PlanningError("CONTROL_UNKNOWN")  # 통제를 한 번도 읽지 못했으면 열려 있다고 보지 않는다
        last = await repo.row(conn, "select plan_id, generation from planning_runs where event_venue_id = %s order by generation desc limit 1", venue_id)
        points = await repo.rows(conn, "select distinct candidate_id from planning_targets where plan_id = %s", last["plan_id"]) if last else []
        start, centers = window_start(now), await site_map.read_centers(conn, origins)
        found = await calls.read_ledger(conn, venue_id, start, centers)
        own = await calls.read_proposals(conn, [c["call"] for c in found])
        return {"now": now, "start": start, "control_version": saved["control_version"], "generation": last["generation"] + 1 if last else 1,
                "centers": centers, "previous": dict(filter(None, (split_candidate_id(p["candidate_id"]) for p in points))),
                "map": await site_map.read(conn, venue_id, start, saved["blocks"], own), "fleet": await fleet.read(conn, now),
                "ledger": found, "assigned": await calls.read_assigned(conn, venue_id), "asked": await calls.read_asked(conn, venue_id)}


def _request(venue_id: str, s: Mapping) -> dict:
    """예측에 넘기는 값. 답의 context가 이 값과 같아야 받는다."""
    return {"venue_id": venue_id, "generation": s["generation"], "control_version": s["control_version"], "map_version": s["map"]["map_version"],
            "fleet_id": s["fleet"]["snapshot_id"], "issued_at": utc_z(s["now"]), "bucket_at": utc_z(s["start"]), "origins": list(s["centers"])}


async def run(connect, venue_id: str, origins: list[str], forecast: Forecast, estimate, *, walk=None, settings: Mapping | None = None):
    """(zones 문서, Decision). 저장하지 못할 이유가 있으면 PlanningError이고 아무것도 저장하지 않는다.

    forecast에는 {context, ledger, assigned}를 넘기고 forecast 문서를 받는다. estimate는 dispatch.eta의 것이다.
    settings는 DEFAULTS의 값만 바꿀 수 있다. 세대나 통제 버전을 바꾸면 옛 스냅샷이 새 계획으로 저장된다.
    """
    if unknown := set(settings or {}) - set(DEFAULTS):
        raise ValueError(f"모르는 설정: {sorted(unknown)}")
    if walk is None:
        from navigation.walking import find_walk_route as walk
    async with connect() as conn:
        s = await _snapshot(conn, venue_id, origins)
    asked = _request(venue_id, s)
    # 받은 쪽이 고쳐도 비교할 원본이 바뀌지 않게 사본을 넘긴다
    doc = copy.deepcopy(await forecast(copy.deepcopy({"context": asked, "ledger": s["ledger"], "assigned": s["assigned"]})))
    context = check_document(doc, "forecast")
    if any(context.get(k) != v for k, v in asked.items()):
        raise PlanningError("FORECAST_MISMATCH")
    geo = await site_map.build(s["map"], s["centers"], walk)
    spots = generate(doc, geo, s["previous"])
    await site_map.measure(spots, s["centers"], walk)
    # 팀이 많으면 몇 초가 걸린다. 그동안 통제 반영이 멈추지 않게 다른 스레드에서 돌린다
    zones = await asyncio.to_thread(build_zones, doc, {**DEFAULTS, **(settings or {})}, geo, generated=spots, asked=s["asked"])
    supply = await fleet.locate(s["fleet"], zones, estimate, s["now"])
    async with connect() as conn:
        zones, made = await ledger.publish(conn, zones, supply)
    log.info("승차 지점 계획: %s 세대 %d, 목표 %d대, 확보 %d대, 새 추천 %d건, 후보 부족 %d대", venue_id, context["generation"],
             *(sum(r[k] for r in made.rows) for k in ("target", "secured")), len(made.offers), sum(r["no_candidate"] for r in made.rows))
    return zones, made
