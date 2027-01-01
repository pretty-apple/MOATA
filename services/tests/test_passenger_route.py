import asyncio
import json
import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
import redis.asyncio
from test_boarding import make_shift
from test_boarding import person as new_person
from test_trip_estimates import give_quote
from test_trips import alight, boarded, interrupt, make_solo, make_trip, riding, snapshot

from core.db import db
from core.http import utc_z
from navigation.schemas import Coordinate, Leg, RouteOut

_numbers = count(810000)
OK, ENDED, NOT_YET = "운행 경로 조회를 완료했습니다.", "하차 후에는 운행 경로를 볼 수 없습니다.", "운행 중에만 경로를 볼 수 있습니다."
LINE = [(37.51, 127.06), (37.5, 127.03)]


@pytest.fixture(autouse=True)
def separate_accounts(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", _numbers)


class Navigation:
    def __init__(self):
        self.asked, self.status, self.during, self.seconds = [], "OK", None, 0
        self.lock = threading.Lock()

    async def __call__(self, body, now=None):
        with self.lock:
            self.asked.append(body)
        if self.during:
            await asyncio.to_thread(self.during)
        await asyncio.sleep(self.seconds)
        if self.status != "OK":
            return RouteOut(status=self.status)
        points = [body.origin, *body.waypoints, body.destination]
        legs = [Leg(from_=a.point_id, to=b.point_id, distance_meters=1000, duration_seconds=300) for a, b in zip(points, points[1:])]
        return RouteOut(status="OK", distance_meters=1000 * len(legs), duration_seconds=300 * len(legs), legs=legs,
                        polyline=[Coordinate(lat=lat, lng=lng) for lat, lng in LINE])


@pytest.fixture
def nav(monkeypatch):
    fake = Navigation()
    monkeypatch.setattr("navigation.service.calculate_route", fake)
    monkeypatch.setattr("navigation.service.calculate_tracked_route", fake)
    return fake


def ago(seconds):
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def locate(api, x, at=None, lat=37.51, lng=127.06):
    api.sql("insert into dispatch_presence (shift_id, recorded_at, seq, received_at, position, phase) values (%s, %s, 1, now(),"
            " st_setsrid(st_makepoint(%s, %s), 4326)::geography, 'NEARBY') on conflict (shift_id) do update"
            " set recorded_at = excluded.recorded_at, position = excluded.position, seq = dispatch_presence.seq + 1",
            x.driver.shift, at or ago(1), lng, lat)


def spread(api, x):
    for n, stop in x.stops.items():
        api.sql("update trip_stops set location = st_setsrid(st_makepoint(%s, %s), 4326)::geography where stop_id = %s", 127 + n / 100, 37 + n / 100, stop)


def on_the_way(api, *parties, at=None):
    x = riding(api, *parties)
    spread(api, x)
    set_boarded(api, x, ago(600))
    locate(api, x, at)
    return x


def set_boarded(api, x, at, people=None):
    api.sql("update trip_passengers set boarded_at = %s where ride_id = any(%s)", at, [p.ride for p in people or x.people])


def look(api, x, who, status=200, error=None):
    return api("GET", f"/customer/trips/{x.id}/route", who.token, status, error)


def refusal(api, x, token):
    res = api.client.get(f"/api/v1/customer/trips/{x if isinstance(x, str) else x.id}/route", headers={"Authorization": f"Bearer {token}"})
    body = res.json()
    assert body["data"] is None and "lat" not in res.text and "하차 2" not in res.text
    return res.status_code, body["error"], body["message"]


def look_together(api, x, people):
    with ThreadPoolExecutor(len(people)) as pool:
        return list(pool.map(lambda who: look(api, x, who), people))


def assert_no_route(data):
    assert data["polyline"] == [] and data["next_stop"]["arrive_at"] is None and all(s["arrive_at"] is None for s in data["stops"])
    assert (data["my_dropoff"]["remaining_distance_meters"], data["my_dropoff"]["remaining_seconds"]) == (None, None)


def saved_keys(redis_, x):
    return sorted(redis_.scan_iter(f"trip-route:{x.id}:*"))


def seconds_between(a, b):
    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()


def test_only_a_passenger_who_is_riding_can_look(api, nav):
    x = make_trip(api, [2], [2])
    a = x.people[0]
    path = f"/customer/trips/{x.id}/route"
    api("GET", path, None, 401, "UNAUTHORIZED")
    api("GET", path, x.driver.token, 401, "UNAUTHORIZED")
    api("GET", path, make_shift(api).token, 401, "UNAUTHORIZED")
    assert refusal(api, "trip_x", a.token) == (404, "TRIP_NOT_FOUND", "운행을 찾을 수 없습니다.")
    assert refusal(api, x, new_person(api, "customer").token) == (403, "NOT_TRIP_PASSENGER", "본인이 이용한 운행만 볼 수 있습니다.")
    assert refusal(api, x, a.token) == (409, "INVALID_TRIP_STATUS", NOT_YET)
    x = boarded(api, [2])
    locate(api, x)
    assert refusal(api, x, x.people[0].token) == (409, "INVALID_TRIP_STATUS", NOT_YET)
    assert nav.asked == []


@pytest.mark.parametrize("status, answer", [
    ("WAITING", (409, "INVALID_TRIP_STATUS", NOT_YET)), ("RECHECK", (409, "INVALID_TRIP_STATUS", NOT_YET)),
    ("NO_SHOW", (403, "TRIP_ACCESS_ENDED", ENDED)), ("ALIGHTED", (403, "TRIP_ACCESS_ENDED", ENDED))])
def test_my_own_status_decides(api, nav, status, answer):
    x = on_the_way(api, [2, 2])
    api.sql("update trip_passengers set status = %s where ride_id = %s", status, x.people[0].ride)
    assert refusal(api, x, x.people[0].token) == answer
    look(api, x, x.people[1])


@pytest.mark.parametrize("status", ["COMPLETED", "CANCELED", "INTERRUPTED"])
def test_finished_trip_is_closed(api, nav, status):
    x = on_the_way(api, [2])
    api.sql("update trips set status = %s, ended_at = now() where trip_id = %s", status, x.id)
    assert refusal(api, x, x.people[0].token) == (403, "TRIP_ACCESS_ENDED", ENDED)
    assert nav.asked == []


def test_a_party_that_left_is_closed(api, nav):
    x = on_the_way(api, [2], [3])
    api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.calls[0].party)
    assert refusal(api, x, x.people[0].token) == (403, "TRIP_ACCESS_ENDED", ENDED)
    assert [s["sequence"] for s in look(api, x, x.people[1])["stops"]] == [3]


