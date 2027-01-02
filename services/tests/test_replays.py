import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from core.db import db
from test_drivers import operator  # noqa: F401

PATH = "/admin/event-sessions/replays"
VENUE = "venue_replay"
STORY = datetime(2024, 8, 3, 11, 45, tzinfo=timezone.utc)


def at(text):
    return datetime.fromisoformat(text)


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture
def admin(api, operator):  # noqa: F811
    api.sql("insert into event_venues (event_venue_id, name) values (%s, '잠실') on conflict do nothing", VENUE)
    api.sql("insert into zones (zone_id, event_venue_id, name, location, status) values"
            " ('zone_jamsil_east', %s, '동문', 'SRID=4326;POINT(127.07684 37.5154)', 'OPEN'),"
            " ('zone_jamsil_station', %s, '종합운동장역 1번 출구', 'SRID=4326;POINT(127.07472 37.51092)', 'OPEN') on conflict do nothing", VENUE, VENUE)
    yield operator("ADMIN")["access_token"]
    api.sql("update event_replays set ended_at = clock_timestamp() where event_venue_id = %s and ended_at is null", VENUE)


def body(**changed):
    return {"scenario_id": "jamsil-2024-08-03", "event_venue_id": VENUE, "started_at": now().isoformat(),
            "extra_taxi_count": 29, **changed}


def forecast(api, token):
    return api("GET", "/admin/egress-forecasts", token, params={"event_venue_id": VENUE})


