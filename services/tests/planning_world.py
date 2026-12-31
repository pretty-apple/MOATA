"""승차 지점 계획 시험의 세계. J17 세계(지금은 13:04:02)에 지점 A·B와 재생을 더한다. 계획 구간은 13:15부터 5분씩 두 번이다."""
import json
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg

from core.http import utc_z
from planning import cycle
from planning.contract import parse, slot_starts

KIT = Path(__file__).parent / "planning_kit"
SETTINGS = {"pool_success": .5, "walk_limit_s": 360, "bays": 2, "turn_sec": 60, "shared_limit": 15, "max_pool_seats": 4}
ORIGIN = "다사62254600"
SLOTS = "2026-12-24T13:15:00Z", "2026-12-24T13:20:00Z"
WINDOW = {"valid_from": "2026-12-24T00:00:00Z", "valid_to": None}


def kit(name):
    return json.loads((KIT / f"{name}.json").read_text())


def add_sites(w, zones="AB", **changed):
    for zone in zones:
        w.add("planning_sites", **{
            "candidate_id": zone, "event_venue_id": "VENUE-1", "area_id": zone, "zone_id": zone, "walk_point": "SRID=4326;POINT(127.0731 37.5154)",
            "approach_heading": 90, "side": "right", "lane": zone, "waiting_people": 300, "permission": "APPROVED", "policy_revision": 1, **WINDOW, **changed})


def add_curb(w, **changed):
    """길이 약 354m의 동쪽 방향 도로. 구역 R의 정차 칸 두 개가 구간 안에서 자리를 옮긴다."""
    w.zone("R", "POINT-R", "R-1")
    w.add("bays", bay_id="R-2", zone_id="R", bay_no="2", status="OPEN")
    w.add("planning_curbs", **{
        "curb_id": "road", "event_venue_id": "VENUE-1", "area_id": "R", "zone_id": "R", "curb_line": "SRID=4326;LINESTRING(127.071 37.511, 127.075 37.511)",
        "sidewalk_line": "SRID=4326;LINESTRING(127.071 37.51103, 127.075 37.51103)", "approach_heading": 90, "side": "right", "lane": "R", "bays": 2,
        "bay_meters": 8, "margin_meters": 6, "min_teams": 1, "waiting_people": 300, "permission": "APPROVED", "policy_revision": 1, **WINDOW, **changed})


def replay(w):
    return w.add("event_replays", scenario_id="demo", event_venue_id="VENUE-1", story_started_at=w.at("12:00:00"), started_at=w.at("13:00:00"),
                 created_at=w.at("13:00:00"))


def control(w, zone, starts="13:00:00", ends=None, status="ACTIVE"):
    w.sql("set session_replication_role = replica")
    w.sql("insert into zone_controls (zone_id, operator_id, starts_at, ends_at, reason, status) values (%s, 'op', %s, %s, '행사', %s)",
          zone, w.at(starts), ends and w.at(ends), status)
    w.sql("set session_replication_role = origin")


def forecast(teams=(2, 0), size=1, before=None, **changed):
    """구간마다 teams팀을 예측하는 가짜 예측. 넘겨받은 실제 호출은 그대로 싣는다."""
    async def ask(request):
        if before:
            await before()
        context = {**request["context"], "version": "moata.v4.1", "dispatch_enabled": False, "model_version": "test", "plan_id": "f", "forecast_id": "f",
                   "valid_until": utc_z(parse(request["context"]["issued_at"]) + cycle.LIFETIME), **changed}
        rows = []
        for slot, start in enumerate(slot_starts(context)):
            for number, origin in enumerate(context["origins"]):
                parties = [{"id": f"est-{slot}-{n}", "size": size, "pool": False, "hold": None, "source": "ESTIMATE"} for n in range(teams[slot])] if not number else []
                parties += [{"id": c["call"], "size": c["size"], "source": c["status"], **{k: c[k] for k in (
                    "hold", "hold_state", "pool", "version", "pool_id", "pool_version", "consent", "route_ok", "zone", "slot")}}
                    for c in request["ledger"] if (c["slot"], c["origin"]) == (slot, number) and c["status"] != "ASSIGNED" and c["hold_state"] == "HELD"]
                rows.append({"slot": slot, "start": start, "origin": origin, "exits": 0, "parties": parties})
        return {"context": context, "stage": "forecast", "rows": rows}
    return ask


def estimate(seconds=300, status="OK", asked=None):
    async def ask(pickup, cars, depart_at, *, deadline=None):
        if asked is not None:
            asked.append(pickup)
        return [{"driver_id": c["driver_id"], "vehicle_id": c["vehicle_id"], "status": status, "duration_seconds": seconds, "distance_meters": 1000} for c in cars]
    return ask


async def walk(here, pickup):
    return {"status": "OK", "walk_seconds": 60}


def connect_to(w):
    @asynccontextmanager
    async def connect():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    return connect


def offers(w, columns="driver_id, candidate_id, status, close_reason"):
    return w.sql(f"select {columns} from zone_recommendations order by created_at, driver_id")
