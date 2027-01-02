"""#357 P09 승차 안내의 통제 상태, 차량 위치, 도보 경로."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from test_boarding import add, make_shift, ride  # noqa: F401

from boarding import guide
from fares.quotes import encode_polyline
from navigation.walking import find_walk_route

HERE = "lat=37.5164&lng=127.0731"
LINE = [{"lat": 38.5, "lng": -120.2}, {"lat": 40.7, "lng": -120.95}, {"lat": 43.252, "lng": -126.453}]
CROSSING = {"lat": 37.5161, "lng": 127.0733, "meters": 42}
ENCODED = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"  # 인코딩 규격의 예시


def path(x):
    return f"/customer/calls/{x.call.id}/pickup-guide"


def read(api, x, query="", person=0, status=200, error=None):
    return api("GET", f"{path(x)}?{query}", x.people[person].token, status, error)


def locate(api, x, age=0, shift=None, seq=7):
    api.sql("update shifts set duty_status = 'ASSIGNED' where shift_id = %s", shift or x.driver.shift)
    at = datetime.now(timezone.utc) - timedelta(seconds=age)
    api.sql("insert into dispatch_presence (shift_id, recorded_at, seq, received_at, position, phase)"
            " values (%s, %s, %s, %s, st_setsrid(st_makepoint(127.0741, 37.5159), 4326)::geography, 'NEARBY')",
            shift or x.driver.shift, at, seq, at)


def control(api, zone, start=-1, end=None, status="ACTIVE"):
    operator = add(api, "operators", auth_subject=f"op-{zone}-{start}-{status}", password_hash="x", display_name="운영", role="ADMIN")
    now = datetime.now(timezone.utc)
    add(api, "zone_controls", zone_id=zone, operator_id=operator, starts_at=now + timedelta(minutes=start),
        ends_at=None if end is None else now + timedelta(minutes=end), reason="공연", status=status)


@pytest.fixture
def walking(monkeypatch):
    """C의 도보 경로를 대신한다. during에 넣은 일은 경로를 계산하는 사이에 일어난다."""
    state = {"route": {"polyline": LINE, "walk_seconds": 140, "crossing": CROSSING}, "asked": [], "during": lambda: None}

    async def find(here, pickup):
        state["asked"].append((here, pickup))
        state["during"]()
        if isinstance(state["route"], Exception):
            raise state["route"]
        return state["route"]
    monkeypatch.setattr(guide, "find_walk_route", find)
    return state


def test_vehicle_location_is_shown_with_its_time(api, ride):  # noqa: F811
    x = ride()
    locate(api, x, age=2)
    shown = read(api, x)["vehicle_location"]
    assert set(shown) == {"lat", "lng", "recorded_at", "is_delayed"}
    assert (shown["lat"], shown["lng"], shown["is_delayed"]) == (37.5159, 127.0741, False)
    assert shown["recorded_at"].endswith("Z")


def test_old_location_is_marked_delayed(api, ride):  # noqa: F811
    x = ride()
    locate(api, x, age=60)
    assert read(api, x)["vehicle_location"]["is_delayed"] is True


@pytest.mark.parametrize("break_it", [
    "update shifts set duty_status = 'ONLINE' where shift_id = %s",
    "update shifts set offline_at = now(), duty_status = 'OFFLINE' where shift_id = %s",
], ids=["배정 전 상태", "근무 종료"])
def test_location_of_a_shift_not_serving_the_trip_is_hidden(api, ride, break_it):  # noqa: F811
    x = ride()
    locate(api, x)
    api.sql(break_it, x.driver.shift)
    assert read(api, x)["vehicle_location"] is None


def test_another_cars_location_is_not_shown(api, ride):  # noqa: F811
    x, other = ride(), ride()
    locate(api, other)
    assert read(api, x)["vehicle_location"] is None


@pytest.mark.parametrize("close", [
    lambda api, x: control(api, x.trip.zone),
    lambda api, x: control(api, x.trip.zone, start=3, end=20),
    lambda api, x: control(api, x.trip.zone, status="SOMETHING_NEW"),
    lambda api, x: api.sql("update zones set status = 'CLOSED' where zone_id = %s", x.trip.zone),
    lambda api, x: api.sql("update bays set status = 'CLOSED' where bay_id = %s", x.trip.bay),
], ids=["통제 중", "승차 시간에 걸린 통제", "모르는 상태", "지점 폐쇄", "칸 폐쇄"])
def test_blocked_pickup_drops_the_route(api, ride, walking, close):  # noqa: F811
    x = ride()
    close(api, x)
    data = read(api, x, HERE)
    assert (data["is_path_blocked"], data["walk_polyline"], data["walk_seconds"], data["crossing"]) == (True, None, None, None)
    assert walking["asked"] == []


@pytest.mark.parametrize("start, end, status", [(-20, -10, "ACTIVE"), (30, 40, "ACTIVE"), (-1, None, "ENDED")],
                         ids=["지난 통제", "승차 뒤 통제", "해제"])
def test_a_control_that_does_not_apply_is_not_blocked(api, ride, start, end, status):  # noqa: F811
    x = ride()
    control(api, x.trip.zone, start, end, status)
    assert read(api, x)["is_path_blocked"] is False


def test_walk_route_comes_from_the_route_source(api, ride, walking):  # noqa: F811
    x = ride()
    data = read(api, x, HERE)
    assert (data["walk_polyline"], data["walk_seconds"], data["crossing"]) == (ENCODED, 140, CROSSING)
    assert walking["asked"] == [({"lat": 37.5164, "lng": 127.0731}, {"lat": 37.5154, "lng": 127.0731})]


def test_the_real_walk_map_is_used(api, ride):  # noqa: F811
    x = ride()
    data = read(api, x, HERE)
    found = asyncio.run(find_walk_route({"lat": 37.5164, "lng": 127.0731}, {"lat": data["pickup"]["lat"], "lng": data["pickup"]["lng"]}))
    assert found["status"] == "OK" and len(found["polyline"]) > 2
    assert (data["walk_seconds"], data["walk_polyline"]) == (found["walk_seconds"], encode_polyline([(p["lat"], p["lng"]) for p in found["polyline"]]))
    assert data["crossing"] == found["crossing"]


@pytest.mark.parametrize("crossing", [None, {**CROSSING, "meters": 0}, {**CROSSING, "lat": 37}], ids=["없음", "이미 위", "정수 좌표"])
def test_crossing_is_passed_on(api, ride, walking, crossing):  # noqa: F811
    x = ride()
    walking["route"] = {**walking["route"], "crossing": crossing}
    assert read(api, x, HERE)["crossing"] == crossing


@pytest.mark.parametrize("crossing", [
    {**CROSSING, "lat": 91}, {**CROSSING, "lng": -181}, {**CROSSING, "lat": float("nan")}, {**CROSSING, "lng": float("inf")},
    {**CROSSING, "lat": 10 ** 400}, {**CROSSING, "lat": None}, {**CROSSING, "lat": "37.5161"}, {**CROSSING, "lat": True},
    {**CROSSING, "meters": -1}, {**CROSSING, "meters": 1.5}, {**CROSSING, "meters": None}, {**CROSSING, "meters": True},
    {"lat": 37.5161, "lng": 127.0733}, {}, "37.5161", [37.5161],
], ids=str)
def test_wrong_crossing_keeps_the_route(api, ride, walking, caplog, crossing):  # noqa: F811
    x = ride()
    walking["route"] = {**walking["route"], "crossing": crossing}
    data = read(api, x, HERE)
    assert (data["crossing"], data["walk_polyline"], data["walk_seconds"]) == (None, ENCODED, 140)
    assert "37.51" not in caplog.text


def test_route_without_a_crossing_key_is_kept(api, ride, walking):  # noqa: F811
    x = ride()
    walking["route"] = {"polyline": LINE, "walk_seconds": 140}
    data = read(api, x, HERE)
    assert (data["crossing"], data["walk_polyline"]) == (None, ENCODED)


def test_outside_the_walk_map_has_no_crossing(api, ride):  # noqa: F811
    x = ride()
    data = read(api, x, "lat=37.5665&lng=126.978")
    assert (data["crossing"], data["walk_polyline"]) == (None, None)


def test_zero_seconds_is_a_real_answer(api, ride, walking):  # noqa: F811
    x = ride()
    walking["route"] = {"polyline": LINE, "walk_seconds": 0}
    assert read(api, x, HERE)["walk_seconds"] == 0


def test_no_position_asks_no_route(api, ride, walking):  # noqa: F811
    x = ride()
    data = read(api, x)
    assert (data["walk_polyline"], data["walk_seconds"], data["crossing"], walking["asked"]) == (None, None, None, [])


@pytest.mark.parametrize("answer", [
    None, TimeoutError(), {"polyline": LINE[:1], "walk_seconds": 140}, {"polyline": LINE, "walk_seconds": -1},
    {"polyline": LINE, "walk_seconds": 1.5}, {"polyline": [{"lat": 91, "lng": 0}, LINE[1]], "walk_seconds": 140},
    {"polyline": [{"lat": float("nan"), "lng": 0}, LINE[1]], "walk_seconds": 140}, {"walk_seconds": 140},
    {"status": "NO_ROUTE", "walk_seconds": None, "polyline": None}, {"polyline": LINE[:1], "walk_seconds": 140, "crossing": CROSSING},
], ids=["없음", "시간 초과", "점 하나", "음수", "소수 초", "범위 밖", "숫자 아님", "선 없음", "갈 길 없음", "횡단보도만 있음"])
def test_missing_route_keeps_only_the_estimate(api, ride, walking, answer):  # noqa: F811
    x = ride()
    walking["route"] = answer
    data = read(api, x, HERE)
    assert data["walk_polyline"] is None and data["crossing"] is None and 80 <= data["walk_seconds"] <= 110 and data["is_path_blocked"] is False


def test_control_started_while_routing_drops_the_route(api, ride, walking):  # noqa: F811
    x = ride()
    walking["during"] = lambda: control(api, x.trip.zone)
    data = read(api, x, HERE)
    assert (data["is_path_blocked"], data["walk_polyline"], data["walk_seconds"], data["crossing"]) == (True, None, None, None)


@pytest.mark.parametrize("change, status, error", [
    (lambda api, x: api.sql("update calls set status = 'CANCELED' where call_id = %s", x.call.id), 409, "ASSIGNMENT_NOT_READY"),
    (lambda api, x: api.sql("update trip_passengers set status = 'ALIGHTED', alighted_at = now() where ride_id = %s", x.people[0].ride),
     409, "ASSIGNMENT_NOT_READY"),
    (lambda api, x: api.sql("update trip_parties set left_at = now() where trip_party_id = %s", x.trip.party), 409, "ASSIGNMENT_NOT_READY"),
    (lambda api, x: api.sql("update party_members set invite_status = 'DECLINED' where participant_id = %s", x.people[0].participant),
     403, "NOT_CALL_MEMBER"),
    (lambda api, x: api.sql("update trips set shift_id = %s where trip_id = %s", make_shift(api).shift, x.trip.id),
     409, "ASSIGNMENT_NOT_READY"),
], ids=["취소", "하차", "배정 해제", "권한 상실", "재배정"])
def test_change_while_routing_shows_nothing_old(api, ride, walking, change, status, error):  # noqa: F811
    x = ride()
    locate(api, x)
    walking["during"] = lambda: change(api, x)
    assert read(api, x, HERE, status=status, error=error) is None


def release(api, x, status="RELEASED"):
    api.sql("update reservations set status = %s where bay_id = %s", status, x.trip.bay)


@pytest.mark.parametrize("change", [
    lambda api, x: api.sql("delete from trip_passengers where ride_id = %s", x.people[0].ride),
    lambda api, x: api.sql("update proposals set status = 'CLOSED', close_reason = 'CALL_CANCELED' where proposal_id ="
                           " (select final_proposal_id from trips where trip_id = %s)", x.trip.id),
    lambda api, x: release(api, x),
    lambda api, x: release(api, x, "HELD"),
], ids=["본인 탑승 행 없음", "닫힌 제안", "승차 전 해제된 칸", "확정 전 칸"])
def test_without_a_valid_ride_nothing_is_shown(api, ride, walking, change):  # noqa: F811
    x = ride()
    locate(api, x)
    change(api, x)
    assert read(api, x, HERE, status=409, error="ASSIGNMENT_NOT_READY") is None
    assert walking["asked"] == []


def test_released_bay_after_departure_keeps_the_guide(api, ride):  # noqa: F811
    x = ride()
    api.sql("update trips set status = 'IN_PROGRESS', started_at = now() where trip_id = %s", x.trip.id)
    release(api, x)
    assert read(api, x)["pickup"]["bay_id"] == x.trip.bay


def test_moved_pickup_while_routing_drops_the_old_route(api, ride, walking):  # noqa: F811
    x = ride()
    walking["during"] = lambda: api.sql(
        "update zones set location = st_setsrid(st_makepoint(127.0751, 37.5154), 4326)::geography where zone_id = %s", x.trip.zone)
    data = read(api, x, HERE)
    assert (data["pickup"]["lng"], data["walk_polyline"], data["crossing"]) == (127.0751, None, None)
    assert data["walk_seconds"] != 140


def test_a_passenger_row_of_another_party_shows_nothing(api, ride, walking):  # noqa: F811
    """회원이 호출의 일행이어도 탑승 행의 참여자가 그 일행 소속이 아니면 안내하지 않는다."""
    x = ride()
    rider = x.people[1]
    other = add(api, "parties", party_status="ACTIVE", mode="PARTY_ONLY")
    api.sql("update party_members set party_id = %s where participant_id = %s", other, rider.participant)
    add(api, "party_members", party_id=x.call.party, member_id=rider.id, role="MEMBER", invite_status="ACCEPTED", invite_seq=3,
        invite_channel="LINK", invite_expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    assert read(api, x, HERE, person=1, status=409, error="ASSIGNMENT_NOT_READY") is None
    assert walking["asked"] == []
