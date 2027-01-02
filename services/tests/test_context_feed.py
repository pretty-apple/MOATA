"""외부 응답은 모두 지어낸 것이다. 네트워크를 쓰지 않고 운영 DB에 저장하지 않는다."""

import asyncio
import json
import socket
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import ModuleType

import httpx
import psycopg
import pytest

from prediction import city
from prediction import context_feed as feed

NOW = datetime(2027, 1, 2, 3, 20, tzinfo=timezone.utc)  # 한국 12:20
KEY = "fake+key/1234=="
KEYS = ("DATA_GO_API_KEY", "ITS_API_KEY", "SEOUL_SUBWAY_API_KEY")


def kma(items, code="00"):
    return {
        "response": {
            "header": {"resultCode": code, "resultMsg": "x"},
            "body": {"items": {"item": items}},
        }
    }


def observed(base="1200", **values):
    return [
        {
            "baseDate": "20270102",
            "baseTime": base,
            "category": name,
            "nx": 62,
            "ny": 126,
            "obsrValue": value,
        }
        for name, value in values.items()
    ]


def expected(hour, **values):
    return [
        {
            "baseDate": "20270102",
            "baseTime": "1100",
            "category": name,
            "fcstDate": "20270102",
            "fcstTime": hour,
            "fcstValue": value,
            "nx": 62,
            "ny": 126,
        }
        for name, value in values.items()
    ]


def link(link_id, speed, at="20270102121500"):
    return {"linkId": link_id, "speed": speed, "createdDate": at}


def train(number="2101", seconds="120", code="99", at="2027-01-02 12:19:00"):
    return {
        "subwayId": "1002",
        "updnLine": "내선",
        "btrainNo": number,
        "barvlDt": seconds,
        "arvlCd": code,
        "recptnDt": at,
    }


def subway(*trains):
    return {
        "errorMessage": {"status": 200, "code": "INFO-000"},
        "realtimeArrivalList": list(trains),
    }


GOOD = {
    "getUltraSrtNcst": kma(observed(T1H="-3.5", RN1="0", PTY="0", REH="40", WSD="2")),
    "getVilageFcst": kma(
        expected("1300", TMP="-2", PCP="강수없음", POP="0", PTY="0")
        + expected("1400", TMP="-1", PCP="1mm 미만", POP="60", PTY="1")
    ),
    "newTrafficInfo": {"body": {"items": [link("A", "20"), link("B", "40")]}},
    "realtimeStationArrival": subway(train()),
}