def test_unknown_dropoff_is_not_guessed(api, nav):
    x = on_the_way(api, [2], [3])
    for stop in (None, x.stops[1]):
        api.sql("update trip_passengers set dropoff_stop_id = %s where ride_id = %s", stop, x.people[0].ride)
        assert refusal(api, x, x.people[0].token) == (409, "INVALID_TRIP_STATUS", "내 하차지를 확인할 수 없습니다.")
    assert nav.asked == []


def test_route_ends_at_my_stop_and_hides_others(api, nav):
    x = on_the_way(api, [2], [3, 4], [5])
    ours, me = x.calls[1].people
    before = snapshot(api, x)
    at = api.sql("select recorded_at from dispatch_presence where shift_id = %s", x.driver.shift)[0][0]
    res = api.client.get(f"/api/v1/customer/trips/{x.id}/route", headers={"Authorization": f"Bearer {me.token}"})
    data = res.json()["data"]
    assert (res.status_code, res.json()["message"]) == (200, OK)
    times = [s["arrive_at"] for s in data["stops"]]
    assert data == {
        "trip_id": x.id, "trip_status": "IN_PROGRESS", "vehicle_location": {"lat": 37.51, "lng": 127.06, "recorded_at": utc_z(at)},
        "next_stop": {"sequence": 2, "owner": "OTHER", "name": None, "arrive_at": times[0]},
        "stops": [{"sequence": 2, "owner": "OTHER", "name": None, "lat": None, "lng": None, "status": "PLANNED", "arrive_at": times[0]},
                  {"sequence": 3, "owner": "PARTY", "name": "하차 3", "lat": 37.03, "lng": 127.03, "status": "PLANNED", "arrive_at": times[1]},
                  {"sequence": 4, "owner": "ME", "name": "하차 4", "lat": 37.04, "lng": 127.04, "status": "PLANNED", "arrive_at": times[2]}],
        "my_dropoff": {"sequence": 4, "remaining_distance_meters": 3000, "remaining_seconds": data["my_dropoff"]["remaining_seconds"]},
        "polyline": [{"lat": lat, "lng": lng} for lat, lng in LINE], "my_provisional_fare_krw": None}
    assert 895 <= data["my_dropoff"]["remaining_seconds"] <= 900
    assert [seconds_between(a, b) for a, b in zip(times, times[1:])] == [300, 300]
    for hidden in ("하차 2", "하차 5", "37.02", "37.05", x.stops[2], x.stops[5], x.calls[0].id, x.people[0].participant, x.people[3].participant):
        assert hidden not in res.text
    [body] = nav.asked
    assert [p.point_id for p in body.waypoints] == [x.stops[2], x.stops[3]] and body.destination.point_id == x.stops[4]
    assert (body.origin.lat, body.origin.lng, body.origin.heading_degrees) == (37.51, 127.06, None)
    assert [s["owner"] for s in look(api, x, ours)["stops"]] == ["OTHER", "ME"]
    assert snapshot(api, x) == before


