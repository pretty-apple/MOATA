"""가짜 호출을 DB에 넣어 예측 워커를 움직여 본다.

공연이 끝난 직후처럼 신청이 몰렸다가 줄어든다.

    docker compose exec api python tools/fake_calls.py 계속 넣는다 (Ctrl+C로 멈춤)
    docker compose exec api python tools/fake_calls.py --minutes 3  3분만 넣는다

시작할 때 지난 15분을 먼저 채워서 바로 예측이 나온다. 숫자는 지어낸 것이라 성능 근거로
쓰지 않는다.
"""

import argparse
import math
import os
import random
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402
from prediction.store import is_local  # noqa: E402

VENUE = "가짜 공연장 (예측 시연)"
POINT = "SRID=4326;POINT(127.0731 37.5154)"
STEP = timedelta(seconds=10)
PAST = timedelta(minutes=15)
# 구역: 이름, 정차 칸, 1분에 들어오는 호출, 1분에 태우는 호출 (가장 붐빌 때)
PLACES = [("A 승차장", 6, 6, 3), ("B 승차장", 4, 4, 2), ("C 승차장", 4, 4, 2)]
WAVE = 30 * 60  # 초. 이 간격으로 몰렸다가 줄어든다
GIVE_UP = (
    0.03  # 배정을 기다리는 호출이 1분에 취소하는 비율. 줄이 끝없이 길어지지 않는다
)


def prepare(conn):
    """시연용 행사장이 있으면 다시 쓴다. (요금 정책, {구역: 설정})"""
    found = conn.execute(
        "select event_venue_id from event_venues where name = %s", (VENUE,)
    ).fetchone()
    if not found:
        with conn.transaction():
            found = conn.execute(
                "insert into event_venues (name) values (%s) returning event_venue_id",
                (VENUE,),
            ).fetchone()
            for name, bays, *_ in PLACES:
                zone = conn.execute(
                    "insert into zones (event_venue_id, name, location, status) values"
                    " (%s, %s, %s, 'OPEN') returning zone_id",
                    (found[0], name, POINT),
                ).fetchone()[0]
                conn.execute(
                    "insert into bays (zone_id, bay_no, status) select %s, n::text,"
                    " 'OPEN' from generate_series(1, %s) n",
                    (zone, bays),
                )
            conn.execute(
                "insert into fare_policies (policy_name, version, region, valid_from,"
                " eligibility, fare_rule) values (%s, 1, '서울', now(), '{}', '{}')",
                (VENUE,),
            )
    conn.execute(  # 기사 앱의 진입로별 혼잡도에 보인다
        "insert into entrances (zone_id, name) select zone_id, left(name, 1) || ' 진입로'"
        " from zones z where event_venue_id = %s and not exists (select 1 from"
        " entrances where zone_id = z.zone_id)",
        found,
    )
    zones = dict(
        conn.execute(
            "select name, zone_id from zones where event_venue_id = %s", found
        ).fetchall()
    )
    policy = conn.execute(
        "select policy_id from fare_policies where policy_name = %s", (VENUE,)
    ).fetchone()[0]
    return policy, {zones[name]: rates for name, _, *rates in PLACES}


def draw_times(rate, rng):
    """1분에 rate번 일어나는 일이 STEP 동안 몇 번 일어났는지.

    평균을 맞추고 조금 흔든다.
    """
    return int(rate * STEP.total_seconds() / 60 + rng.random())


def create_calls(conn, policy, zone, at, people):
    party = conn.execute(
        "insert into parties (party_status, mode, created_at) values ('ACTIVE',"
        " 'PARTY_ONLY', %s) returning party_id",
        (at,),
    ).fetchone()[0]
    call = conn.execute(
        "insert into calls (party_id, policy_id, origin, origin_name, mode,"
        " payment_type, request_key, requested_at) values (%s, %s, %s, '가짜 공연장',"
        " 'PARTY_ONLY', 'CARD', %s, %s) returning call_id",
        (party, policy, POINT, uuid.uuid4().hex, at),
    ).fetchone()[0]
    conn.execute(
        "insert into call_conditions (call_id, zone_id, ready_at, headcount, taxi_type)"
        " values (%s, %s, %s, %s, 'MEDIUM')",
        (call, zone, at, people),
    )
    conn.execute(
        "insert into call_events (call_id, after_status, actor, occurred_at) values"
        " (%s, 'REQUESTED', 'CUSTOMER', %s)",
        (call, at),
    )