@pytest.fixture
def web(monkeypatch):
    """answers의 이름이 주소에 있으면 그 답을 준다. 목록이면 차례로 준다."""
    for name in KEYS:
        monkeypatch.setenv(name, KEY)
    state = {"answers": dict(GOOD), "requests": [], "sleeps": []}

    def answer(request):
        state["requests"].append(request)
        name = next(n for n in state["answers"] if n in request.url.path)
        found = state["answers"][name]
        if isinstance(found, list):
            found = found.pop(0)
        if isinstance(found, Exception):
            raise found
        return found if isinstance(found, httpx.Response) else httpx.Response(
            200, json=found
        )

    monkeypatch.setattr(feed, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(feed, "_now", lambda: NOW)
    monkeypatch.setattr(feed, "_sleep", state["sleeps"].append)
    return state


@pytest.fixture
def no_database(monkeypatch):
    def connect(*_, **__):
        raise AssertionError("DB에 연결하면 안 됨")

    monkeypatch.setattr(feed.psycopg, "connect", connect)


def only(name):
    records, _ = feed.collect(name)
    [record] = records
    return record


# 기록 모양 ------------------------------------------------------------------


def test_every_record_follows_the_contract(web):
    for name in ("weather", "forecast", "traffic", "subway"):
        records, dropped = feed.collect(name)
        assert records and dropped == 0
        for record in records:
            assert set(record) == {
                "schema_version", "source", "source_event_id", "event_session_id",
                "kind", "revision", "op", "observed_at", "received_at", "payload",
            }  # fmt: skip
            assert (record["schema_version"], record["revision"], record["op"]) == (
                1,
                0,
                "UPSERT",
            )
            assert record["event_session_id"] is None
            assert record["kind"] == name.upper()
            assert datetime.fromisoformat(record["observed_at"]).tzinfo
            assert datetime.fromisoformat(record["received_at"]) == NOW
            assert record["payload"]["units"]
            json.dumps(record, allow_nan=False)


def test_same_observation_keeps_its_id_and_changed_one_gets_a_new_id():
    def make(received_at, **values):
        return feed.parse_weather(observed(**values), received_at)[0]

    first = make(NOW, T1H="1", RN1="0")
    again = make(NOW + timedelta(minutes=5), T1H="1", RN1="0")
    changed = make(NOW, T1H="2", RN1="0")
    assert {**again, "received_at": first["received_at"]} == first
    assert changed["source_event_id"] != first["source_event_id"]


# 기상청 --------------------------------------------------------------------


def test_weather_uses_the_provider_time_and_keeps_zero(web):
    record = only("weather")
    assert record["observed_at"] == "2027-01-02T03:00:00Z"
    payload = record["payload"]
    assert (payload["temperature_c"], payload["rain_mm"]) == (-3.5, 0)
    assert payload["valid_until"] == "2027-01-02T05:00:00Z"
    [request] = web["requests"]
    query = request.url.params
    assert (query["base_date"], query["base_time"]) == ("20270102", "1200")
    assert (query["nx"], query["ny"], query["serviceKey"]) == ("62", "126", KEY)


def test_weather_missing_value_is_not_zero():
    [record] = feed.parse_weather(observed(T1H="3", RN1="-998.9"), NOW)
    assert record["payload"]["rain_mm"] is None
    with pytest.raises(feed.SourceError):
        feed.parse_weather(observed(T1H="999", RN1="-999"), NOW)


def test_weather_rejects_another_grid_or_mixed_times():
    with pytest.raises(feed.SourceError, match="격자"):
        feed.parse_weather([{**observed(T1H="3")[0], "nx": 60}], NOW)
    with pytest.raises(feed.SourceError, match="발표 시각"):
        feed.parse_weather(observed(T1H="3") + observed("1100", RN1="0"), NOW)


def test_encoded_key_is_not_encoded_twice(web, monkeypatch):
    monkeypatch.setenv("DATA_GO_API_KEY", "fake%2Bkey%2F1234%3D%3D")
    feed.collect("weather")
    assert web["requests"][0].url.params["serviceKey"] == KEY


def test_falls_back_to_the_previous_hour_when_not_published(web):
    web["answers"]["getUltraSrtNcst"] = [
        kma([], "03"),
        kma(observed("1100", T1H="1", RN1="0")),
    ]
    assert only("weather")["observed_at"] == "2027-01-02T02:00:00Z"
    assert [r.url.params["base_time"] for r in web["requests"]] == ["1200", "1100"]


@pytest.mark.parametrize(
    "korea, weather, forecast",
    [
        ((2, 12, 14), "0102 1100", "0102 1100"),
        ((2, 12, 15), "0102 1200", "0102 1100"),
        ((2, 14, 14), "0102 1300", "0102 1100"),
        ((2, 14, 15), "0102 1400", "0102 1400"),
        ((2, 0, 5), "0101 2300", "0101 2300"),
        ((2, 2, 10), "0102 0100", "0101 2300"),
    ],
)
def test_base_times(korea, weather, forecast):
    day, hour, minute = korea
    now = datetime(2027, 1, day, hour, minute, tzinfo=feed.KOREA).astimezone(
        timezone.utc
    )
    assert f"{feed.list_weather_bases(now)[0]:%m%d %H%M}" == weather
    assert f"{feed.list_forecast_bases(now)[0]:%m%d %H%M}" == forecast


def test_forecast_separates_issue_time_from_target_time(web):
    records, _ = feed.collect("forecast")
    assert {r["observed_at"] for r in records} == {"2027-01-02T02:00:00Z"}
    assert [r["payload"]["target_at"] for r in records] == [
        "2027-01-02T04:00:00Z",
        "2027-01-02T05:00:00Z",
    ]
    dry, light = (r["payload"] for r in records)
    assert (dry["rain_mm"], light["rain_mm"]) == (0, None)
    assert (light["rain_mm_min"], light["rain_mm_max"]) == (0, 1)
    assert dry["valid_until"] == "2027-01-02T08:00:00Z"
    assert len({r["source_event_id"] for r in records}) == 2


def test_forecast_keeps_only_the_next_twelve_hours():
    items = (
        expected("1200", TMP="1", PCP="강수없음")
        + expected("1300", TMP="1", PCP="강수없음")
        + [
            {**item, "fcstDate": "20270103"}
            for hour in ("0000", "0100")
            for item in expected(hour, TMP="1", PCP="강수없음")
        ]
    )
    assert [r["payload"]["target_at"] for r in feed.parse_forecast(items, NOW)] == [
        "2027-01-02T04:00:00Z",
        "2027-01-02T15:00:00Z",
    ]


@pytest.mark.parametrize(
    "text, amount",
    [
        ("강수없음", (0, 0, 0)),
        ("1mm 미만", (None, 0, 1)),
        ("1.0mm 미만", (None, 0, 1)),
        ("3.0mm", (3, 3, 3)),
        ("30.0~50.0mm", (None, 30, 50)),
        ("30.0mm~50.0mm", (None, 30, 50)),
        ("50.0mm 이상", (None, 50, None)),
        ("30.0~30.0mm", (None, 30, 30)),
        ("50.0~30.0mm", (None, None, None)),
        ("30.0~999.0mm", (None, None, None)),
        ("999.0~30.0mm", (None, None, None)),
        ("900.0~999.0mm", (None, None, None)),
        ("30.0~" + "9" * 400 + "mm", (None, None, None)),
        ("999mm 이상", (None, None, None)),
        ("999mm 미만", (None, None, None)),
        ("-999", (None, None, None)),
        ("999", (None, None, None)),
        (None, (None, None, None)),
        ("점검 중", (None, None, None)),
    ],
)
def test_forecast_rain(text, amount):
    assert feed.parse_rain(text) == amount


@pytest.mark.parametrize("rain", ["50.0~30.0mm", "30.0~999.0mm"])
def test_forecast_with_a_bad_rain_range_keeps_the_temperature(rain):
    [record] = feed.parse_forecast(expected("1300", TMP="-2", PCP=rain), NOW)
    payload = record["payload"]
    assert payload["temperature_c"] == -2
    assert [payload[n] for n in ("rain_mm", "rain_mm_min", "rain_mm_max")] == [None] * 3


# 교통과 지하철 ----------------------------------------------------------------


def test_traffic_is_grouped_by_provider_time(web):
    web["answers"]["newTrafficInfo"] = {
        "body": {
            "items": [
                link("A", "20"),
                link("B", "40"),
                link("C", "0"),
                link("D", "10", "20270102121200"),
                "이상한 줄",
            ]
        }
    }
    records, _ = feed.collect("traffic")
    assert [(r["observed_at"], r["payload"]["links"]) for r in records] == [
        ("2027-01-02T03:12:00Z", {"D": 10}),
        ("2027-01-02T03:15:00Z", {"A": 20, "B": 40}),
    ]
    assert records[1]["payload"]["median_kmh"] == 30
    assert records[1]["payload"]["units"]["median_kmh"] == "km/h"


def test_future_traffic_row_does_not_hide_the_current_one(web):
    web["answers"]["newTrafficInfo"] = {
        "body": {
            "items": [
                link("A", "20", "20270102121900"),
                link("A", "50", "20270102122100"),
                link("B", "50", "20270102122100"),
            ]
        }
    }
    record = only("traffic")
    assert record["observed_at"] == "2027-01-02T03:19:00Z"
    assert record["payload"]["links"] == {"A": 20}


def test_subway_zero_seconds_only_when_arriving(web):
    web["answers"]["realtimeStationArrival"] = subway(
        train("1", "0", "1"), train("2", "0", "99"), train("3", "180", "99")
    )
    records, _ = feed.collect("subway")
    assert [r["payload"]["arrival_seconds"] for r in records] == [0, None, 180]
    assert records[0]["observed_at"] == "2027-01-02T03:19:00Z"
    assert web["requests"][0].url.scheme == "https"


def test_subway_same_row_twice_is_one_record(web):
    web["answers"]["realtimeStationArrival"] = subway(train(), train())
    assert only("subway")


def test_no_train_is_empty_but_bad_key_is_a_failure(web):
    web["answers"]["realtimeStationArrival"] = {"status": 500, "code": "INFO-200"}
    assert feed.collect("subway") == ([], 0)
    web["answers"]["realtimeStationArrival"] = {"status": 500, "code": "INFO-100"}
    with pytest.raises(feed.SourceError, match="INFO-100"):
        feed.collect("subway")


def test_old_and_future_values_are_dropped(web):
    web["answers"]["realtimeStationArrival"] = subway(
        train("1"),
        train("2", at="2027-01-02 12:09:59"),
        train("3", at="2027-01-02 12:20:01"),
        train("4", at="알 수 없음"),
    )
    records, dropped = feed.collect("subway")
    assert [r["payload"]["train_no"] for r in records] == ["1"] and dropped == 2
    web["answers"]["realtimeStationArrival"] = subway(
        train("2", at="2027-01-02 12:09:59")
    )
    with pytest.raises(feed.SourceError, match="유효기간"):
        feed.collect("subway")


# 서울시 도시데이터 ------------------------------------------------------------


def test_city_record_marks_values_without_their_own_time():
    snapshot = city.Snapshot(
        NOW - timedelta(minutes=30),
        41000,
        [(NOW + timedelta(minutes=40), 45000)],
        rain_mm=0.0,
        road_kmh=18.0,
    )
    record = feed.make_city_record(snapshot, NOW)
    payload = record["payload"]
    assert (record["kind"], record["observed_at"]) == ("CITY", "2027-01-02T02:50:00Z")
    assert payload["population"] == 41000 and payload["units"]["population"] == "명"
    assert payload["population_next"] == [
        {"target_at": "2027-01-02T04:00:00Z", "population": 45000}
    ]
    assert payload["unknown_time"]["road_kmh"] == 18
    assert payload["unknown_time"]["subway_board_10m"] is None
    assert payload["valid_until"] == "2027-01-02T04:20:00Z"


def test_city_negative_forecast_is_null_but_zero_stays():
    hours = [NOW + timedelta(hours=n) for n in range(1, 6)]
    snapshot = city.Snapshot(
        NOW, 41000, list(zip(hours, [-999, 0, 45000, -1, None]))
    )
    payload = feed.make_city_record(snapshot, NOW)["payload"]
    found = payload["population_next"]
    assert [row["population"] for row in found] == [None, 0, 45000, None, None]
    assert found[0]["target_at"] == "2027-01-02T04:20:00Z"
    assert payload["population"] == 41000


@pytest.fixture
def save_city(api, monkeypatch):
    """city_snapshots에 한 줄 넣는 함수. 시각은 지금부터의 분이다."""
    from core.db import db

    monkeypatch.delenv("CITY_AREA", raising=False)
    monkeypatch.setattr(feed, "database_url", lambda: db.conninfo)
    api.sql("delete from city_snapshots")

    def save(population, observed, fetched, rain="0.0", road="18.0"):
        api.sql(
            "insert into city_snapshots (area, observed_at, fetched_at, population,"
            " population_next, rain_mm, road_kmh) values ('잠실종합운동장',"
            " now() + %s * interval '1 minute', now() + %s * interval '1 minute', %s,"
            " '[]', %s::numeric, %s::numeric)",
            observed,
            fetched,
            population,
            rain,
            road,
        )

    yield save
    api.sql("delete from city_snapshots")


def test_future_city_row_does_not_hide_the_current_one(save_city):
    save_city(41000, observed=-30, fetched=-2)
    save_city(99000, observed=5, fetched=-1)
    assert only("city")["payload"]["population"] == 41000


def test_city_nan_option_becomes_null_and_keeps_the_population(save_city):
    save_city(41000, observed=-30, fetched=-2, rain="NaN", road="NaN")
    payload = json.loads(json.dumps(only("city"), allow_nan=False))["payload"]
    assert payload["population"] == 41000
    assert payload["unknown_time"]["rain_mm"] is None
    assert payload["unknown_time"]["road_kmh"] is None


@pytest.mark.parametrize("value", [Decimal("NaN"), float("nan"), float("inf")])
def test_city_option_that_is_not_finite_is_null(value):
    record = feed.make_city_record(city.Snapshot(NOW, 41000, [], rain_mm=value), NOW)
    assert record["payload"]["population"] == 41000
    assert record["payload"]["unknown_time"]["rain_mm"] is None


def test_city_reads_the_saved_snapshot_without_calling_seoul(api, monkeypatch):
    from core.db import db

    def call(*_):
        raise AssertionError("서울시를 부르면 안 됨")

    monkeypatch.delenv("CITY_AREA", raising=False)
    monkeypatch.setattr(city, "fetch_snapshot", call)
    monkeypatch.setattr(feed, "database_url", lambda: db.conninfo)
    api.sql("delete from city_snapshots")

    def save(area, population):
        api.sql(
            "insert into city_snapshots (area, observed_at, population,"
            " population_next, rain_mm, subway_board_10m, road_kmh) values"
            " (%s, now() - interval '30 minutes', %s, '[]', 0.0, 525, 18.0)",
            area,
            population,
        )

    try:
        save("광화문·덕수궁", 99000)
        with pytest.raises(feed.SourceError, match="city_snapshots"):
            feed.collect("city")
        save("잠실종합운동장", 41000)
        record = only("city")
        # DB의 numeric이 JSON 숫자로 나가야 한다
        payload = json.loads(json.dumps(record))["payload"]
        assert (payload["area"], payload["population"]) == ("잠실종합운동장", 41000)
        assert payload["unknown_time"] == {
            "rain_mm": 0.0,
            "rain_type": None,
            "subway_board_10m": 525,
            "road_kmh": 18.0,
        }
    finally:
        api.sql("delete from city_snapshots")


def test_city_numbers_from_the_database_become_json_numbers():
    snapshot = city.Snapshot(
        NOW, 41000, [], rain_mm=Decimal("0.0"), road_kmh=Decimal("18.0")
    )
    values = feed.make_city_record(snapshot, NOW)["payload"]["unknown_time"]
    assert (values["rain_mm"], values["road_kmh"]) == (0, 18)
    assert type(values["rain_mm"]) is type(values["road_kmh"]) is float


def test_city_of_another_area_is_refused(no_database, monkeypatch):
    monkeypatch.setenv("CITY_AREA", "광화문·덕수궁")
    with pytest.raises(feed.SourceError, match="CITY_AREA"):
        feed.collect("city")


# 통신 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://apis.data.go.kr/x",
        "http://swopenapi.seoul.go.kr/api/subway/x",
        "http://openapi.seoul.go.kr:8088/x",
        "https://apis.data.go.kr:8443/x",
        "https://openapi.its.go.kr/x",
        "https://apis.data.go.kr.example.com/x",
    ],
)
def test_only_listed_https_hosts(web, url):
    with pytest.raises(feed.SourceError, match="허용하지 않은"):
        feed._fetch(url)
    assert web["requests"] == []