def test_solo_fare_is_the_saved_estimate(api, nav):
    x = on_the_way(api, [2])
    api.sql("update calls set mode = 'SOLO' where call_id = %s", x.calls[0].id)
    assert look(api, x, x.people[0])["my_provisional_fare_krw"] is None
    api.sql("update calls set fare_est = 15500 where call_id = %s", x.calls[0].id)
    assert look(api, x, x.people[0])["my_provisional_fare_krw"] == 15500


def test_everyone_sees_only_their_own_fare(api, nav):
    x = on_the_way(api, [2, 2], [3])
    api.sql("update calls set fare_est = 99900 where call_id = %s", x.calls[0].id)
    give_quote(api, x, (4100, 5200), (7300,))
    assert [look(api, x, who)["my_provisional_fare_krw"] for who in x.people] == [4100, 5200, 7300]


def test_later_stop_of_my_party_is_hidden(api, nav):
    x = on_the_way(api, [2, 3])
    data = look(api, x, x.people[0])
    assert [(s["sequence"], s["owner"]) for s in data["stops"]] == [(2, "ME")] and "하차 3" not in json.dumps(data, ensure_ascii=False)


def test_shared_stop_is_mine_first(api, nav):
    x = on_the_way(api, [2, 3], [2, 3])
    me = x.people[1]
    assert [(s["owner"], s["name"]) for s in look(api, x, me)["stops"]] == [("PARTY", "하차 2"), ("ME", "하차 3")]


def test_heading_is_used_when_known(api, nav, redis_):
    from dispatch.presence import _ordered, cache_key
    x = on_the_way(api, [2])
    seq, at = api.sql("select seq, recorded_at from dispatch_presence where shift_id = %s", x.driver.shift)[0]
    cached = dict(zip(("seq", "at"), _ordered(seq, at)))
    redis_.hset(cache_key(x.driver.shift), mapping={**cached, "heading_degrees": "90"})
    redis_.expire(cache_key(x.driver.shift), 60)
    look(api, x, x.people[0])
    assert nav.asked[0].origin.heading_degrees == 90


