from datetime import datetime, timedelta, timezone

import httpx
import pytest

from prediction import city, live

T = datetime(2026, 12, 28, 2, 20, tzinfo=timezone.utc)  # 한국 11:20
# 2026-12-28에 체험 키로 받은 실제 응답에서 쓰는 부분만 남겼다
REAL = {
    "CITYDATA": {
        "AREA_NM": "광화문·덕수궁",
        "LIVE_PPLTN_STTS": [
            {
                "AREA_PPLTN_MIN": "40000",
                "AREA_PPLTN_MAX": "42000",
                "PPLTN_TIME": "2026-12-28 10:50",
                "FCST_PPLTN": [
                    {
                        "FCST_TIME": "2026-12-28 12:00",
                        "FCST_PPLTN_MIN": "44000",
                        "FCST_PPLTN_MAX": "46000",
                    },
                    {
                        "FCST_TIME": "2026-12-28 13:00",
                        "FCST_PPLTN_MIN": "48000",
                        "FCST_PPLTN_MAX": "50000",
                    },
                ],
            }
        ],
        "ROAD_TRAFFIC_STTS": {"AVG_ROAD_DATA": {"ROAD_TRAFFIC_SPD": 18}},
        "LIVE_SUB_PPLTN": {
            "SUB_10WTHN_GTON_PPLTN_MIN": "500",
            "SUB_10WTHN_GTON_PPLTN_MAX": "550",
        },
        "WEATHER_STTS": [{"PRECIPITATION": "-", "PRECPT_TYPE": "없음"}],
    }
}


def test_reads_the_real_answer():
    s = city.parse_snapshot(REAL)
    assert (s.population, s.observed_at) == (41000, T - timedelta(minutes=30))
    assert (s.rain_mm, s.rain_type, s.subway_board_10m, s.road_kmh) == (
        0,
        "없음",
        525,
        18,
    )
    assert s.population_next[0] == (T + timedelta(minutes=40), 45000)
    rainy = {
        "CITYDATA": {
            **REAL["CITYDATA"],
            "WEATHER_STTS": [{"PRECIPITATION": "2.5", "PRECPT_TYPE": "비"}],
            "LIVE_SUB_PPLTN": None,
            "ROAD_TRAFFIC_STTS": [],
        }
    }
    s = city.parse_snapshot(rainy)
    # 빠진 값은 0이 아니라 비운다
    assert (s.rain_mm, s.subway_board_10m, s.road_kmh) == (
        2.5,
        None,
        None,
    )


def test_population_ratio():
    s = city.parse_snapshot(REAL)
    assert city.calculate_population_ratio(s, T, 10) == pytest.approx(
        (41000 + 4000 * 40 / 70) / (41000 + 4000 * 30 / 70)
    )
    # 전망 밖
    assert city.calculate_population_ratio(s, T + timedelta(hours=5), 10) == 1
    jump = city.Snapshot(T, 100, [(T + timedelta(minutes=10), 10000)])
    # 전망이 튀어도 두 배까지만
    assert city.calculate_population_ratio(jump, T, 10) == 2


@pytest.fixture
def seoul(api, monkeypatch):
    monkeypatch.setenv("SEOUL_API_KEY", "secret-key")
    api.sql("delete from city_snapshots")
    now = api.sql("select now()")[0][0]
    people = {
        **REAL["CITYDATA"]["LIVE_PPLTN_STTS"][0],
        "PPLTN_TIME": (
            f"{now.astimezone(city.KOREA) - timedelta(minutes=30):%Y-%m-%d %H:%M}"
        ),
    }
    state = {
        "answer": httpx.Response(
            200, json={"CITYDATA": {**REAL["CITYDATA"], "LIVE_PPLTN_STTS": [people]}}
        ),
        "urls": [],
    }

    def answer(request):
        state["urls"].append(str(request.url))
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(city, "transport", httpx.MockTransport(answer))
    yield state
    api.sql("delete from city_snapshots")