def test_redirect_is_not_followed(web):
    web["answers"]["getUltraSrtNcst"] = httpx.Response(
        302, headers={"location": "http://example.com/"}
    )
    with pytest.raises(feed.SourceError, match="HTTP 302"):
        feed.collect("weather")
    assert len(web["requests"]) == 1


def test_retries_are_limited(web):
    web["answers"]["getUltraSrtNcst"] = [
        httpx.Response(503),
        httpx.ConnectTimeout("x"),
        GOOD["getUltraSrtNcst"],
    ]
    assert only("weather") and web["sleeps"] == [1, 2]
    web["requests"].clear()
    web["answers"]["getUltraSrtNcst"] = httpx.Response(500)
    with pytest.raises(feed.SourceError, match="HTTP 500"):
        feed.collect("weather")
    assert len(web["requests"]) == feed.ATTEMPTS


@pytest.mark.parametrize("header, chunks", [(5, []), (0.1, [0.1, 5]), (0.1, [0.1] * 50)])
def test_time_limit_covers_headers_and_the_whole_body(
    web, monkeypatch, header, chunks
):
    """읽기 하나하나는 TIMEOUT 안이어도 합쳐서 REQUEST_SECONDS를 넘으면 끊는다."""
    finished = []

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            for seconds in chunks:
                await asyncio.sleep(seconds)
                yield b" "
            finished.append(True)

    async def answer(_):
        await asyncio.sleep(header)
        return httpx.Response(200, stream=Slow())

    monkeypatch.setattr(feed, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(feed, "REQUEST_SECONDS", 0.4)
    started = time.monotonic()
    with pytest.raises(feed.RetryableError, match="시간 초과"):
        feed.collect("weather")
    assert finished == [] and len(web["sleeps"]) == feed.ATTEMPTS - 1
    assert time.monotonic() - started < 4


def test_time_limit_covers_slow_dns(web, monkeypatch):
    """가짜 transport는 DNS를 건너뛴다. 진짜 transport로 연결하되 DNS만 멈춰 둔다."""
    release, hosts = threading.Event(), []

    def stuck(host, *_, **__):
        hosts.append(host.decode() if isinstance(host, bytes) else host)
        release.wait(30)
        raise socket.gaierror("시험")

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(socket, "getaddrinfo", stuck)
    monkeypatch.setattr(feed, "transport", None)
    monkeypatch.setattr(feed, "REQUEST_SECONDS", 2)
    monkeypatch.setattr(feed, "ATTEMPTS", 1)
    started = time.monotonic()
    try:
        with pytest.raises(feed.RetryableError, match="시간 초과"):
            feed.collect("weather")
        assert time.monotonic() - started < 10
        assert hosts == ["apis.data.go.kr"]
    finally:
        release.set()


def test_dns_answer_and_error_are_passed_on(monkeypatch):
    async def resolve():
        return await asyncio.get_running_loop().getaddrinfo("example.com", 443)

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: ["주소"])
    assert asyncio.run(resolve(), loop_factory=feed._Loop) == ["주소"]

    def fail(*_):
        raise socket.gaierror("없음")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(socket.gaierror):
        asyncio.run(resolve(), loop_factory=feed._Loop)


