import copy
from datetime import datetime

import pytest

from dispatch.party_candidate import compose, fixed_route
from dispatch.solo_candidate import InvalidInput


def t(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-12-29T{clock}+00:00")


NOW, PICKUP = t("14:00:00"), t("14:05:00")
RIDERS = {"ptc_1": "STOP-A", "ptc_2": "STOP-B", "ptc_3": "STOP-C"}
SAVED = [{"sequence": 1, "participant_ids": ["ptc_2"]}, {"sequence": 2, "participant_ids": ["ptc_1"]}, {"sequence": 3, "participant_ids": ["ptc_3"]}]


def leg(start, end, duration=100, distance=1000, **over):
    return {"from": start, "to": end, "status": "OK", "duration_seconds": duration, "distance_m": distance,
            "route_cost_version": "MAP-2", "valid_until": t("14:10:00")} | over


LEGS = [leg("POINT", "STOP-B", 300), leg("STOP-B", "STOP-A", 200), leg("STOP-A", "STOP-C", 100),
        leg("POINT", "STOP-A", 420), leg("POINT", "STOP-C", 700), leg("POINT", "STOP-X", 1)]


def build(saved=SAVED, riders=RIDERS, legs=LEGS, limit=None, now=NOW):
    return fixed_route(saved, riders, "POINT", PICKUP, legs, "MAP-2", limit, now)


def changed(way, **over):
    return [leg | over if (leg["from"], leg["to"]) == way else leg for leg in LEGS]


def test_three_stops_follow_the_confirmed_order_not_the_shortest_one():
    plan = build()
    assert plan["pickup_at"] == "2026-12-29T14:05:00Z"
    assert plan["stops"] == [
        {"sequence": 1, "stop_id": "STOP-B", "alight": ["ptc_2"], "eta": "2026-12-29T14:10:00Z"},
        {"sequence": 2, "stop_id": "STOP-A", "alight": ["ptc_1"], "eta": "2026-12-29T14:13:20Z"},
        {"sequence": 3, "stop_id": "STOP-C", "alight": ["ptc_3"], "eta": "2026-12-29T14:15:00Z"},
    ]
    assert [(x["from"], x["to"], x["on_board"]) for x in plan["legs"]] == [
        ("POINT", "STOP-B", ["ptc_1", "ptc_2", "ptc_3"]), ("STOP-B", "STOP-A", ["ptc_1", "ptc_3"]), ("STOP-A", "STOP-C", ["ptc_3"])]
    assert plan["passenger_times"] == [
        {"participant_id": "ptc_1", "solo_seconds": 420, "pooled_seconds": 500, "detour_seconds": 80},
        {"participant_id": "ptc_2", "solo_seconds": 300, "pooled_seconds": 300, "detour_seconds": 0},
        {"participant_id": "ptc_3", "solo_seconds": 700, "pooled_seconds": 600, "detour_seconds": 0},
    ]


def test_two_riders_with_one_destination_leave_at_one_stop():
    saved = [{"sequence": 1, "participant_ids": ["ptc_3", "ptc_1"]}, {"sequence": 2, "participant_ids": ["ptc_2"]}]
    riders = {"ptc_1": "STOP-A", "ptc_3": "STOP-A", "ptc_2": "STOP-B"}
    plan = build(saved, riders, [leg("POINT", "STOP-A"), leg("STOP-A", "STOP-B"), leg("POINT", "STOP-B")])
    assert [(s["stop_id"], s["alight"]) for s in plan["stops"]] == [("STOP-A", ["ptc_1", "ptc_3"]), ("STOP-B", ["ptc_2"])]
    assert plan["legs"][1]["on_board"] == ["ptc_2"]


def test_the_list_order_of_the_input_does_not_matter_and_nothing_is_changed():
    given = (copy.deepcopy(SAVED), dict(RIDERS), copy.deepcopy(LEGS))
    before = repr(given)
    assert build(*given) == build() == build(list(reversed(SAVED)), legs=list(reversed(LEGS)))
    assert repr(given) == before


def test_no_road_or_too_long_a_detour_is_no_route():
    assert build(legs=changed(("STOP-B", "STOP-A"), status="NO_ROUTE", duration_seconds=None, distance_m=None)) is None
    assert build(legs=changed(("POINT", "STOP-C"), status="NO_ROUTE")) is None
    assert build(limit=80) is not None
    assert build(limit=79) is None


@pytest.mark.parametrize("over", [
    {"saved": SAVED[:2]},
    {"saved": SAVED + [{"sequence": 4, "participant_ids": ["ptc_1"]}]},
    {"saved": SAVED[:2] + [{"sequence": 3, "participant_ids": ["ptc_3", "ptc_9"]}]},
    {"saved": [SAVED[0], SAVED[1], SAVED[2] | {"sequence": 2}]},
    {"saved": [SAVED[0], SAVED[1], SAVED[2] | {"sequence": 4}]},
    {"saved": SAVED + [{"sequence": 4, "participant_ids": []}]},
    {"saved": [{"sequence": 1, "participant_ids": ["ptc_2", "ptc_1"]}, {"sequence": 2, "participant_ids": ["ptc_3"]}]},
    {"riders": RIDERS | {"ptc_2": "STOP-A"}},
    {"riders": {}, "saved": []},
    {"riders": {f"ptc_{i}": f"STOP-{i}" for i in range(5)}, "saved": [{"sequence": i + 1, "participant_ids": [f"ptc_{i}"]} for i in range(5)]},
    {"legs": [x for x in LEGS if x["to"] != "STOP-C" or x["from"] == "POINT"]},
    {"legs": [x for x in LEGS if (x["from"], x["to"]) != ("POINT", "STOP-C")]},
    {"legs": LEGS + [leg("POINT", "STOP-B", 301)]},
    {"legs": changed(("STOP-A", "STOP-C"), valid_until=NOW)},
    {"legs": changed(("STOP-A", "STOP-C"), route_cost_version="MAP-1")},
    {"legs": changed(("STOP-A", "STOP-C"), duration_seconds=True)},
    {"legs": changed(("STOP-A", "STOP-C"), distance_m=-1)},
    {"legs": changed(("STOP-A", "STOP-C"), status="SLOW")},
    {"now": NOW.replace(tzinfo=None)},
    {"limit": -1},
], ids=["하차 누락", "두 번 하차", "모르는 승객", "순번 중복", "순번 건너뜀", "빈 정차", "다른 목적지를 한 정차에", "같은 목적지를 두 정차에",
        "승객 없음", "다섯 명", "마지막 구간 없음", "직접 구간 없음", "비용 충돌", "마지막 구간 만료", "다른 버전", "참은 1초가 아니다", "음수 거리",
        "모르는 상태", "시간대 없음", "음수 한도"])
def test_broken_input_is_an_error_not_a_missing_route(over):
    with pytest.raises(InvalidInput):
        build(**over)


FLOAT_TWIN = LEGS[0] | {"duration_seconds": 300.0}


@pytest.mark.parametrize("over", [
    {"legs": LEGS + [FLOAT_TWIN]},
    {"legs": [FLOAT_TWIN] + LEGS},
    {"legs": LEGS + [LEGS[0] | {"distance_m": 1000.0}]},
    {"saved": [SAVED[0] | {"sequence": True}, SAVED[1], SAVED[2]]},
    {"saved": [SAVED[0] | {"sequence": 1.0}, SAVED[1], SAVED[2]]},
], ids=["뒤의 실수 복제", "앞의 실수 복제", "실수 거리 복제", "참은 순번이 아니다", "실수 순번"])
def test_every_row_of_a_used_way_and_every_sequence_is_checked(over):
    with pytest.raises(InvalidInput):
        build(**over)


ROUTE = {"status": "CONFIRMED", "route_version": 2, "taxi_type": "MEDIUM", "confirmed_ids": ["ptc_3", "ptc_1", "ptc_2"], "stops": SAVED}
CALL = {"call_id": "call_1", "version": 3, "mode": "PARTY_ONLY", "party_route_version": 2, "ready_at": NOW, "wait_limit_at": t("14:15:00"),
        "headcount": 3, "taxi_type": "MEDIUM", "riders": RIDERS, "walk_limit_seconds": None, "detour_limit_seconds": None}


def span(start, end):
    return {"from": f"2026-12-29T{start}Z", "until": end and f"2026-12-29T{end}Z"}


def bay(bay_id="B-1", free=None, windows=None, cleanup=None):
    return {"bay_id": bay_id, "free": free or [span("14:00:00", "14:30:00")], "boarding_windows": windows or [span("14:00:00", "14:20:00")],
            "cleanup_pending": cleanup or []}


def pickup(point="POINT", walk=120, **over):
    return {"zone_id": "ZONE", "pickup_point_id": point, "walk_seconds": walk, "stop_seconds": 30, "cutoff_lead_seconds": 60,
            "blocked": [], "bays": [bay("B-2"), bay()]} | over


def made(call=CALL, route=ROUTE, pickups=None, legs=LEGS, now=NOW):
    return compose(call, route, [pickup()] if pickups is None else pickups, legs, "MAP-2", now)


def test_the_confirmed_route_gets_the_earliest_bay_and_its_saved_order():
    candidate, bay_id = made()
    assert bay_id == "B-1"
    assert (candidate["zone_id"], candidate["pickup_point_id"], candidate["seat_count"]) == ("ZONE", "POINT", 3)
    assert candidate["calls"] == [{"call_id": "call_1", "version": 3, "party_route_version": 2}]
    assert candidate["boarding_window"]["from"] == "2026-12-29T14:02:00Z" == candidate["route_plan"]["pickup_at"]
    assert [s["stop_id"] for s in candidate["route_plan"]["stops"]] == ["STOP-B", "STOP-A", "STOP-C"]
    assert made() == (candidate, bay_id)


def test_the_order_of_input_does_not_change_the_candidate():
    assert made(pickups=[pickup(bays=[bay(), bay("B-2")])]) == made()


def test_an_earlier_pickup_wins_and_a_taken_bay_is_skipped():
    far = [leg("FAR", stop, 100) for stop in ("STOP-B", "STOP-A", "STOP-C")]
    candidate, _ = made(pickups=[pickup(), pickup("FAR", walk=60)], legs=LEGS + far)
    assert candidate["pickup_point_id"] == "FAR"
    taken = pickup(bays=[bay(cleanup=[span("14:00:00", None)]), bay("B-2")])
    assert made(pickups=[taken])[1] == "B-2"


@pytest.mark.parametrize("over", [
    {"pickups": [pickup(bays=[])]},
    {"pickups": [pickup(blocked=[span("14:00:00", None)])]},
    {"pickups": [pickup(bays=[bay(free=[span("14:00:00", "14:02:29")])])]},
    {"call": CALL | {"walk_limit_seconds": 119}},
    {"call": CALL | {"detour_limit_seconds": 79}},
    {"legs": changed(("STOP-B", "STOP-A"), status="NO_ROUTE")},
    {"pickups": [pickup(walk=900)]},
], ids=["칸 없음", "차단", "빈 시간 부족", "보행 초과", "우회 초과", "길 없음", "마감 전에 못 닿음"])
def test_nothing_that_fits_is_no_candidate(over):
    assert made(**over) is None


@pytest.mark.parametrize("over", [
    {"call": CALL | {"mode": "EXTERNAL_POOL"}},
    {"call": CALL | {"headcount": 2}},
    {"call": CALL | {"taxi_type": "DELUXE"}, "route": ROUTE | {"taxi_type": "DELUXE"}},
    {"route": ROUTE | {"status": "DRAFT"}},
    {"route": ROUTE | {"route_version": 3}},
    {"route": ROUTE | {"taxi_type": "LARGE"}},
    {"route": ROUTE | {"confirmed_ids": ["ptc_1", "ptc_2"]}},
    {"now": t("14:15:00")},
    {"pickups": []},
    {"pickups": [pickup(), pickup()]},
    {"pickups": [pickup(bays=[bay(), bay()])]},
    {"pickups": [pickup(stop_seconds=0)]},
    {"pickups": [pickup(walk=None)]},
], ids=["동승", "인원 불일치", "고급 차종", "확정 전", "경로 버전", "차종 불일치", "한 명 미확인", "마감 정각", "지점 없음", "지점 중복", "칸 중복",
        "정차 0초", "보행 없음"])
def test_an_unconfirmed_route_or_broken_input_is_an_error(over):
    with pytest.raises(InvalidInput):
        made(**over)


NO_BAY = [pickup(bays=[])]


@pytest.mark.parametrize("version", [None, 0, 2.0, True, "2"])
def test_the_route_version_is_a_real_version_on_both_sides(version):
    with pytest.raises(InvalidInput):
        made(call=CALL | {"party_route_version": version}, route=ROUTE | {"route_version": version})


def test_the_search_starts_at_ready_and_not_before():
    assert made(call=CALL | {"ready_at": NOW}) is not None
    with pytest.raises(InvalidInput):
        made(call=CALL | {"ready_at": t("14:00:00.000001")})


@pytest.mark.parametrize("headcount", [3.0, "3", None])
def test_seats_are_a_whole_number(headcount):
    with pytest.raises(InvalidInput):
        made(call=CALL | {"headcount": headcount})


@pytest.mark.parametrize("over", [
    {"route": ROUTE | {"stops": SAVED[:2]}},
    {"call": CALL | {"walk_limit_seconds": -1}},
    {"call": CALL | {"detour_limit_seconds": -1}},
    {"call": CALL | {"walk_limit_seconds": 1.5}},
    {"legs": [x for x in LEGS if x["to"] != "STOP-C" or x["from"] == "POINT"]},
], ids=["하차 누락", "음수 보행 한도", "음수 우회 한도", "실수 보행 한도", "구간 없음"])
def test_broken_input_is_named_even_when_no_bay_is_free(over):
    with pytest.raises(InvalidInput):
        made(pickups=NO_BAY, **over)