def test_passed_stop_disappears_and_route_is_new(api, nav):
    x = on_the_way(api, [2], [3])
    first, me = x.people
    assert len(look(api, x, me)["stops"]) == 2
    alight(api, x, [first], 2, 9000)
    data = look(api, x, me)
    assert [s["sequence"] for s in data["stops"]] == [3] and data["my_dropoff"]["remaining_distance_meters"] == 1000
    assert len(nav.asked) == 2 and nav.asked[1].waypoints == []


@pytest.mark.parametrize("is_saved", [False, True])
def test_alighting_meanwhile_closes_the_answer(api, nav, monkeypatch, is_saved):
    from trips import passenger_route
    x = on_the_way(api, [2, 2])
    me, other = x.people

    def leave():
        alight(api, x, [me], 2, 9000)
    if is_saved:
        look(api, x, other)
        find = passenger_route._find_route

        async def found(view):
            route = await find(view)
            assert route
            await asyncio.to_thread(leave)
            return route
        monkeypatch.setattr(passenger_route, "_find_route", found)
    else:
        nav.during = leave
    assert refusal(api, x, me.token) == (403, "TRIP_ACCESS_ENDED", ENDED)
    assert len(nav.asked) == 1


def test_interruption_meanwhile_closes_the_answer(api, nav):
    x = on_the_way(api, [2])
    nav.during = lambda: interrupt(api, x, 9000)
    assert refusal(api, x, x.people[0].token) == (403, "TRIP_ACCESS_ENDED", ENDED)


def test_changed_stops_drop_the_old_route(api, nav):
    x = on_the_way(api, [2], [3])
    first, me = x.people
    nav.during = lambda: alight(api, x, [first], 2, 9000)
    data = look(api, x, me)
    assert [s["sequence"] for s in data["stops"]] == [3] and data["vehicle_location"]
    assert_no_route(data)


def move_stop(api, x, n):
    api.sql("update trip_stops set location = st_setsrid(st_makepoint(127.5, 37.5), 4326)::geography where stop_id = %s", x.stops[n])


@pytest.mark.parametrize("moved", [2, 3])
def test_moved_stop_drops_the_old_route(api, nav, moved):
    x = on_the_way(api, [2], [3])
    me = x.people[1]
    nav.during = lambda: move_stop(api, x, moved)
    data = look(api, x, me)
    assert (data["stops"][1]["lat"] == 37.5) == (moved == 3) and data["vehicle_location"]
    assert_no_route(data)
    nav.during = None
    assert look(api, x, me)["polyline"] and len(nav.asked) == 2
    assert (nav.asked[1].waypoints[0] if moved == 2 else nav.asked[1].destination).lat == 37.5


@pytest.mark.parametrize("change", [
    "delete from dispatch_presence where shift_id = %s",
    "update dispatch_presence set recorded_at = now() - interval '61 seconds' where shift_id = %s"])
def test_position_lost_meanwhile_drops_the_route(api, nav, change):
    x = on_the_way(api, [2])
    nav.during = lambda: api.sql(change, x.driver.shift)
    data = look(api, x, x.people[0])
    assert (data["vehicle_location"] is None) == change.startswith("delete")
    assert_no_route(data)


def test_owner_is_read_again(api, nav):
    x = on_the_way(api, [2, 3], [2])
    ours, me, _ = x.people

    def leave():
        api.sql("update trip_passengers set status = 'ALIGHTED', alighted_at = now() where ride_id = %s", ours.ride)
        locate(api, x, lat=37.52)
    nav.during = leave
    data = look(api, x, me)
    assert (data["stops"][0]["owner"], data["stops"][0]["name"], data["stops"][0]["lat"], data["stops"][0]["lng"]) == ("OTHER", None, None, None)
    assert data["next_stop"]["name"] is None and "하차 2" not in json.dumps(data, ensure_ascii=False)
    assert data["polyline"] and data["vehicle_location"]["lat"] == 37.52


