"""예측 워커: 1분마다 DB의 호출을 세어 구역별 5분·10분 뒤를 예측하고 forecasts 표에
저장한다.

5분마다 서울시 실시간 도시데이터도 받는다. 받지 못해도 예측은 계속한다.

실패하면 그 분은 건너뛰고 다음 차례에 다시 한다. 지난 시각의 예측은 쓸모가 없어 나중에
채우지 않는다.
"""

import os
import time

import psycopg

from core.config import database_url
from prediction import city
from prediction.live import run_forecast

INTERVAL = int(os.getenv("PREDICT_INTERVAL", "60"))
SETTLE = 2  # 분이 바뀌는 순간에 저장 중이던 호출까지 읽는다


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


def main():
    print(
        f"예측 워커 시작 ({INTERVAL}초마다)"
        + (
            "" if city.get_api_key() else ". SEOUL_API_KEY가 없어 서울시 정보 없이 예측"
        ),
        flush=True,
    )
    while True:
        try:
            with psycopg.connect(
                database_url(), autocommit=True, connect_timeout=5
            ) as conn:
                print_result(run_forecast(conn))
                # 느릴 수 있어 예측을 끝낸 뒤에 받는다. 다음 분부터 쓴다
                collect_city(conn)
        except (psycopg.Error, ValueError) as e:
            print(
                f"예측하지 못함, 다음 차례에 다시: {type(e).__name__}: {e}", flush=True
            )
        time.sleep(INTERVAL - (time.time() - SETTLE) % INTERVAL)


if __name__ == "__main__":
    main()