def test_client_error_is_not_retried(web):
    web["answers"]["getUltraSrtNcst"] = httpx.Response(401)
    with pytest.raises(feed.SourceError, match="HTTP 401"):
        feed.collect("weather")
    assert len(web["requests"]) == 1 and web["sleeps"] == []


def test_big_answer_is_refused(web, monkeypatch):
    monkeypatch.setattr(feed, "MAX_BYTES", 10)
    with pytest.raises(feed.SourceError, match="너무 큼"):
        feed.collect("weather")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError(f"https://x/{KEY}"),
        httpx.Response(403, text=KEY),
        httpx.Response(200, text=f"<xml>{KEY}</xml>"),
        httpx.Response(200, json={"message": KEY}),
        httpx.Response(200, json=[KEY]),
        httpx.Response(200, json=kma([], KEY)),
        httpx.Response(200, json={"status": 500, "code": KEY}),
    ],
)
@pytest.mark.parametrize("name", ["weather", "forecast", "traffic", "subway"])
def test_failure_never_shows_the_key(web, name, answer, capsys, caplog):
    caplog.set_level("INFO")
    web["answers"] = dict.fromkeys(GOOD, answer)
    assert feed.run_source(name) is False
    captured = capsys.readouterr()
    shown = captured.out + captured.err + caplog.text
    assert "실패" in shown
    assert KEY not in shown and "fake" not in shown and "https://" not in shown