def test_no_position_yet(api, nav):
    x = riding(api, [2])
    data = look(api, x, x.people[0])
    assert data["vehicle_location"] is None and data["stops"][0]["name"] == "하차 2"
    assert_no_route(data)
    locate(api, x, ago(30))
    set_boarded(api, x, ago(29))
    assert look(api, x, x.people[0])["vehicle_location"] is None
    assert nav.asked == []


def test_saved_route_from_before_i_boarded_is_not_used(api, nav):
    x = on_the_way(api, [2], [2], at=ago(20))
    early, late = x.people
    look(api, x, early)
    set_boarded(api, x, ago(10), [late])
    data = look(api, x, late)
    assert data["vehicle_location"] is None
    assert_no_route(data)
    locate(api, x, ago(1))
    assert look(api, x, late)["polyline"]
    assert len(nav.asked) == 2


def test_old_position_is_shown_but_not_used(api, nav, redis_):
    x = on_the_way(api, [2], at=ago(61))
    at = api.sql("select recorded_at from dispatch_presence where shift_id = %s", x.driver.shift)[0][0]
    data = look(api, x, x.people[0])
    assert data["vehicle_location"]["recorded_at"] == utc_z(at)
    assert_no_route(data)
    assert nav.asked == [] and saved_keys(redis_, x) == []


def test_saved_route_from_an_old_position_is_not_used(api, nav, redis_):
    x = on_the_way(api, [2])
    look(api, x, x.people[0])
    [key] = saved_keys(redis_, x)
    saved = json.loads(redis_.get(key))
    redis_.set(key, json.dumps({**saved, "origin_at": ago(61).isoformat()}), ex=15)
    assert look(api, x, x.people[0])["polyline"]
    assert len(nav.asked) == 2


@pytest.mark.parametrize("status", ["NO_ROUTE", "TIMEOUT", "ERROR"])
def test_failed_calculation_is_not_an_error(api, nav, redis_, status):
    x = on_the_way(api, [2], [3])
    nav.status = status
    data = look(api, x, x.people[1])
    assert data["vehicle_location"] and [s["sequence"] for s in data["stops"]] == [2, 3]
    assert_no_route(data)
    assert saved_keys(redis_, x) == []


def test_result_is_shared_for_15_seconds(api, nav, redis_):
    x = on_the_way(api, [2, 3], [3])
    ours, me, other = x.people
    first = look(api, x, me)
    [key] = saved_keys(redis_, x)
    assert 0 < redis_.ttl(key) <= 15
    text = redis_.get(key)
    for secret in ("하차", "ME", "PARTY", "OTHER", me.participant, me.id, other.id):
        assert secret not in text
    time.sleep(1.1)
    again, theirs = look(api, x, me), look(api, x, other)
    assert len(nav.asked) == 1
    assert [s["owner"] for s in first["stops"]] == ["PARTY", "ME"] and [s["owner"] for s in theirs["stops"]] == ["OTHER", "ME"]
    assert theirs["stops"][0]["name"] is None
    assert [s["arrive_at"] for s in first["stops"]] == [s["arrive_at"] for s in again["stops"]] == [s["arrive_at"] for s in theirs["stops"]]
    assert again["my_dropoff"]["remaining_seconds"] < first["my_dropoff"]["remaining_seconds"]


def test_remaining_time_is_never_negative(api, nav, redis_):
    x = on_the_way(api, [2])
    look(api, x, x.people[0])
    [key] = saved_keys(redis_, x)
    saved = json.loads(redis_.get(key))
    saved["legs"][0]["seconds"] = 0
    redis_.set(key, json.dumps(saved), ex=15)
    assert look(api, x, x.people[0])["my_dropoff"]["remaining_seconds"] == 0


@pytest.mark.parametrize("status", ["OK", "NO_ROUTE"])
def test_together_only_one_calculates(api, nav, redis_, status):
    x = on_the_way(api, [2, 2], [2, 2])
    nav.status, nav.seconds = status, 1
    started = time.monotonic()
    answers = look_together(api, x, x.people)
    assert len(nav.asked) == 1 and time.monotonic() - started < 2.5
    assert all(bool(data["polyline"]) == (status == "OK") for data in answers)
    assert all(data["stops"][0]["owner"] == "ME" for data in answers)
    assert not [k for k in saved_keys(redis_, x) if k.endswith(":lock")]