def move_calls(conn, zone, before, after, at, n):
    """가장 오래 기다린 n건의 상태를 바꾸고 이력을 남긴다.

    실제 배차 코드도 이렇게 두 곳을 함께 써야 예측이 맞다.
    """
    for (call,) in conn.execute(
        "select call_id from calls join call_conditions using (call_id) where zone_id ="
        " %s and status = %s order by requested_at, call_id limit %s",
        (zone, before, n),
    ).fetchall():
        conn.execute("update calls set status = %s where call_id = %s", (after, call))
        conn.execute(
            "insert into call_events (call_id, before_status, after_status, actor,"
            " occurred_at) values (%s, %s, %s, 'SYSTEM', %s)",
            (call, before, after, at),
        )


def run_step(conn, policy, places, at, rng):
    """STEP 하나만큼 신청, 배정, 탑승, 취소를 진행한다."""
    crowd = 0.75 + 0.25 * math.cos(2 * math.pi * at.timestamp() / WAVE)
    with conn.transaction():
        for zone, (arrive, board) in places.items():
            move_calls(conn, zone, "CONFIRMED", "BOARDED", at, draw_times(board, rng))
            move_calls(conn, zone, "REQUESTED", "CONFIRMED", at, draw_times(board, rng))
            queue = conn.execute(
                "select count(*) from calls join call_conditions using (call_id) where"
                " zone_id = %s and status = 'REQUESTED'",
                (zone,),
            ).fetchone()[0]
            move_calls(
                conn,
                zone,
                "REQUESTED",
                "CANCELED",
                at,
                draw_times(queue * GIVE_UP, rng),
            )
            for _ in range(draw_times(arrive * crowd, rng)):
                create_calls(
                    conn, policy, zone, at, rng.choices((1, 2, 3, 4), (3, 4, 2, 1))[0]
                )


def fill_past(conn, policy, places, until, rng):
    """마지막으로 넣은 때(없으면 15분 전)부터 until까지 채운다.

    다음에 넣을 시각을 돌려준다.
    """
    last = conn.execute(
        "select max(e.occurred_at) from call_events e join call_conditions k using"
        " (call_id) where k.zone_id = any(%s)",
        (list(places),),
    ).fetchone()[0]
    at = max(until - PAST, last + STEP) if last else until - PAST
    while at <= until:
        run_step(conn, policy, places, at, rng)
        at += STEP
    return at


def main():
    parser = argparse.ArgumentParser(description="가짜 호출 넣기 (로컬 전용)")
    parser.add_argument(
        "--minutes", type=float, help="이 시간만 넣고 멈춘다. 없으면 계속"
    )
    args = parser.parse_args()
    if os.getenv("SMS_TO_LOG") != "1" or not is_local(database_url()):
        sys.exit(
            "로컬에서만 쓸 수 있어요: docker compose exec api python"
            " tools/fake_calls.py"
        )
    rng, began = random.Random(), time.monotonic()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        policy, places = prepare(conn)
        print(
            "가짜 호출을 넣는 중이에요. 예측은 docker compose logs -f worker-predict"
            " 에서 보세요. 멈추려면 Ctrl+C",
            flush=True,
        )
        while True:
            fill_past(
                conn, policy, places, conn.execute("select now()").fetchone()[0], rng
            )
            waiting = conn.execute(
                "select z.name, coalesce(sum(k.headcount) filter (where c.status in"
                " ('REQUESTED', 'PROVISIONAL', 'CONFIRMED')), 0) from zones z left join"
                " call_conditions k using (zone_id) left join calls c using (call_id)"
                " where z.zone_id = any(%s) group by z.name order by z.name",
                (list(places),),
            ).fetchall()
            print(
                "기다리는 사람  " + "  ".join(f"{name} {n}명" for name, n in waiting),
                flush=True,
            )
            if (
                args.minutes is not None
                and time.monotonic() - began >= args.minutes * 60
            ):
                return
            time.sleep(STEP.total_seconds())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("멈췄어요")
