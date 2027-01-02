"""잠실의 날씨·예보·교통·지하철·인구를 예측 관측 기록(계약 v1)으로 바꾼다.

    python -m prediction.context_feed                     # 한 번 받아 JSONL로 출력
    python -m prediction.context_feed --store --loop      # 출처마다 제 주기로 받아 DB에 저장

지역 참고값이라 event_session_id는 항상 null이고, 예측 모델에는 넣지 않는다.
observed_at은 제공자가 적은 관측(예보는 발표) 시각, received_at은 여기서 받은 시각이다.
예보가 가리키는 때는 payload.target_at, 참고할 수 있는 끝은 payload.valid_until이다.

서울시 도시데이터는 https가 없어 여기서 부르지 않는다. worker_predict.py가 저장한
city_snapshots를 읽기만 한다. 자세한 설명은 docs/context-feed.md.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import socket
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from urllib.parse import quote, unquote

import httpx
import psycopg

from core.config import database_url
from navigation import traffic
from prediction import city, contract

# httpx는 INFO에서 키가 든 주소를 남긴다
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

KMA_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
SUBWAY_URL = "https://swopenapi.seoul.go.kr/api/subway"
HOSTS = {
    ("apis.data.go.kr", None),
    ("openapi.its.go.kr", 9443),
    ("swopenapi.seoul.go.kr", None),
}
KOREA = timezone(timedelta(hours=9))
PLACE = "잠실"
CITY_AREA = "잠실종합운동장"
STATION = "종합운동장"
GRID = (62, 126)
# 잠실종합운동장과 잠실역 둘레
WEST, EAST, SOUTH, NORTH = 127.055, 127.105, 37.500, 37.525

VALID = {
    "CITY": timedelta(minutes=90),
    "WEATHER": timedelta(minutes=120),
    "FORECAST": timedelta(hours=6),
    "TRAFFIC": timedelta(minutes=10),
    "SUBWAY": timedelta(minutes=10),
}
KMA_DELAY = timedelta(minutes=15)  # 발표 시각보다 10분쯤 늦게 열린다
FORECAST_AHEAD = timedelta(hours=12)

TIMEOUT = 10  # 연결과 읽기 한 번
REQUEST_SECONDS = 20  # DNS부터 응답 하나를 다 받을 때까지
ATTEMPTS = 3
RETRY_SECONDS = 1
MAX_BYTES = 5_000_000
transport: httpx.AsyncBaseTransport | None = None

_output_lock = threading.Lock()


class SourceError(Exception):
    """로그에 그대로 적어도 되는 글만 담는다. 주소, 키, 응답 원문은 넣지 않는다."""


class RetryableError(SourceError):
    pass


class KeyMissing(SourceError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _sleep(seconds):
    time.sleep(seconds)


# 받기 ----------------------------------------------------------------------


def _get_key(name):
    key = os.getenv(name)
    if not key:
        raise KeyMissing(f"{name}가 없음")
    return key


def _fetch(url, params=None):
    target = httpx.URL(url)
    if target.scheme != "https" or (target.host, target.port) not in HOSTS:
        raise SourceError("허용하지 않은 주소")
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return _fetch_once(target, params)
        except RetryableError:
            if attempt == ATTEMPTS:
                raise
        _sleep(attempt * RETRY_SECONDS)


async def _read_answer(url, params):
    content = bytearray()
    # httpx의 timeout은 읽기 한 번마다 새로 센다. DNS부터 본문 끝까지는 여기서 막는다
    async with (
        asyncio.timeout(REQUEST_SECONDS),
        httpx.AsyncClient(
            timeout=TIMEOUT, follow_redirects=False, transport=transport
        ) as client,
        client.stream("GET", url, params=params) as answer,
    ):
        code = answer.status_code
        if code == 429 or code >= 500:
            raise RetryableError(f"HTTP {code}")
        if code != 200:
            raise SourceError(f"HTTP {code}")
        async for chunk in answer.aiter_bytes():
            content += chunk
            if len(content) > MAX_BYTES:
                raise SourceError("응답이 너무 큼")
    return content


class _Loop(asyncio.SelectorEventLoop):
    """DNS를 데몬 스레드에서 푼다.

    기본 루프는 DNS를 실행기 스레드에 맡기고, asyncio.run()은 시간이 지나 취소한 뒤에도
    그 스레드가 끝나기를 기다린다.
    """

    async def getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        answer = self.create_future()

        def finish(found, error):
            if answer.done():  # 이미 취소됨
                return
            if error:
                answer.set_exception(error)
            else:
                answer.set_result(found)

        def resolve():
            found = error = None
            try:
                found = socket.getaddrinfo(host, port, family, type, proto, flags)
            except Exception as problem:
                error = problem
            # 기다리지 않고 루프를 이미 닫았으면 전할 곳이 없다
            with contextlib.suppress(RuntimeError):
                self.call_soon_threadsafe(finish, found, error)

        threading.Thread(target=resolve, daemon=True).start()
        return await answer


def _fetch_once(url, params):
    try:
        content = asyncio.run(_read_answer(url, params), loop_factory=_Loop)
    except TimeoutError:
        raise RetryableError("응답 시간 초과") from None
    except httpx.HTTPError as error:
        # 오류 글에 키가 든 주소가 있을 수 있어 종류만 남긴다
        raise RetryableError(type(error).__name__) from None
    try:
        return json.loads(content)
    except ValueError:
        raise SourceError("응답이 JSON이 아님") from None


def _clean_code(code):
    """응답에 적힌 결과 코드. 코드 모양이 아니면 원문을 옮기지 않는다."""
    text = str(code)
    return text if re.fullmatch(r"(?:(?:INFO|ERROR)-)?\d{1,3}", text) else "모름"


# 기록 만들기 ----------------------------------------------------------------


def _parse_korea_time(text, form):
    return datetime.strptime(text, form).replace(tzinfo=KOREA)


def _parse_number(value, low, high):
    """범위 밖이거나 숫자가 아니면 None. 기상청은 빠진 값을 -999나 900 이상으로 적는다."""
    try:
        number = float(str(value))
    except ValueError:
        return None
    return number if low <= number <= high else None


def _parse_count(value, high):
    number = _parse_number(value, 0, high)
    return int(number) if number is not None and number.is_integer() else None


def _make_record(source, kind, observed_at, received_at, payload, units):
    payload = {
        "place": PLACE,
        **payload,
        "units": units,
        "valid_until": contract.format_utc(observed_at + VALID[kind]),
    }
    # 원본에 개정 번호가 없다. 내용이 바뀌면 다른 관측으로 남긴다
    digest = hashlib.sha256(contract.dumps(payload).encode()).hexdigest()[:16]
    observed = contract.format_utc(observed_at)
    return {
        "schema_version": 1,
        "source": source,
        "source_event_id": f"{kind}:{observed}:{digest}",
        "event_session_id": None,
        "kind": kind,
        "revision": 0,
        "op": "UPSERT",
        "observed_at": observed,
        "received_at": received_at.astimezone(timezone.utc).isoformat(),
        "payload": payload,
    }


# 기상청 --------------------------------------------------------------------


def list_weather_bases(now):
    """초단기실황은 매시 정각."""
    last = (now.astimezone(KOREA) - KMA_DELAY).replace(
        minute=0, second=0, microsecond=0
    )
    return [last, last - timedelta(hours=1)]


def list_forecast_bases(now):
    """단기예보는 02시부터 3시간마다."""
    last = (now.astimezone(KOREA) - KMA_DELAY).replace(
        minute=0, second=0, microsecond=0
    )
    last -= timedelta(hours=(last.hour - 2) % 3)
    return [last, last - timedelta(hours=3)]


def _fetch_kma(operation, bases, rows):
    # 포털은 키를 두 모양으로 준다. 이미 %로 바꾼 키를 그대로 넣으면 두 번 바뀐다
    key = unquote(_get_key("DATA_GO_API_KEY"))
    for base in bases:
        body = _fetch(
            f"{KMA_URL}/{operation}",
            {
                "serviceKey": key,
                "dataType": "JSON",
                "pageNo": 1,
                "numOfRows": rows,
                "base_date": f"{base:%Y%m%d}",
                "base_time": f"{base:%H%M}",
                "nx": GRID[0],
                "ny": GRID[1],
            },
        )
        received_at = _now()
        code = body["response"]["header"]["resultCode"]
        if code == "03":  # 아직 올라오지 않음
            continue
        if code != "00":
            raise SourceError(f"기상청 응답 코드 {_clean_code(code)}")
        return body["response"]["body"]["items"]["item"], received_at
    raise SourceError("기상청에 아직 자료가 없음")


def _get_issued_at(items):
    if any((int(item["nx"]), int(item["ny"])) != GRID for item in items):
        raise SourceError("요청한 격자가 아님")
    times = {item["baseDate"] + item["baseTime"] for item in items}
    if len(times) != 1:
        raise SourceError("발표 시각이 섞였거나 없음")
    return _parse_korea_time(times.pop(), "%Y%m%d%H%M")


def parse_weather(items, received_at):
    observed_at = _get_issued_at(items)
    values = {item["category"]: item["obsrValue"] for item in items}
    temperature = _parse_number(values.get("T1H"), -60, 60)
    rain = _parse_number(values.get("RN1"), 0, 500)
    if temperature is None and rain is None:
        raise SourceError("기온과 강수량이 모두 없음")
    payload = {
        "nx": GRID[0],
        "ny": GRID[1],
        "temperature_c": temperature,
        "rain_mm": rain,
        "rain_period_minutes": 60,
        "precipitation_type": _parse_count(values.get("PTY"), 9),
        "humidity_pct": _parse_number(values.get("REH"), 0, 100),
        "wind_mps": _parse_number(values.get("WSD"), 0, 100),
    }
    units = {
        "temperature_c": "℃",
        "rain_mm": "mm",
        "precipitation_type": "기상청 PTY 코드",
        "humidity_pct": "%",
        "wind_mps": "m/s",
    }
    return [_make_record("KMA", "WEATHER", observed_at, received_at, payload, units)]


def parse_rain(text):
    """예보 강수량을 (값, 최소, 최대) mm로. '1mm 미만'처럼 범위면 값은 None이다."""
    text = str(text).strip()
    if text == "강수없음":
        return 0.0, 0.0, 0.0
    found = re.fullmatch(
        r"(\d+(?:\.\d+)?)\s*(?:mm)?"
        r"(?:\s*~\s*(\d+(?:\.\d+)?)\s*(?:mm)?)?\s*(미만|이상)?",
        text,
    )
    if not found:
        return None, None, None
    first, word = float(found[1]), found[3]
    second = first if found[2] is None else float(found[2])
    # 900 이상은 기상청의 결측 표시다. 한쪽 경계만 틀려도 범위를 믿을 수 없다
    if not first <= second < 900:
        return None, None, None
    if found[2] is not None:
        return None, first, second
    if word == "미만":
        return None, 0.0, first
    if word == "이상":
        return None, first, None
    return first, first, first


def parse_forecast(items, received_at):
    """앞으로 12시간을 한 시간에 한 기록씩."""
    issued_at = _get_issued_at(items)
    hours = defaultdict(dict)
    for item in items:
        target_at = _parse_korea_time(item["fcstDate"] + item["fcstTime"], "%Y%m%d%H%M")
        hours[target_at][item["category"]] = item["fcstValue"]
    units = {
        "temperature_c": "℃",
        "rain_mm": "mm",
        "rain_mm_min": "mm",
        "rain_mm_max": "mm",
        "rain_probability_pct": "%",
        "precipitation_type": "기상청 PTY 코드",
    }
    records = []
    for target_at, values in sorted(hours.items()):
        if not received_at < target_at <= received_at + FORECAST_AHEAD:
            continue
        temperature = _parse_number(values.get("TMP"), -60, 60)
        rain, rain_min, rain_max = parse_rain(values.get("PCP"))
        if temperature is None and rain_min is None:
            continue
        payload = {
            "nx": GRID[0],
            "ny": GRID[1],
            "target_at": contract.format_utc(target_at),
            "temperature_c": temperature,
            "rain_mm": rain,
            "rain_mm_min": rain_min,
            "rain_mm_max": rain_max,
            "rain_period_minutes": 60,
            "rain_probability_pct": _parse_number(values.get("POP"), 0, 100),
            "precipitation_type": _parse_count(values.get("PTY"), 9),
        }
        records.append(
            _make_record("KMA", "FORECAST", issued_at, received_at, payload, units)
        )
    if not records:
        raise SourceError("앞으로 12시간의 예보가 없음")
    return records


def collect_weather():
    return parse_weather(*_fetch_kma("getUltraSrtNcst", list_weather_bases(_now()), 60))


def collect_forecast():
    return parse_forecast(*_fetch_kma("getVilageFcst", list_forecast_bases(_now()), 400))


# ITS -----------------------------------------------------------------------


def _is_past_item(item, received_at):
    try:
        return _parse_korea_time(item["createdDate"], "%Y%m%d%H%M%S") <= received_at
    except (KeyError, TypeError, ValueError):
        return False


def parse_traffic(body, received_at):
    """제공 시각이 같은 도로끼리 한 기록. 시각이 다른 속도를 한 시각으로 묶지 않는다."""
    groups = defaultdict(dict)
    # read_items는 5분 앞선 시각까지 받아 도로마다 가장 늦은 줄만 남긴다. 미래 줄을 먼저
    # 빼지 않으면 그 줄이 정상 관측을 밀어낸다
    items = [i for i in body["body"]["items"] if _is_past_item(i, received_at)]
    links = traffic.read_items(items, {}, received_at)
    for link_id, speed in links.items():
        groups[speed.observed_at][link_id] = speed.kmh
    if not groups:
        raise SourceError("쓸 수 있는 도로 속도가 없음")
    return [
        _make_record(
            "ITS",
            "TRAFFIC",
            observed_at,
            received_at,
            {
                "bounds": [WEST, SOUTH, EAST, NORTH],
                "median_kmh": median(speeds.values()),
                "link_count": len(speeds),
                "links": speeds,
            },
            {"median_kmh": "km/h", "links": "km/h"},
        )
        for observed_at, speeds in sorted(groups.items())
    ]


def collect_traffic():
    body = _fetch(
        traffic.ITS_URL,
        {
            "apiKey": _get_key("ITS_API_KEY"),
            "type": "all",
            "getType": "json",
            "minX": WEST,
            "maxX": EAST,
            "minY": SOUTH,
            "maxY": NORTH,
        },
    )
    return parse_traffic(body, _now())


# 지하철 ---------------------------------------------------------------------


def parse_subway(body, received_at):
    """열차마다 한 기록. 열차마다 제공 시각(recptnDt)이 다르다."""
    code = (body.get("errorMessage") or body).get("code")
    if code == "INFO-200":  # 지금 오는 열차가 없음
        return []
    if code != "INFO-000":
        raise SourceError(f"지하철 응답 코드 {_clean_code(code)}")
    trains, records = body["realtimeArrivalList"], []
    for train in trains:
        try:
            observed_at = _parse_korea_time(train["recptnDt"][:19], "%Y-%m-%d %H:%M:%S")
        except (KeyError, TypeError, ValueError):
            continue
        status = _parse_count(train.get("arvlCd"), 99)
        seconds = _parse_count(train.get("barvlDt"), 7200)
        # 남은 시간을 모를 때도 0이 온다. 진입(0)과 도착(1)일 때만 진짜 0초다
        if seconds == 0 and status not in (0, 1):
            seconds = None
        payload = {
            "station": STATION,
            "line_id": train.get("subwayId"),
            "direction": train.get("updnLine"),
            "train_no": train.get("btrainNo"),
            "arrival_seconds": seconds,
            "arrival_code": status,
        }
        units = {"arrival_seconds": "초", "arrival_code": "서울시 arvlCd 코드"}
        records.append(
            _make_record(
                "SEOUL_SUBWAY", "SUBWAY", observed_at, received_at, payload, units
            )
        )
    if trains and not records:
        raise SourceError("지하철 제공 시각을 읽지 못함")
    return records


def collect_subway():
    key = quote(_get_key("SEOUL_SUBWAY_API_KEY"), safe="")
    body = _fetch(
        f"{SUBWAY_URL}/{key}/json/realtimeStationArrival/0/20/{quote(STATION)}"
    )
    return parse_subway(body, _now())


# 서울시 도시데이터 ------------------------------------------------------------


# city.get_latest_snapshot은 마지막에 받은 한 줄만 준다. 그 줄의 관측 시각이 미래면 앞의
# 정상 관측까지 못 쓰므로 미래 줄을 먼저 뺀다
CITY_SNAPSHOT = """select observed_at, population, population_next, rain_mm, rain_type,
    subway_board_10m, road_kmh from city_snapshots
    where area = %(area)s and fetched_at > %(fetched_after)s
      and observed_at > %(observed_after)s and observed_at <= %(at)s
    order by fetched_at desc limit 1"""


def _to_float(value):
    """numeric 열은 Decimal로 읽히고 NaN일 수 있다. 둘 다 JSON에 넣을 수 없다."""
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _clean_population(people):
    """-999 같은 음수는 빠진 값이다. 0명은 그대로 둔다."""
    if type(people) not in (int, float) or not math.isfinite(people) or people < 0:
        return None
    return people


def _get_city_snapshot(conn, at):
    row = conn.execute(
        CITY_SNAPSHOT,
        {
            "area": CITY_AREA,
            "fetched_after": at - city.FRESH,
            "observed_after": at - city.OLDEST,
            "at": at,
        },
    ).fetchone()
    return row and city.Snapshot(
        *row[:2], [(datetime.fromisoformat(when), n) for when, n in row[2]], *row[3:]
    )


def make_city_record(snapshot, received_at):
    payload = {
        "area": CITY_AREA,
        "population": snapshot.population,
        "population_next": [
            {
                "target_at": contract.format_utc(at),
                "population": _clean_population(people),
            }
            for at, people in snapshot.population_next
        ],
        # observed_at은 인구의 시각이다. 아래 값은 city_snapshots에 제 시각이 없다
        "unknown_time": {
            "rain_mm": _to_float(snapshot.rain_mm),
            "rain_type": snapshot.rain_type,
            "subway_board_10m": snapshot.subway_board_10m,
            "road_kmh": _to_float(snapshot.road_kmh),
        },
    }
    units = {
        "population": "명",
        "rain_mm": "mm",
        "subway_board_10m": "명/10분",
        "road_kmh": "km/h",
    }
    return _make_record(
        "SEOUL_CITYDATA", "CITY", snapshot.observed_at, received_at, payload, units
    )


def collect_city():
    # 워커가 다른 곳을 받도록 설정돼 있으면 잠실 행이 새로 쌓이지 않는다
    if city.get_area_name() != CITY_AREA:
        raise SourceError(f"CITY_AREA가 {CITY_AREA}이 아님")
    with psycopg.connect(database_url(), connect_timeout=5) as conn:
        snapshot = _get_city_snapshot(conn, _now())
    if snapshot is None:
        raise SourceError("최근 city_snapshots가 없음 (worker_predict.py가 채운다)")
    return [make_city_record(snapshot, _now())]


# 실행 ----------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    collect: Callable[[], list]
    seconds: int  # --loop에서 다시 받는 간격
    needs_db: bool = False


SOURCES = {
    "weather": Source(collect_weather, 600),
    "forecast": Source(collect_forecast, 1800),
    "traffic": Source(collect_traffic, 300),
    "subway": Source(collect_subway, 120),
    "city": Source(collect_city, 300, needs_db=True),
}


def _is_usable(record):
    observed_at, received_at, valid_until = (
        datetime.fromisoformat(text)
        for text in (
            record["observed_at"],
            record["received_at"],
            record["payload"]["valid_until"],
        )
    )
    return observed_at <= received_at <= valid_until


def collect(name):
    """(쓸 수 있는 기록, 버린 수). 유효기간이 지났거나 미래에 관측한 값은 버린다."""
    found = {r["source_event_id"]: r for r in SOURCES[name].collect()}
    records = [r for r in found.values() if _is_usable(r)]
    if found and not records:
        raise SourceError(f"유효기간이 지났거나 시각이 미래인 값뿐 ({len(found)}건)")
    return records, len(found) - len(records)


def load_append():
    try:
        from prediction.observations import append
    except ImportError:
        raise SourceError(
            "관측 저장소(prediction.observations)가 없어 --store를 쓸 수 없음"
        ) from None
    return append


def store_records(records, append):
    """한 출처의 기록을 한 트랜잭션에 저장하고 새로 들어간 수를 돌려준다."""
    with psycopg.connect(database_url(), connect_timeout=5) as conn:
        return sum(bool(append(conn, record)) for record in records)


def write_records(records, path=None):
    text = "".join(contract.dumps(record) + "\n" for record in records)
    with _output_lock:
        if path is None:
            sys.stdout.write(text)
            sys.stdout.flush()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as target:
            target.write(text)


def run_source(name, append=None, write=None):
    """한 출처를 받아 내보낸다. 실패해도 예외를 내지 않아 다른 출처는 계속된다."""
    try:
        records, dropped = collect(name)
        text = f"{len(records)}건"
        if dropped:
            text += f", 유효기간 밖이라 버림 {dropped}건"
        if write:
            write(records)
        if append:
            # 받기가 끝난 뒤에 연결한다. 외부 응답을 기다리며 트랜잭션을 잡지 않는다
            text += f", 새로 저장 {store_records(records, append)}건"
        succeeded = True
    except KeyMissing as error:
        text, succeeded = f"건너뜀: {error}", True
    except SourceError as error:
        text, succeeded = f"실패: {error}", False
    except psycopg.errors.UndefinedTable:
        text, succeeded = "실패: 필요한 표가 없음 (alembic upgrade head)", False
    except Exception as error:
        text, succeeded = f"실패: {type(error).__name__}", False
    print(f"[{_now():%H:%M:%S}Z] {name} {text}", file=sys.stderr, flush=True)
    return succeeded


def repeat_source(name, stop, append=None, write=None):
    while not stop.is_set():
        started = time.monotonic()
        run_source(name, append, write)
        stop.wait(max(1, SOURCES[name].seconds - (time.monotonic() - started)))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="prediction.context_feed",
        description="잠실의 날씨·예보·교통·지하철·인구를 관측 기록으로 받는다.",
    )
    parser.add_argument(
        "--source",
        action="append",
        choices=SOURCES,
        help="받을 출처. 여러 번 쓴다. 없으면 모두 (city는 DB가 필요해 --store일 때만)",
    )
    parser.add_argument("--store", action="store_true", help="관측 저장소에 저장")
    parser.add_argument(
        "--output", type=Path, help="JSONL을 덧붙일 파일. --store도 없으면 표준 출력"
    )
    parser.add_argument("--loop", action="store_true", help="출처마다 제 주기로 반복")
    args = parser.parse_args(argv)

    names = list(
        dict.fromkeys(
            args.source
            or [n for n, s in SOURCES.items() if args.store or not s.needs_db]
        )
    )
    try:
        append = load_append() if args.store else None
    except SourceError as error:
        print(f"오류: {error}", file=sys.stderr)
        return 1
    write = None
    if args.output or not args.store:

        def write(records):
            write_records(records, args.output)

    if not args.loop:
        # 앞이 실패해도 끝까지 받는다
        return 0 if all([run_source(name, append, write) for name in names]) else 1

    stop = threading.Event()
    threads = [
        threading.Thread(
            target=repeat_source, args=(name, stop, append, write), daemon=True
        )
        for name in names
    ]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
