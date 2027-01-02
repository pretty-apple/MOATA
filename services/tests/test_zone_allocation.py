"""승차장별로 미리 보낼 택시 대수 (#498). 평균 3명, 30대, 최대 10대는 시험 가정이다."""
import copy

import pytest

from dispatch.zone_allocation import AllocationUnavailable, Vehicle, Zone, allocate

NOW, NEXT, LATER = "2026-12-24T12:02:00Z", "2026-12-24T12:10:00Z", "2026-12-24T12:20:00Z"


def forecast(*people, ids="ABC"):
    """NEXT 구간의 승차장별 택시 이용 인원."""
    return {"computed_at": NOW, "zones": [{"pickup_zone_id": i, "buckets": [{"from": NEXT, "taxi_people": n}]} for i, n in zip(ids, people)]}


def zones(count=3, max_count=10, closed=""):
    return [Zone(i, max_count, i in closed) for i in "ABC"[:count]]


def fleet(free, **held):
    """held는 {승차장: 대수}. 나머지 free대는 새로 보낼 수 있다."""
    return ([Vehicle(f"{zone}-{n}", zone) for zone, count in held.items() for n in range(count)]
            + [Vehicle(f"F-{n}", None) for n in range(free)])


def plan(people, vehicles, given=None, per_taxi=3):
    given = zones(len(people)) if given is None else given
    return allocate(forecast(*people), NEXT, given, vehicles, per_taxi)


def column(result, key):
    return [z[key] for z in result["zones"]]


def test_demand_is_turned_into_taxis_per_zone():
    result = plan([27, 12, 0], fleet(30))
    assert column(result, "needed_count") == column(result, "new_count") == [9, 4, 0]
    assert (result["total_count"], result["unallocated_count"]) == (30, 17)
    assert (result["computed_at"], result["bucket_from"], result["people_per_taxi"]) == (NOW, NEXT, 3)
    assert result["zones"][0] == {"zone_id": "A", "taxi_people": 27, "max_count": 10, "is_closed": False, "needed_count": 9,
                                  "existing_count": 0, "new_count": 9, "short_count": 0, "is_over_max": False}


def test_vehicles_already_bound_for_a_zone_are_not_sent_again():
    bound = [Vehicle(i, "A") for i in ("waiting-1", "waiting-2", "moving", "asked")]
    result = plan([27], bound + fleet(10))
    assert (column(result, "existing_count"), column(result, "new_count"), result["unallocated_count"]) == ([4], [5], 5)


def test_a_repeated_vehicle_counts_once():
    result = plan([27], [Vehicle("V1", "A"), Vehicle("V1", "A"), Vehicle("V2", None), Vehicle("V2", None)])
    assert (result["total_count"], column(result, "existing_count"), column(result, "new_count")) == (2, [1], [1])


@pytest.mark.parametrize("vehicles", [
    [Vehicle("V1", "A"), Vehicle("V1", "B")], [Vehicle("V1", "A"), Vehicle("V1", None)], [Vehicle("V1", None), Vehicle("V1", "A")],
    [Vehicle("V1", "Z")]], ids=["두 승차장", "승차장과 대기", "대기와 승차장", "모르는 승차장"])
def test_a_vehicle_in_conflicting_places_holds_the_plan(vehicles):
    with pytest.raises(AllocationUnavailable, match="VEHICLES_CONFLICT"):
        plan([9, 9], vehicles)


@pytest.mark.parametrize("people, added, unallocated", [([9, 6, 0], [0, 0, 0], 17), ([30, 18, 3], [1, 2, 1], 13)], ids=["감소", "증가"])
def test_a_new_forecast_only_adds_what_is_missing(people, added, unallocated):
    deployed = fleet(17, A=9, B=4)  # 27·12·0명 결과대로 보낸 뒤
    result = plan(people, deployed)
    assert column(result, "existing_count") == [9, 4, 0]
    assert (column(result, "new_count"), result["unallocated_count"]) == (added, unallocated)


def test_the_zone_maximum_limits_new_taxis():
    result = plan([60], fleet(30))
    assert [result["zones"][0][k] for k in ("needed_count", "new_count", "short_count", "is_over_max")] == [20, 10, 10, False]
    over = plan([60], fleet(19, A=11))
    assert [over["zones"][0][k] for k in ("existing_count", "new_count", "short_count", "is_over_max")] == [11, 0, 9, True]


