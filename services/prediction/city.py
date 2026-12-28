"""서울시 실시간 도시데이터(OA-21285).

한 번 부르면 실시간 인구와 12시간 전망, 비, 지하철 승차, 도로 속도가 함께 온다.

5분마다 받아 city_snapshots에 남긴다. 예측에는 인구 전망만 쓴다. 비·지하철·도로는 얼마나
영향을 주는지
아직 배울 기록이 없어 모으기만 한다. 키는 SEOUL_API_KEY이고, 없거나 받지 못하면 이 정보
없이 예측한다.

shortcut: 서비스하는 곳이 잠실 한 곳이라 장소가 하나다. 늘어나면 행사장마다 장소를
정한다.
"""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
from psycopg.types.json import Jsonb

# 서울시가 https를 주지 않는다. 키가 주소에 들어가므로 주소를 로그에 적지 않는다
URL = "http://openapi.seoul.go.kr:8088"
KOREA = timezone(timedelta(hours=9))
EVERY = timedelta(minutes=5)
FRESH = timedelta(minutes=20)  # 받은 지 이보다 오래되면 쓰지 않는다
# 인구는 보통 30분쯤 늦게 나온다. 이보다 늦으면 쓰지 않는다
OLDEST = timedelta(minutes=90)
LOW, HIGH = 0.5, 2.0  # 인구 전망이 신청을 바꾸는 한도
transport: httpx.BaseTransport | None = None


class CityError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    observed_at: datetime
    population: int
    population_next: list  # [(시각, 인구)]
    rain_mm: float | None = None
    rain_type: str | None = None
    subway_board_10m: int | None = None
    road_kmh: float | None = None


def get_api_key():
    return os.getenv("SEOUL_API_KEY")


def get_area_name():
    return os.getenv("CITY_AREA") or "잠실종합운동장"


def _parse_number(value):
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def _get_middle(row, name):
    low, high = (
        _parse_number(row.get(f"{name}_MIN")),
        _parse_number(row.get(f"{name}_MAX")),
    )
    return None if low is None or high is None else round((low + high) / 2)


def _parse_time(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=KOREA)


def parse_snapshot(body):
    try:
        data = body["CITYDATA"]
        people = data["LIVE_PPLTN_STTS"][0]
        population, observed_at = (
            _get_middle(people, "AREA_PPLTN"),
            _parse_time(people["PPLTN_TIME"]),
        )
        nexts = [
            (_parse_time(row["FCST_TIME"]), _get_middle(row, "FCST_PPLTN"))
            for row in people.get("FCST_PPLTN") or []
        ]
    except (KeyError, IndexError, TypeError, ValueError):
        result = body.get("RESULT") if isinstance(body, dict) else None
        code = result and (result.get("RESULT.CODE") or result.get("CODE"))
        raise CityError(f"서울시 응답을 읽지 못함 ({code or '모양이 다름'})") from None
    if population is None:
        raise CityError("서울시 응답에 인구가 없음")

    # 인구가 아닌 항목은 점검 중이면 빠지거나 모양이 다르다. 없으면 비워 둔다
    def first(
        name,
    ):
        part = data.get(name)
        part = part[0] if isinstance(part, list) and part else part
        return part if isinstance(part, dict) else {}

    weather, road = (
        first("WEATHER_STTS"),
        first("ROAD_TRAFFIC_STTS").get("AVG_ROAD_DATA") or {},
    )
    kind, subway = weather.get("PRECPT_TYPE"), first("LIVE_SUB_PPLTN")
    return Snapshot(
        observed_at,
        population,
        [(at, n) for at, n in nexts if n is not None],
        0.0 if kind == "없음" else _parse_number(weather.get("PRECIPITATION")),
        kind,
        _get_middle(subway, "SUB_10WTHN_GTON_PPLTN"),
        _parse_number(road.get("ROAD_TRAFFIC_SPD")),
    )


def fetch_snapshot():
    area = quote(get_area_name(), safe="")
    try:
        with httpx.Client(timeout=10, transport=transport) as client:
            answer = client.get(f"{URL}/{get_api_key()}/json/citydata/1/5/{area}")
            return parse_snapshot(answer.raise_for_status().json())
    except (httpx.HTTPError, ValueError) as e:
        # 오류 글에 키가 든 주소가 있어 원래 오류를 붙이지 않는다
        raise CityError(f"서울시 도시데이터를 받지 못함 ({type(e).__name__})") from None


def collect_snapshot(conn):
    """받을 때가 됐으면 받아서 저장한다. 받았으면 Snapshot, 아니면 None."""
    if (
        not get_api_key()
        or conn.execute(
            "select 1 from city_snapshots where area = %s and fetched_at > now() - %s",
            (get_area_name(), EVERY - timedelta(seconds=10)),
        ).fetchone()
    ):
        return None
    s = fetch_snapshot()
    conn.execute(
        "insert into city_snapshots (area, observed_at, population, population_next,"
        " rain_mm, rain_type, subway_board_10m, road_kmh) values (%s, %s, %s, %s, %s,"
        " %s, %s, %s)",
        (
            get_area_name(),
            s.observed_at,
            s.population,
            Jsonb([[at.isoformat(), n] for at, n in s.population_next]),
            s.rain_mm,
            s.rain_type,
            s.subway_board_10m,
            s.road_kmh,
        ),
    )
    return s


def get_latest_snapshot(conn, as_of):
    row = conn.execute(
        "select observed_at, population, population_next, rain_mm, rain_type,"
        " subway_board_10m, road_kmh from city_snapshots where area = %s and fetched_at"
        " > %s and observed_at > %s order by fetched_at desc limit 1",
        (get_area_name(), as_of - FRESH, as_of - OLDEST),
    ).fetchone()
    return row and Snapshot(
        row[0], row[1], [(datetime.fromisoformat(at), n) for at, n in row[2]], *row[3:]
    )


def _estimate_population(snapshot, at):
    """at의 인구. 전망은 한 시간 간격이라 그 사이는 곧게 잇는다. 전망 밖이면 None."""
    points = [
        (snapshot.observed_at, snapshot.population),
        *(p for p in sorted(snapshot.population_next) if p[0] > snapshot.observed_at),
    ]
    for (t0, n0), (t1, n1) in zip(points, points[1:]):
        if t0 <= at <= t1:
            return n0 + (n1 - n0) * ((at - t0) / (t1 - t0))
    return None


def calculate_population_ratio(snapshot, as_of, minutes):
    """지금과 견준 minutes분 뒤의 인구 비율. 모르면 1(그대로)."""
    now, then = (
        _estimate_population(snapshot, as_of),
        _estimate_population(snapshot, as_of + timedelta(minutes=minutes)),
    )
    return min(max(then / now, LOW), HIGH) if now and then else 1.0