# 실행 ----------------------------------------------------------------------


def lines(text):
    return [json.loads(line) for line in text.splitlines()]


def test_default_run_prints_jsonl_without_a_database(web, no_database, capsys):
    assert feed.main([]) == 0
    captured = capsys.readouterr()
    assert {r["kind"] for r in lines(captured.out)} == {
        "WEATHER",
        "FORECAST",
        "TRAFFIC",
        "SUBWAY",
    }
    assert "fake" not in captured.out + captured.err


def test_one_broken_source_does_not_stop_the_others(
    web, no_database, monkeypatch, tmp_path, capsys
):
    web["answers"]["getUltraSrtNcst"] = httpx.Response(500)
    monkeypatch.delenv("ITS_API_KEY")
    path = tmp_path / "new" / "feed.jsonl"
    assert feed.main(["--output", str(path)]) == 1
    assert {r["kind"] for r in lines(path.read_text(encoding="utf-8"))} == {
        "FORECAST",
        "SUBWAY",
    }
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "weather 실패: HTTP 500" in captured.err
    assert "traffic 건너뜀: ITS_API_KEY가 없음" in captured.err
    assert not any("newTrafficInfo" in r.url.path for r in web["requests"])


def test_missing_key_skips_only_that_source(
    web, no_database, monkeypatch, tmp_path, capsys
):
    monkeypatch.delenv("DATA_GO_API_KEY")
    path = tmp_path / "feed.jsonl"
    args = ["--source", "weather", "--source", "traffic", "--output", str(path)]
    assert feed.main(args) == 0
    assert {r["kind"] for r in lines(path.read_text(encoding="utf-8"))} == {"TRAFFIC"}
    assert "weather 건너뜀: DATA_GO_API_KEY가 없음" in capsys.readouterr().err