def with_a_route_from_before(api, x, late):
    look(api, x, x.people[0])
    set_boarded(api, x, ago(10), late)
    locate(api, x)


@pytest.mark.parametrize("status", ["OK", "NO_ROUTE"])
def test_unusable_saved_route_is_replaced_once(api, nav, status):
    x = on_the_way(api, [2, 2, 2], at=ago(20))
    late = x.people[1:]
    with_a_route_from_before(api, x, late)
    nav.status, nav.seconds = status, 1
    assert [bool(data["polyline"]) for data in look_together(api, x, late)] == [status == "OK"] * 2
    assert len(nav.asked) == 2


@pytest.mark.parametrize("status", ["OK", "NO_ROUTE"])
def test_broken_value_is_replaced_once(api, nav, redis_, status):
    x = on_the_way(api, [2, 2, 2])
    redis_.set(f"trip-route:{x.id}:{x.stops[2]}", "{", ex=15)
    nav.status, nav.seconds = status, 1
    assert [bool(data["polyline"]) for data in look_together(api, x, x.people)] == [status == "OK"] * 3
    assert len(nav.asked) == 1


def test_waiting_for_an_unusable_route_calculates_once(api, nav, redis_):
    x = on_the_way(api, [2, 2, 2], at=ago(20))
    late = x.people[1:]
    with_a_route_from_before(api, x, late)
    [key] = saved_keys(redis_, x)
    text = redis_.get(key)
    redis_.delete(key)
    redis_.set(f"{key}:lock", "someone", ex=30)
    nav.seconds = 0.5
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(look_together, api, x, late)
        time.sleep(0.5)
        redis_.set(key, text, ex=15)
        redis_.delete(f"{key}:lock")
        assert all(data["polyline"] for data in waiting.result())
    assert len(nav.asked) == 2


def test_waiting_ends_after_3_seconds(api, nav, redis_):
    x = on_the_way(api, [2])
    key = f"trip-route:{x.id}:{x.stops[2]}"
    redis_.set(f"{key}:lock", "someone", ex=30)
    started = time.monotonic()
    data = look(api, x, x.people[0])
    assert 2.9 <= time.monotonic() - started < 4
    assert_no_route(data)
    assert nav.asked == [] and redis_.get(f"{key}:lock") == "someone"


def test_a_lock_expires_and_only_its_owner_removes_it(api, nav, redis_):
    x = on_the_way(api, [2])
    lock = f"trip-route:{x.id}:{x.stops[2]}:lock"
    seen = []

    def replaced():
        seen.append(redis_.pttl(lock))
        redis_.set(lock, "next", ex=30)
        redis_.set(lock.removesuffix(":lock"), "newer", ex=30)
    nav.during = replaced
    assert look(api, x, x.people[0])["polyline"]
    assert 0 < seen[0] <= 5000
    assert (redis_.get(lock), redis_.get(lock.removesuffix(":lock"))) == ("next", "newer")


def test_no_connection_is_held(api, nav, redis_):
    def is_free():
        stats = db.get_stats()
        return stats["pool_available"] == stats["pool_size"]
    x = on_the_way(api, [2])
    seen = []
    nav.during = lambda: seen.append(is_free())
    look(api, x, x.people[0])
    [key] = saved_keys(redis_, x)
    redis_.delete(key)
    redis_.set(f"{key}:lock", "someone", ex=30)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(look, api, x, x.people[0])
        for _ in range(5):
            time.sleep(0.3)
            seen.append(is_free())
        redis_.delete(f"{key}:lock")
        waiting.result()
    assert seen == [True] * 6


