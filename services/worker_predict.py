"""예측 워커: 1분마다 DB의 호출을 세어 구역별 5분·10분 뒤를 예측하고 forecasts 표에
저장한다.

5분마다 서울시 실시간 도시데이터도 받는다. 받지 못해도 예측은 계속한다.

실패하면 그 분은 건너뛰고 다음 차례에 다시 한다. 지난 시각의 예측은 쓸모가 없어 나중에
채우지 않는다.

DEMAND_ 설정이 있으면 새 호출 예상(demand_forecasts)도 별도 스레드에서 매분 발행한다.
한쪽이 실패하거나 멈춰도 다른 쪽은 계속한다.
"""

import json
import os
import re
import threading
import time

import psycopg

from core.config import database_url
from prediction import city
from prediction.live import run_forecast

INTERVAL = int(os.getenv("PREDICT_INTERVAL", "60"))
SETTLE = 2  # 분이 바뀌는 순간에 저장 중이던 호출까지 읽는다
DEMAND_SETTINGS = ("DEMAND_EVENT_VENUE_ID", "DEMAND_PROFILES")
DEMAND_INTERVAL = 60  # 만료가 120초라 PREDICT_INTERVAL을 늘려도 매분 발행한다
# 잠금이나 느린 조회에 걸리면 그 차례를 포기하고 다음 차례에 다시 한다
DEMAND_LIMITS = "-c statement_timeout=10s -c lock_timeout=5s"


def print_result(result):
    as_of, zones, saved, warnings = result
    print(f"[{as_of:%H:%M}Z] {len(zones)}개 구역, 예측 {saved}줄 저장", flush=True)
    for name, now, row in zones:
        five, ten = row["forecasts"]
        wait = (
            "알 수 없음"
            if five["wait_seconds"] is None
            else f"{five['wait_seconds'] // 60}분"
        )
        print(
            f"  {name}: 지금 {now['waiting_people']}명,"
            f" 신규 5분 {five['new_request_people']}명"
            f"·10분 {ten['new_request_people']}명,"
            f" 미탑승 5분 뒤 {five['waiting_people']}명"
            f"·10분 뒤 {ten['waiting_people']}명, 대기 {wait}",
            flush=True,
        )
    for text in warnings:
        print(f"  경고: {text}", flush=True)


def collect_city(conn):
    try:
        s = city.collect_snapshot(conn)
    except city.CityError as e:
        print(f"  경고: {e}", flush=True)
        return
    if s:
        print(
            f"  서울시 {city.get_area_name()}: {s.observed_at:%H:%M}"
            f" 인구 {s.population:,}명, 비 {s.rain_mm}mm,"
            f" 10분 지하철 승차 {s.subway_board_10m}명, 도로 {s.road_kmh}km/h",
            flush=True,
        )


def publish_demand():
    """설정이 없으면 아무것도 하지 않는다."""
    venue, profiles = (os.getenv(name) for name in DEMAND_SETTINGS)
    if not venue or not profiles:
        return
    began = time.perf_counter()
    try:
        from prediction import demand_worker

        with psycopg.connect(
            database_url(), autocommit=True, connect_timeout=5, options=DEMAND_LIMITS
        ) as conn:
            header, rows, is_new = demand_worker.run_once(
                conn, venue, json.loads(profiles)
            )
    except Exception as e:  # 어떤 오류에도 다음 차례를 이어 간다
        # 원문에는 접속 정보나 호출 값이 섞일 수 있어 고정 사유 코드만 남긴다
        code = str(e) if re.fullmatch(r"[A-Z_]+", str(e)) else ""
        print(
            f"새 호출 예상을 발행하지 못함, 다음 차례에 다시: {type(e).__name__} {code}",
            flush=True,
        )
        return
    unknown = sum(r["status"] == "UNKNOWN" for r in rows)
    print(
        f"[{header['as_of']:%H:%M:%S}Z] 새 호출 예상 {header['status']}"
        f" {header['reason'] or ''} {len(rows)}칸(미상 {unknown}),"
        f" {'저장' if is_new else '이미 있음'}, {time.perf_counter() - began:.3f}초",
        flush=True,
    )


def wait_next(interval):
    time.sleep(interval - (time.time() - SETTLE) % interval)


def run_demand():
    while True:
        publish_demand()
        wait_next(DEMAND_INTERVAL)


def main():
    print(
        f"예측 워커 시작 ({INTERVAL}초마다)"
        + (
            "" if city.get_api_key() else ". SEOUL_API_KEY가 없어 서울시 정보 없이 예측"
        ),
        flush=True,
    )
    if missing := [name for name in DEMAND_SETTINGS if not os.getenv(name)]:
        print(f"새 호출 예상은 발행하지 않음. 설정 없음: {', '.join(missing)}", flush=True)
    else:  # daemon이라 기존 워커가 끝나면 함께 끝난다
        threading.Thread(target=run_demand, daemon=True).start()
    while True:
        try:
            with psycopg.connect(
                database_url(), autocommit=True, connect_timeout=5
            ) as conn:
                print_result(run_forecast(conn))
                # 느릴 수 있어 예측을 끝낸 뒤에 받는다. 다음 분부터 쓴다
                collect_city(conn)
        except Exception as e:  # 여기서 끝나면 새 호출 예상 스레드도 함께 끝난다
            print(f"예측하지 못함, 다음 차례에 다시: {type(e).__name__}", flush=True)
        wait_next(INTERVAL)


if __name__ == "__main__":
    main()
