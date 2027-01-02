"""합의한 모양의 가짜 예측을 1분마다 로컬 DB에 넣어, 예측 워커 없이 승차 지점 계획을 움직여 본다.

    python tools/fake_forecast.py <행사장 ID> <국가지점번호 격자>...   계속 넣는다 (Ctrl+C로 멈춤)

격자는 worker_plan의 PLANNING_ORIGINS와 같아야 한다. model_version이 FAKE면 이 도구가 넣은 예측이다. 숫자는 지어낸 것이라 성능 근거로 쓰지 않는다.
예측 워커의 마이그레이션을 적용하기 전에는 이 도구를 멈추고 두 표를 지운다: drop table demand_forecast_rows, demand_forecasts
"""
import random
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402
from planning.contract import LIFETIME_SECONDS  # noqa: E402
from planning.cycle import window_start  # noqa: E402
from planning.demand import SAVED_SLOTS, SLOT  # noqa: E402
from prediction.store import is_local  # noqa: E402

# 예측 담당과 맞춘 표. 팀 마이그레이션에는 넣지 않는다
TABLES = """create table if not exists public.demand_forecasts (
               forecast_id text primary key, event_venue_id text not null references event_venues, model_version text not null, as_of timestamptz not null,
               issued_at timestamptz not null, valid_until timestamptz not null, status text not null, reason text)""", """
            create table if not exists public.demand_forecast_rows (
               forecast_id text not null references public.demand_forecasts on delete cascade, start_at timestamptz not null, origin text not null, status text not null,
               reason text, exits int, taxi_people int, parties jsonb, primary key (forecast_id, start_at, origin))"""


def save(conn: psycopg.Connection, venue_id: str, origins: list[str], now: datetime) -> int:
    """예측 하나를 넣고 일행 수를 돌려준다."""
    name, count = f"fake-{uuid.uuid4().hex}", 0
    with conn.transaction():
        conn.execute("insert into demand_forecasts (forecast_id, event_venue_id, model_version, as_of, issued_at, valid_until, status) values (%s, %s, 'FAKE', %s, %s, %s, 'OK')",
                     (name, venue_id, now, now, now + timedelta(seconds=LIFETIME_SECONDS)))
        for slot in range(SAVED_SLOTS):
            for origin in origins:
                parties = [{"id": f"{name}-{slot}-{origin}-{n}", "size": random.randint(1, 4), "pool": random.random() < .5} for n in range(random.randint(0, 3))]
                people, count = sum(p["size"] for p in parties), count + len(parties)
                conn.execute("insert into demand_forecast_rows (forecast_id, start_at, origin, status, exits, taxi_people, parties) values (%s, %s, %s, 'OK', %s, %s, %s)",
                             (name, window_start(now) + SLOT * slot, origin, people, people, Jsonb(parties)))
    return count


def main():
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    if not is_local(database_url()):
        raise SystemExit("가짜 예측은 로컬 DB에만 넣을 수 있습니다")
    with psycopg.connect(database_url(), autocommit=True) as conn:
        for table in TABLES:
            conn.execute(table)
        while True:
            now = conn.execute("select clock_timestamp()").fetchone()[0]
            print(f"{now:%H:%M:%S} 예상 일행 {save(conn, sys.argv[1], sys.argv[2:], now)}팀", flush=True)
            time.sleep(60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