def test_a_closed_zone_gets_nothing_and_still_shows_what_it_lacks():
    result = plan([27, 27], fleet(12, A=2), zones(2, closed="A"))
    assert (column(result, "existing_count"), column(result, "new_count"), column(result, "short_count")) == ([2, 0], [0, 9], [7, 0])
    assert result["unallocated_count"] == 3


@pytest.mark.parametrize("people, free, sent", [([27, 12], 5, [3, 2]), ([9, 9], 3, [2, 1]), ([9, 9, 9], 0, [0, 0, 0])],
                         ids=["목표 9·4", "동률은 zone_id 순서", "보낼 차 없음"])
def test_short_supply_is_shared_by_how_full_each_zone_is(people, free, sent):
    result = plan(people, fleet(free))
    assert column(result, "new_count") == sent and result["unallocated_count"] == 0
    assert column(result, "short_count") == [n - s for n, s in zip(column(result, "needed_count"), sent)]


@pytest.mark.parametrize("people, per_taxi, needed", [(28, 3, 10), (1, 3, 1), (33, 1.1, 30), (0, 1.5, 0)])
def test_needed_taxis_are_rounded_up_exactly(people, per_taxi, needed):
    assert column(plan([people], [], per_taxi=per_taxi), "needed_count") == [needed]


def changed(change):
    given = forecast(9, 9)
    change(given)
    return given


def bucket(start):
    return {"from": start, "taxi_people": 3}


@pytest.mark.parametrize("given", [
    None, {}, changed(lambda f: f.pop("computed_at")), changed(lambda f: f.update(computed_at="어제")),
    changed(lambda f: f.update(computed_at="2026-12-24T12:02:00")), changed(lambda f: f.update(zones=None)),
    changed(lambda f: f["zones"][0].pop("pickup_zone_id")), changed(lambda f: f["zones"][0].pop("buckets")),
    changed(lambda f: f["zones"][0]["buckets"][0].pop("from")), changed(lambda f: f["zones"][0]["buckets"][0].update({"from": "곧"})),
    changed(lambda f: f["zones"][0]["buckets"][0].pop("taxi_people")),
    *(changed(lambda f, n=n: f["zones"][0]["buckets"][0].update(taxi_people=n)) for n in (-1, 2.0, True, None))])
def test_a_malformed_forecast_holds_the_plan(given):
    with pytest.raises(AllocationUnavailable, match="FORECAST_INVALID"):
        allocate(given, NEXT, zones(2), [], 3)


@pytest.mark.parametrize("given, known, reason", [
    (forecast(9, 9), zones(3), "ZONES_MISMATCH"),
    (forecast(9, 9, 9), zones(2), "ZONES_MISMATCH"),
    (forecast(9, 9), zones(2) + zones(1), "ZONES_MISMATCH"),
    (forecast(9, 9, ids="AA"), zones(1), "ZONES_MISMATCH"),
    (changed(lambda f: f["zones"][0]["buckets"].append(bucket(LATER))), zones(2), "BUCKETS_MISMATCH"),
    (changed(lambda f: [z["buckets"].append(bucket(NEXT)) for z in f["zones"]]), zones(2), "BUCKETS_MISMATCH"),
    (changed(lambda f: [z["buckets"][0].update({"from": LATER}) for z in f["zones"]]), zones(2), "BUCKET_MISSING"),
    (changed(lambda f: f.update(computed_at=LATER)), zones(2), "BUCKET_PASSED")],
    ids=["예측에 없는 승차장", "모르는 승차장", "승차장 중복", "예측 중복", "구간이 다름", "구간 중복", "구간 없음", "지난 구간"])
def test_a_forecast_that_does_not_fit_holds_the_plan(given, known, reason):
    with pytest.raises(AllocationUnavailable, match=reason):
        allocate(given, NEXT, known, [], 3)


@pytest.mark.parametrize("per_taxi, max_count", [
    (0, 10), (-1, 10), (float("nan"), 10), (float("inf"), 10), (True, 10), ("3", 10), (None, 10), (3, -1), (3, 1.5), (3, True), (3, None)])
def test_invalid_settings_hold_the_plan(per_taxi, max_count):
    with pytest.raises(AllocationUnavailable, match="INPUT_INVALID"):
        plan([9], [], zones(1, max_count=max_count), per_taxi)