def test_replay_moves_past_events_to_now(api, admin):
    # 예측은 지금이 든 10분 구간의 처음부터 60분을 센다. 시작을 구간 처음에 맞춰야 언제 돌려도 같은 60분을 본다
    start = now()
    start = start.replace(minute=start.minute // 10 * 10, second=0)
    made = api("POST", PATH, admin, 201, json=body(started_at=start.isoformat()))
    assert (made["status"], made["extra_taxi_count"], at(made["story_started_at"]), at(made["started_at"])) == (
        "RUNNING", 29, STORY, start)
    ends = {s["name"]: at(s["expected_end_at"]) - start for s in made["sessions"]}
    assert ends == {"팬미팅": timedelta(minutes=10), "콘서트": timedelta(minutes=15), "야구": timedelta(minutes=40)}
    found = forecast(api, admin)
    assert found["is_replay"] and [s["name"] for s in found["sessions"]] == ["팬미팅", "콘서트", "야구"]
    assert {s["event_session_id"] for s in found["sessions"]} == {s["event_session_id"] for s in made["sessions"]}
    assert sorted(z["pickup_zone_id"] for z in found["zones"]) == ["zone_jamsil_east", "zone_jamsil_station"]
    for n in range(6):
        assert sum(z["buckets"][n]["taxi_people"] for z in found["zones"]) == sum(s["buckets"][n]["taxi_people"] for s in found["sessions"])
    assert sum(b["leaving_people"] for s in found["sessions"] for b in s["buckets"]) > 20000


def test_moving_the_clock_moves_events_and_forecast(api, admin):
    made = api("POST", PATH, admin, 201, json=body())
    moved = api("PUT", f"{PATH}/{made['replay_id']}/clock", admin, json={"story_at": "2024-08-03T12:01:00Z"})
    left = {s["name"]: at(s["expected_end_at"]) - now() for s in moved["sessions"]}
    assert abs(left["야구"] - timedelta(minutes=24)) < timedelta(seconds=5)
    assert abs(left["팬미팅"] + timedelta(minutes=6)) < timedelta(seconds=5)
    reasons = {s["name"]: s["reasons"] for s in forecast(api, admin)["sessions"]}
    assert reasons["팬미팅"] == ["행사가 끝남"] and "약 24분 뒤 종료 예상" in reasons["야구"]


def test_new_replay_ends_the_one_before(api, admin):
    first, second = (api("POST", PATH, admin, 201, json=body())["replay_id"] for _ in range(2))
    clock = {"story_at": "2024-08-03T12:01:00Z"}
    api("PUT", f"{PATH}/{first}/clock", admin, 409, "REPLAY_ENDED", json=clock)
    ended = api("POST", f"{PATH}/{second}/end", admin)
    assert ended["status"] == "ENDED" and api("POST", f"{PATH}/{second}/end", admin) == ended
    assert forecast(api, admin) | {"computed_at": None} == {"computed_at": None, "is_replay": False, "sessions": [], "zones": []}


def test_wrong_requests_change_nothing(api, admin, operator):  # noqa: F811
    running = api("POST", PATH, admin, 201, json=body())["replay_id"]
    api.sql("insert into event_venues (event_venue_id, name) values ('venue_no_zone', '없음') on conflict do nothing")
    api("POST", PATH, admin, 404, "SCENARIO_NOT_FOUND", json=body(scenario_id="none"))
    api("POST", PATH, admin, 404, "EVENT_VENUE_NOT_FOUND", json=body(event_venue_id="none"))
    api("POST", PATH, admin, 409, "PICKUP_ZONES_NOT_READY", json=body(event_venue_id="venue_no_zone"))
    api("POST", PATH, admin, 400, "INVALID_REQUEST", json=body(started_at="9999-12-31T23:59:59Z"))
    api("PUT", f"{PATH}/{running}/clock", admin, 400, "INVALID_REQUEST", json={"story_at": "2020-01-01T00:00:00Z"})
    api("PUT", f"{PATH}/none/clock", admin, 404, "REPLAY_NOT_FOUND", json={"story_at": "2024-08-03T12:01:00Z"})
    support = operator("CUSTOMER_SUPPORT")["access_token"]
    api("POST", PATH, support, 403, "PERMISSION_DENIED", json=body())
    assert api.sql("select replay_id from event_replays where event_venue_id = %s and ended_at is null", VENUE) == [(running,)]


def test_accuracy_leaves_out_replays(api, admin):
    def samples():
        items = api("GET", "/admin/forecasts/accuracy", admin)["items"]
        return sum(i["sample_count"] for i in items if i["model_ver"] == "재생-시험")

    api.sql("delete from event_sessions where event_venue_id = %s", VENUE)
    api.sql("delete from event_replays where event_venue_id = %s", VENUE)
    first = now().replace(second=0) - timedelta(minutes=6)
    for bucket in (first, first + timedelta(minutes=5)):
        api.sql("insert into zone_metrics (zone_id, bucket_at, waiting, inbound, occupied_bays, boarded) values ('zone_jamsil_east', %s, 5, 0, 0, 0)", bucket)
    api.sql("insert into forecasts (zone_id, as_of, horizon_min, model_ver, waiting_est, wait_min, capacity_left_est)"
            " values ('zone_jamsil_east', %s, 5, '재생-시험', 5, 0, 0)", first)
    assert samples() == 1
    api("POST", PATH, admin, 201, json=body())
    api.sql("update event_replays set created_at = %s where event_venue_id = %s", first + timedelta(minutes=3), VENUE)
    assert samples() == 0


def test_forecast_waits_for_a_replay_being_replaced(api, admin):
    old = api("POST", PATH, admin, 201, json=body())["replay_id"]
    with ThreadPoolExecutor(1) as pool:
        with psycopg.connect(db.conninfo) as conn:
            conn.execute("select 1 from event_venues where event_venue_id = %s for no key update", (VENUE,))
            conn.execute("update event_replays set ended_at = clock_timestamp() where replay_id = %s", (old,))
            conn.execute("insert into event_replays (scenario_id, event_venue_id, story_started_at, started_at)"
                         " select scenario_id, event_venue_id, story_started_at, started_at from event_replays where replay_id = %s", (old,))
            found = pool.submit(forecast, api, admin)
            time.sleep(0.5)
            assert not found.done()
        assert found.result(5)["is_replay"]