def test_store_without_the_store_module_says_why(web, no_database, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "prediction.observations", None)
    assert feed.main(["--store"]) == 1
    assert "prediction.observations" in capsys.readouterr().err
    assert web["requests"] == []


@pytest.fixture
def storage(monkeypatch):
    """D의 append를 흉내 낸다. 트랜잭션이 끝나야 saved에 들어간다."""
    state = {"saved": {}, "error": None, "open": False}

    @contextmanager
    def connect(*_, **__):
        pending = {}
        state["open"] = True
        try:
            yield pending
        finally:
            state["open"] = False
        state["saved"].update(pending)

    def append(conn, record):
        if state["error"]:
            raise state["error"]
        key = record["source"], record["source_event_id"]
        is_new = key not in state["saved"] and key not in conn
        conn[key] = record
        return is_new

    module = ModuleType("prediction.observations")
    module.append = append
    monkeypatch.setitem(sys.modules, "prediction.observations", module)
    monkeypatch.setattr(feed.psycopg, "connect", connect)
    return state


def test_store_saves_once_and_calls_outside_the_transaction(
    web, storage, monkeypatch, capsys
):
    fetch = feed._fetch

    def checked(*args):
        assert not storage["open"]
        return fetch(*args)

    monkeypatch.setattr(feed, "_fetch", checked)
    command = ["--store", "--source", "weather", "--source", "forecast"]
    assert feed.main(command) == 0 and len(storage["saved"]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and "weather 1건, 새로 저장 1건" in captured.err
    assert feed.main(command) == 0 and len(storage["saved"]) == 3
    assert "weather 1건, 새로 저장 0건" in capsys.readouterr().err


@pytest.mark.parametrize(
    "error, text",
    [
        (psycopg.errors.UndefinedTable("x"), "alembic upgrade head"),
        (psycopg.OperationalError("password=secret"), "OperationalError"),
        (ValueError("secret"), "ValueError"),
    ],
)
def test_store_failure_is_reported_without_details(web, storage, error, text, capsys):
    storage["error"] = error
    assert feed.main(["--store", "--source", "weather"]) == 1
    shown = capsys.readouterr().err
    assert text in shown and "secret" not in shown and storage["saved"] == {}


def test_loop_stops_with_zero_on_interrupt(monkeypatch):
    stops = []

    class Thread:
        def __init__(self, target, args, daemon):
            assert target is feed.repeat_source and daemon
            stops.append(args[1])

        def start(self):
            pass

        def join(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(feed.threading, "Thread", Thread)
    assert feed.main(["--loop", "--source", "weather"]) == 0
    assert [stop.is_set() for stop in stops] == [True]


def test_each_source_repeats_on_its_own_interval(monkeypatch):
    class Stop:
        def __init__(self):
            self.waits = []

        def is_set(self):
            return len(self.waits) == 2

        def wait(self, seconds):
            self.waits.append(seconds)

    monkeypatch.setattr(feed, "run_source", lambda *_: False)
    for name, source in feed.SOURCES.items():
        stop = Stop()
        feed.repeat_source(name, stop)
        assert stop.waits == pytest.approx([source.seconds] * 2, abs=1)
