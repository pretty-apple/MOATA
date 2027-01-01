"""승차 지점 계획 시험의 세계. J17 세계(지금은 13:04:02)에 지점 A·B를 더한다. 계획 구간은 13:15부터 5분씩 두 번이다."""
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import psycopg

from planning import cycle

KIT = Path(__file__).parent / "planning_kit"
SETTINGS = {"pool_success": .5, "walk_limit_s": 360, "bays": 2, "turn_sec": 60, "shared_limit": 15, "max_pool_seats": 4}
ORIGIN = "다사62254600"
SLOTS = "2026-12-24T13:15:00Z", "2026-12-24T13:20:00Z"
WINDOW = {"valid_from": "2026-12-24T00:00:00Z", "valid_to": None}


def kit(name):
    return json.loads((KIT / f"{name}.json").read_text())


def add_place(w, place_id, zone, **changed):
    place = {"place_id": place_id, "event_venue_id": "VENUE-1", "area_id": zone, "zone_id": zone, "approach_heading": 90, "side": "right", "lane": zone,
             "waiting_people": 300, "permission": "APPROVED", "policy_revision": 1, **WINDOW, **changed}
    w.sql("insert into planning_lanes values (%s, %s, 15) on conflict do nothing", place["event_venue_id"], place["lane"])
    w.add("planning_places", **place)


def add_sites(w, zones="AB", **changed):
    for zone in zones:
        add_place(w, zone, zone, **{"kind": "SITE", "walk_point": "SRID=4326;POINT(127.0731 37.5154)", **changed})


def add_curb(w, **changed):
    """길이 약 354m의 동쪽 방향 도로. 구역 R의 정차 칸 두 개가 구간 안에서 자리를 옮긴다."""
    w.zone("R", "POINT-R", "R-1")
    w.add("bays", bay_id="R-2", zone_id="R", bay_no="2", status="OPEN")
    add_place(w, "road", "R", kind="CURB")
    w.add("planning_curbs", **{
        "place_id": "road", "curb_line": "SRID=4326;LINESTRING(127.071 37.511, 127.075 37.511)",
        "sidewalk_line": "SRID=4326;LINESTRING(127.071 37.51103, 127.075 37.51103)", "bays": 2, "bay_meters": 8, "margin_meters": 6, "min_teams": 1, **changed})


def control(w, zone, starts="13:00:00", ends=None, status="ACTIVE"):
    w.sql("set session_replication_role = replica")
    w.sql("insert into zone_controls (zone_id, operator_id, starts_at, ends_at, reason, status) values (%s, 'op', %s, %s, '행사', %s)",
          zone, w.at(starts), ends and w.at(ends), status)
    w.sql("set session_replication_role = origin")


def forecast(teams=(2, 0), size=1, before=None, **changed):
    """구간마다 teams팀을 예측하는 가짜 예측. before는 스냅샷을 읽은 뒤 저장하기 전에 일어난 일이다."""
    async def read(conn, venue_id, now):
        if before:
            await before()
        start = cycle.window_start(now)
        rows = [{"start_at": start + slot * timedelta(minutes=5), "origin": ORIGIN, "status": "OK", "exits": 0,
                 "parties": [{"id": f"est-{slot}-{n}", "size": size, "pool": False} for n in range(count)]} for slot, count in enumerate((*teams, 0))]
        return {"forecast_id": "f", "model_version": "test", "as_of": now, "valid_until": now + cycle.LIFETIME, "rows": rows, **changed}
    return read


def add_forecast_tables(w):
    """예측 담당과 맞춘 표. 그 마이그레이션이 dev에 들어오면 이 함수를 지운다. 시험 사이에 비우는 public에 둔다."""
    w.sql("""create table if not exists public.demand_forecasts (
               forecast_id text primary key, event_venue_id text not null references event_venues, model_version text not null, as_of timestamptz not null,
               issued_at timestamptz not null, valid_until timestamptz not null, status text not null, reason text)""")
    w.sql("""create table if not exists public.demand_forecast_rows (
               forecast_id text not null references public.demand_forecasts on delete cascade, start_at timestamptz not null, origin text not null, status text not null,
               reason text, exits int, taxi_people int, parties jsonb, primary key (forecast_id, start_at, origin))""")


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
    return w.sql(f"select {columns} from zone_recommendations order by created_at, closed_at nulls last, driver_id")