@pytest.mark.parametrize("broken", ["{", "[]", "null", '{"legs": []}', "far", "past", "nan", "legs", "huge", "empty", "origin ahead", "computed ahead", "computed before origin"])
def test_broken_saved_value_is_calculated_again(api, nav, redis_, broken):
    x = on_the_way(api, [2])
    look(api, x, x.people[0])
    [key] = saved_keys(redis_, x)
    saved = json.loads(redis_.get(key))
    if broken == "far":
        broken = json.dumps({**saved, "computed_at": "9999-12-31T23:59:59Z"})
    elif broken == "empty":
        broken = json.dumps({**saved, "polyline": []})
    elif broken == "origin ahead":
        broken = json.dumps({**saved, "origin_at": ago(-30).isoformat()})
    elif broken == "computed ahead":
        broken = json.dumps({**saved, "computed_at": ago(-30).isoformat()})
    elif broken == "computed before origin":
        broken = json.dumps({**saved, "computed_at": ago(30).isoformat()})
    elif broken == "past":
        broken = json.dumps({**saved, "computed_at": "0001-01-01T00:00:00+09:00"})
    elif broken == "huge":
        broken = json.dumps({**saved, "legs": [{**saved["legs"][0], "seconds": 10**18}]})
    elif broken == "nan":
        broken = json.dumps({**saved, "polyline": [{"lat": float("nan"), "lng": 127}]})
    elif broken == "legs":
        broken = json.dumps({**saved, "legs": saved["legs"] * 2})
    redis_.set(key, broken, ex=15)
    assert look(api, x, x.people[0])["polyline"]
    assert len(nav.asked) == 2
    assert look(api, x, x.people[0])["polyline"] and len(nav.asked) == 2


@contextmanager
def silent_server():
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def use_redis_at(monkeypatch, port):
    calls = []
    client = redis.asyncio.from_url(f"redis://127.0.0.1:{port}/0", decode_responses=True)
    execute = client.execute_command

    async def counted(*args, **kw):
        calls.append(args[0])
        return await execute(*args, **kw)
    monkeypatch.setattr(client, "execute_command", counted)
    monkeypatch.setattr("trips.passenger_route.r", client)
    return calls


def test_redis_is_off(api, nav, monkeypatch, caplog):
    x = on_the_way(api, [2])
    with silent_server() as port:
        pass
    calls = use_redis_at(monkeypatch, port)
    assert look(api, x, x.people[0])["polyline"]
    assert len(nav.asked) == 1 and len(calls) == 1


