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
import threading
import time
import traceback
from pathlib import Path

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
# demand_store가 내는 사유. 조회와 모델의 사유는 예외가 아니라 문서의 reason으로 온다
STORE_REASONS = (
    "INVALID_HEADER",
    "INVALID_ROWS",
    "INVALID_PARTIES",
    "FORECAST_CONFLICT",
    "OUT_OF_ORDER",
)


def describe_error(e):
    """로그에 남길 오류. 원문에는 접속 정보나 호출 값이 섞일 수 있어 적지 않는다.

    접속 끊김, 잠금, 시간 초과는 종류만, 아는 사유는 코드까지 적는다. 나머지는 예상하지
    못한 오류라 지나온 파일명과 줄 번호를 적는다. 예외를 문자열로 바꾸지 않는다. 코드처럼
    생긴 비밀값이 나오거나 __str__이 실패해 워커가 끝날 수 있다.
    """
    name = type(e).__name__
    if isinstance(e, psycopg.OperationalError):
        return name
    if type(e) is ValueError and len(e.args) == 1:
        reason = e.args[0]
        if type(reason) is str and reason in STORE_REASONS:
            return f"{name} {reason}"
    places = (
        f"{Path(frame.f_code.co_filename).name}:{line}"
        for frame, line in traceback.walk_tb(e.__traceback__)
    )
    return f"{name} ({' > '.join(places)})"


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
        print(f"  경고: 서울시 정보를 받지 못함: {describe_error(e)}", flush=True)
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
    venues, profiles = (os.getenv(name) for name in DEMAND_SETTINGS)
    if not venues or not profiles:
        return
    for venue in dict.fromkeys(filter(None, map(str.strip, venues.split(",")))):
        began = time.perf_counter()
        try:
            from prediction import demand_worker

            given = json.loads(profiles)
            if given and all(isinstance(v, dict) for v in given.values()):
                if venue not in given:
                    print(
                        f"{venue}: DEMAND_PROFILES에 이 행사장의 값이 없음", flush=True
                    )
                    continue
                given = given[venue]
            with psycopg.connect(
                database_url(),
                autocommit=True,
                connect_timeout=5,
                options=DEMAND_LIMITS,
            ) as conn:
                header, rows, is_new = demand_worker.run_once(conn, venue, given)
        except Exception as e:  # 어떤 오류에도 다음 차례를 이어 간다
            print(
                f"{venue} 새 호출 예상을 발행하지 못함, 다음 차례에 다시:"
                f" {describe_error(e)}",
                flush=True,
            )
            continue
        unknown = sum(r["status"] == "UNKNOWN" for r in rows)
        print(
            f"[{header['as_of']:%H:%M:%S}Z] {venue} 새 호출 예상 {header['status']}"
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
            print(f"예측하지 못함, 다음 차례에 다시: {describe_error(e)}", flush=True)
        wait_next(INTERVAL)


if __name__ == "__main__":
    main()