def test_collects_every_five_minutes(api, seoul):
    now = api.sql("select now()")[0][0]
    assert city.collect_snapshot(api.conn).population == 41000
    assert city.collect_snapshot(api.conn) is None and len(seoul["urls"]) == 1
    assert city.get_latest_snapshot(api.conn, now).population == 41000
    # 오래된 값은 쓰지 않는다
    assert city.get_latest_snapshot(api.conn, now + timedelta(minutes=21)) is None
    api.sql("update city_snapshots set fetched_at = fetched_at - interval '5 minutes'")
    assert city.collect_snapshot(api.conn) and api.sql(
        "select count(*) from city_snapshots"
    ) == [(2,)]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(
            200,
            json={
                "RESULT": {
                    "RESULT.CODE": "INFO-100",
                    "RESULT.MESSAGE": "인증키가 유효하지 않습니다.",
                }
            },
        ),
        httpx.Response(500),
        httpx.Response(200, text="<xml/>"),
        httpx.ConnectTimeout("http://x/secret-key/json"),
    ],
)
def test_failure_never_shows_the_key(api, seoul, answer, capsys):
    import worker_predict

    seoul["answer"] = answer
    worker_predict.collect_city(api.conn)
    out = capsys.readouterr().out
    assert "경고: 서울시" in out and "secret-key" not in out
    assert api.sql("select count(*) from city_snapshots") == [(0,)]


def test_no_key_does_not_call(api, seoul, monkeypatch):
    monkeypatch.delenv("SEOUL_API_KEY")
    assert city.collect_snapshot(api.conn) is None and seoul["urls"] == []


def _row(waiting, new, boarded, capacity):
    given = {
        "zone_id": "A",
        "waiting_people": waiting,
        "new_people": new,
        "boarded_people": boarded,
        "canceled_people": 0,
        "expired_people": 0,
    }

    def item(h):
        return {
            "horizon_min": h,
            "capacity_people_per_min": capacity,
            "waiting_people": waiting,
            "wait_seconds": None,
            "remaining_capacity_people": None,
            "congestion_level": None,
        }

    return given, {
        "model_version": "BASELINE-01",
        "forecast_id": "BASELINE-01-x",
        "forecasts": [item(5), item(10)],
    }


def test_queue_moves_with_people_in_and_out():
    given, row = _row(waiting=20, new=6, boarded=2, capacity=2)
    live.apply_flow(row, given, [given] * 4, T, None)
    assert [
        (f["new_request_people"], f["waiting_people"], f["wait_seconds"])
        for f in row["forecasts"]
    ] == [(30, 30, 900), (60, 40, 1200)]
    assert (row["model_version"], row["forecast_id"]) == ("LIVE-01", "LIVE-01-x")

    given, row = _row(waiting=5, new=0, boarded=3, capacity=3)
    live.apply_flow(row, given, [given] * 4, T, None)
    # 음수가 되지 않는다
    assert [f["waiting_people"] for f in row["forecasts"]] == [
        0,
        0,
    ]

    given, row = _row(waiting=20, new=6, boarded=2, capacity=2)
    live.apply_flow(
        row,
        given,
        [given] * 4,
        T,
        city.Snapshot(T, 100, [(T + timedelta(minutes=10), 200)]),
    )
    first, second = (f["new_request_people"] for f in row["forecasts"])
    # 30 × 1.25, 30 × 1.75
    assert (first, second) == (38, 38 + 53) and row["model_version"] == "LIVE-01+CITY"


def test_unknown_capacity_keeps_the_waiting():
    given, row = _row(waiting=3, new=1, boarded=0, capacity=None)
    live.apply_flow(row, given, [given] * 4, T, None)
    assert [
        (f["new_request_people"], f["waiting_people"], f["wait_seconds"])
        for f in row["forecasts"]
    ] == [(5, 3, None), (10, 3, None)]