def test_redis_does_not_answer(api, nav, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    x = on_the_way(api, [2])
    with silent_server() as port:
        calls = use_redis_at(monkeypatch, port)
        started = time.monotonic()
        data = look(api, x, x.people[0])
        assert 0.4 < time.monotonic() - started < 1.5
    assert data["polyline"] and len(nav.asked) == 1 and len(calls) == 1
    assert "37.51" not in caplog.text and "127.06" not in caplog.text


@pytest.mark.parametrize("broken_command", ["SET", "HGETALL", "MGET"])
def test_redis_stops_halfway(api, nav, monkeypatch, redis_, broken_command):
    from trips import passenger_route
    x = on_the_way(api, [2])
    if broken_command == "MGET":
        redis_.set(f"trip-route:{x.id}:{x.stops[2]}:lock", "someone", ex=30)
    execute, after = passenger_route.r.execute_command, []

    async def failing(*args, **kw):
        if after or args[0] == broken_command:
            after.append(args[0])
            raise ConnectionError
        return await execute(*args, **kw)
    monkeypatch.setattr(passenger_route.r, "execute_command", failing)
    assert look(api, x, x.people[0])["polyline"]
    assert len(nav.asked) == 1 and after == [broken_command]


@pytest.mark.parametrize("stopped_at", ["SET", "second GET", "calculation"])
def test_a_canceled_request_releases_the_lock(api, nav, monkeypatch, redis_, stopped_at):
    from trips import passenger_route
    x = on_the_way(api, [2])
    lock = f"trip-route:{x.id}:{x.stops[2]}:lock"
    held = []

    async def go():
        client = redis.asyncio.from_url(os.environ["REDIS_URL"], decode_responses=True)
        execute, seen, reached = client.execute_command, [], asyncio.Event()

        async def stop():
            held.append(redis_.exists(lock))
            reached.set()
            await asyncio.sleep(10)

        async def stopping(*args, **kw):
            answer = await execute(*args, **kw)
            seen.append(args[0])
            if (stopped_at, seen) in (("SET", ["GET", "SET"]), ("second GET", ["GET", "SET", "GET"])):
                await stop()
            return answer

        async def calculate(body):
            await stop()
        monkeypatch.setattr(client, "execute_command", stopping)
        monkeypatch.setattr(passenger_route, "r", client)
        monkeypatch.setattr("navigation.service.calculate_route", calculate)
        stop_id = x.stops[2]
        view = {"trip_id": x.id, "shift_id": x.driver.shift, "seq": 1, "recorded_at": ago(1), "boarded_at": ago(60), "lat": 37.51, "lng": 127.06,
                "stops": [{"stop_id": stop_id, "lat": 37.02, "lng": 127.02}], "via": None}
        task = asyncio.create_task(passenger_route._find_route(view))
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await client.aclose()
    asyncio.run(go())
    assert held == [1] and not redis_.exists(lock)


def test_bytes_that_are_not_text_are_calculated(api, nav, redis_):
    x = on_the_way(api, [2])
    redis_.set(f"trip-route:{x.id}:{x.stops[2]}", b"\xff\xfe", ex=15)
    assert look(api, x, x.people[0])["polyline"] and len(nav.asked) == 1


def test_a_defect_is_not_hidden_as_a_redis_failure(api, nav, monkeypatch):
    from trips import passenger_route
    x = on_the_way(api, [2])

    async def defect(*args, **kw):
        raise TypeError
    monkeypatch.setattr(passenger_route.r, "execute_command", defect)
    look(api, x, x.people[0], 500, "INTERNAL_SERVER_ERROR")


def test_the_way_to_my_stop_includes_the_waypoint_until_it_is_passed(api, nav):
    x = on_the_way(api, [2])
    me, call = x.people[0], x.calls[0].id
    make_solo(api, call, 1)
    api.sql("update calls set via = 'SRID=4326;POINT(127.09 37.52)', via_name = '잠실역' where call_id = %s", call)
    data = look(api, x, me)
    assert [p.point_id for p in nav.asked[-1].waypoints] == ["via"] and "잠실역" not in str(data)
    assert ([s["sequence"] for s in data["stops"]], data["my_dropoff"]["remaining_distance_meters"]) == ([2], 2000)
    api.sql("insert into trip_events (trip_id, event_type, actor) values (%s, 'VIA_PASSED', 'SYSTEM')", x.id)
    assert look(api, x, me)["my_dropoff"]["remaining_distance_meters"] == 1000 and nav.asked[-1].waypoints == []


def test_a_route_through_a_waypoint_passed_meanwhile_is_not_used(api, nav, monkeypatch):
    x = on_the_way(api, [2])
    me, call = x.people[0], x.calls[0].id
    make_solo(api, call, 1)
    api.sql("update calls set via = 'SRID=4326;POINT(127.09 37.52)', via_name = '잠실역' where call_id = %s", call)

    async def calculate(*args, **kw):
        found = await nav(*args, **kw)
        if len(nav.asked) == 1:
            api.sql("insert into trip_events (trip_id, event_type, actor) values (%s, 'VIA_PASSED', 'SYSTEM')", x.id)
        return found
    monkeypatch.setattr("navigation.service.calculate_route", calculate)
    data = look(api, x, me)
    assert (data["polyline"], data["my_dropoff"]["remaining_distance_meters"]) == ([], None)
    assert look(api, x, me)["my_dropoff"]["remaining_distance_meters"] == 1000