def test_input_order_does_not_matter_and_inputs_are_kept():
    given, known, vehicles = forecast(27, 12, 9), zones(), fleet(7, A=2, C=1)
    before = copy.deepcopy((given, known, vehicles))
    result = allocate(given, NEXT, known, vehicles, 3)
    assert (given, known, vehicles) == before
    given["zones"].reverse()
    assert allocate(given, NEXT, known[::-1], vehicles[::-1], 3) == result and column(result, "zone_id") == ["A", "B", "C"]


def test_sample_values_from_the_forecast_example_not_a_live_integration():
    """PR #501 예시의 승차장 값 일부다. 9.2와 실제로 연동한 것이 아니다."""
    example = {"computed_at": NOW, "zones": [
        {"pickup_zone_id": i, "buckets": [{"from": "2026-12-24T12:00:00Z", "taxi_people": 0}, {"from": NEXT, "taxi_people": n}]}
        for i, n in zip("ABC", (9, 8, 8))]}
    for start, sent in (("2026-12-24T12:00:00Z", [0, 0, 0]), (NEXT, [3, 3, 3])):
        assert column(allocate(example, start, zones(), fleet(30), 3), "new_count") == sent


@pytest.mark.parametrize("computed_at", [
    "2026-12-24T12:25:00+00:60", "2026-12-24T12:02:00+00:00", "2026-12-24T12:02:00.000Z", "2026-12-24 12:02:00Z",
    "2026-13-24T12:02:00Z", "2026-12-24T24:00:00Z"])
def test_only_the_server_time_notation_is_accepted(computed_at):
    with pytest.raises(AllocationUnavailable, match="FORECAST_INVALID"):
        allocate(changed(lambda f: f.update(computed_at=computed_at)), NEXT, zones(2), [], 3)


@pytest.mark.parametrize("start", ["2026-12-24T12:10:00.000Z", "2026-12-24T12:11:00Z", "2026-12-24T12:10:30Z"],
                         ids=["같은 순간의 다른 표기", "10분 단위가 아닌 분", "초가 남음"])
def test_a_bucket_off_the_ten_minute_grid_holds_the_plan(start):
    given = changed(lambda f: [z["buckets"].append({"from": start, "taxi_people": 27}) for z in f["zones"]])
    with pytest.raises(AllocationUnavailable, match="FORECAST_INVALID"):
        allocate(given, NEXT, zones(2), [], 3)


@pytest.mark.parametrize("known, vehicles", [
    ([Zone("A", 10, None)], []), ([Zone("A", 10, 0)], []), ([Zone("A", 10, "false")], []), ([Zone("", 10, False)], []),
    ([Zone(None, 10, False)], []), ([Zone("A", 10, False), Zone(1, 10, False)], []), ([Zone("A", 10, False)], [Vehicle(None, None)]),
    ([Zone("A", 10, False)], [Vehicle("", "A")]), ([Zone("A", 10, False)], [Vehicle(1, None)])],
    ids=["통제 None", "통제 0", "통제 글", "빈 승차장 ID", "승차장 ID 없음", "승차장 ID 숫자", "차량 ID 없음", "빈 차량 ID", "차량 ID 숫자"])
def test_an_unclear_zone_or_vehicle_holds_the_plan(known, vehicles):
    with pytest.raises(AllocationUnavailable, match="INPUT_INVALID"):
        allocate(forecast(9), NEXT, known, vehicles, 3)


@pytest.mark.parametrize("known, vehicles", [
    ([Zone(" ", 10, False)], []), ([Zone("\t", 10, False)], []), ([Zone("A", 10, False)], [Vehicle(" ", None), Vehicle("  ", None)]),
    ([Zone("A", 10, False)], [Vehicle("\t\n", "A")])], ids=["공백 승차장 ID", "탭 승차장 ID", "공백 차량 ID", "탭 차량 ID"])
def test_a_blank_id_holds_the_plan(known, vehicles):
    with pytest.raises(AllocationUnavailable, match="INPUT_INVALID"):
        allocate(forecast(9), NEXT, known, vehicles, 3)


def test_iterators_give_the_same_plan_as_lists():
    given, known, vehicles = forecast(27, 12, 9), zones(), fleet(7, A=2)
    assert allocate(given, NEXT, iter(known), iter(vehicles), 3) == allocate(given, NEXT, known, vehicles, 3)


def test_short_supply_goes_to_the_zone_without_taxis_of_its_own():
    result = plan([27, 27], fleet(2, A=8))
    assert (column(result, "new_count"), result["unallocated_count"]) == ([0, 2], 0)
