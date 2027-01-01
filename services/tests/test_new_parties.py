from datetime import datetime, timedelta, timezone
from itertools import permutations

import pytest

from prediction.new_parties import predict

AS_OF = datetime(2026, 10, 1, 11, 5, tzinfo=timezone.utc)
MINUTE, TICK = timedelta(minutes=1), timedelta(microseconds=1)
STARTS = [AS_OF + MINUTE * m for m in (10, 15, 20)]
HERE, THERE = "다사62254600", "다사62254625"
CELLS = [(start, origin) for start in STARTS for origin in (HERE, THERE)]
PROFILE = {"app_share": 0.5, "party_weights": [1, 1, 1, 1], "pool_rate": 0.5}


def make_ctx(**profile):
    return {"forecast_id": "fc-1", "event_venue_id": "ev-1", "as_of": AS_OF, "starts": list(STARTS),
            "origins": [HERE, THERE], "profiles": {**PROFILE, **profile}}


def make_call(call_id="real-1", **changes):
    call = {"call_id": call_id, "parent_call_id": None, "requested_at": AS_OF - MINUTE, "leaves_at": STARTS[0],
            "origin": HERE, "size": 2, "status": "REQUESTED", **changes}
    return {"first_requested_at": call["requested_at"], **call}


def find_deducted(calls):
    """칸마다 앱 인원 10명에서 줄어든 인원. 줄지 않은 칸은 뺀다."""
    result = predict(make_ctx(), dict.fromkeys(CELLS, 20), calls)
    lost = {cell: 10 - sum(p["size"] for p in parties) for cell, parties in result.items()}
    return {cell: n for cell, n in lost.items() if n}


def test_makes_only_id_size_and_pool():
    result = predict(make_ctx(), dict.fromkeys(CELLS, 20), [])
    assert list(result) == CELLS
    for parties in result.values():
        assert [(p["size"], p["pool"]) for p in parties] == [(1, True), (2, True), (3, False), (4, False)]
        assert all(p.keys() == {"id", "size", "pool"} and type(p["size"]) is int and type(p["pool"]) is bool for p in parties)
    ids = [p["id"] for parties in result.values() for p in parties]
    assert len(set(ids)) == len(ids) == 24 and all(i.startswith("fc-1:") for i in ids)


@pytest.mark.parametrize("weights", [[1, 1, 1, 1], [0.7, 0.2, 0.06, 0.04], [0, 1, 0, 0], [0, 0, 0, 0.1]])
def test_keeps_every_person(weights):
    for people in range(80):
        parties = predict(make_ctx(app_share=1, party_weights=weights), {CELLS[0]: people}, [])[CELLS[0]]
        assert sum(p["size"] for p in parties) == people
        assert all(1 <= p["size"] <= 4 for p in parties)


@pytest.mark.parametrize("people, share, expected", [
    (50, 0.29, 15), (25, 0.58, 15), (49, 0.29, 14), (50, 0.28, 14), (3, 0, 0), (3, 1, 3), (50_000, 1e-05, 1),
    (1, 0.49999999999999994, 0), (1, 0.5, 1)])
def test_shares_round_half_up_exactly(people, share, expected):
    """부동소수점이면 50 × 0.29는 14.5보다 작고, 0.49999999999999994 + 0.5는 1이 된다."""
    parties = predict(make_ctx(app_share=share), {CELLS[0]: people}, [])[CELLS[0]]
    assert sum(p["size"] for p in parties) == expected
    alone = make_ctx(app_share=1, party_weights=[1, 0, 0, 0], pool_rate=share)  # 한 명씩이라 팀 수 = 인원
    parties = predict(alone, {CELLS[0]: people}, [])[CELLS[0]]
    assert len(parties) == people and sum(p["pool"] for p in parties) == expected


def test_unknown_is_not_zero():
    result = predict(make_ctx(), {CELLS[0]: 0, CELLS[1]: None}, [])
    assert result[CELLS[0]] == []
    assert result[CELLS[1]] is None and result[CELLS[2]] is None


@pytest.mark.parametrize("at, expected", [(AS_OF - TICK, 2), (AS_OF, 2), (AS_OF + TICK, 0)])
def test_first_request_boundary(at, expected):
    assert find_deducted([make_call(requested_at=at)]).get(CELLS[0], 0) == expected


@pytest.mark.parametrize("leaves_at, start", [
    (STARTS[0] - TICK, None), (STARTS[0], STARTS[0]), (STARTS[1] - TICK, STARTS[0]), (STARTS[1], STARTS[1]),
    (STARTS[2] + 5 * MINUTE - TICK, STARTS[2]), (STARTS[2] + 5 * MINUTE, None)])
def test_leaving_time_boundary(leaves_at, start):
    assert find_deducted([make_call(leaves_at=leaves_at)]) == ({(start, HERE): 2} if start else {})


def test_converted_call_counts_once_in_any_order():
    """기준 시각까지 전환된 일행은 마지막 호출의 위치와 인원으로 한 번만 뺀다."""
    first = AS_OF - 3 * MINUTE
    calls = [
        make_call("a", requested_at=first, status="UNMATCHED"),
        make_call("b", parent_call_id="a", first_requested_at=first, status="CANCELED"),
        make_call("c", parent_call_id="b", first_requested_at=first, requested_at=AS_OF, status="CONFIRMED",
                  size=3, origin=THERE, leaves_at=STARTS[1]),
        make_call("d", size=1),
    ]
    for order in permutations(calls):
        assert find_deducted(order) == {(STARTS[1], THERE): 3, (STARTS[0], HERE): 1}


@pytest.mark.parametrize("at, expected", [
    (AS_OF, {(STARTS[1], THERE): 3}), (AS_OF + TICK, {(STARTS[0], HERE): 2})])
def test_child_after_as_of_is_ignored(at, expected):
    """기준 시각 뒤에 온 자식은 아직 모르는 미래다. 그때 유효한 부모의 위치와 인원으로 뺀다."""
    calls = [
        make_call("a", requested_at=AS_OF, size=2),
        make_call("b", parent_call_id="a", first_requested_at=AS_OF, requested_at=at, size=3, origin=THERE,
                  leaves_at=STARTS[1]),
    ]
    assert find_deducted(calls) == find_deducted(calls[::-1]) == expected


def test_active_parent_and_child_are_one_party():
    """같은 시각에 이어졌으면 더 나중 단계인 자식을 쓴다."""
    calls = [make_call("z", size=1), make_call("a", parent_call_id="z", size=2, status="PROVISIONAL")]
    assert find_deducted(calls) == find_deducted(calls[::-1]) == {CELLS[0]: 2}


def test_pooled_parties_count_separately_and_duplicates_once():
    one, two = make_call("a", size=1, status="CONFIRMED"), make_call("b", size=2, status="CONFIRMED")
    assert find_deducted([one, two, dict(one)]) == {CELLS[0]: 3}


@pytest.mark.parametrize("status", ["BOARDED", "COMPLETED", "CANCELED", "NO_SHOW", "UNMATCHED"])
def test_ended_call_is_not_deducted(status):
    assert find_deducted([make_call(status=status, leaves_at=None)]) == {}


def test_call_outside_the_grid_is_not_deducted():
    assert find_deducted([make_call(origin="다사62004600")]) == {}


def test_more_known_than_expected_leaves_nothing_and_hides_calls():
    calls = [make_call(f"real-{i}", size=4) for i in range(3)]
    result = predict(make_ctx(), dict.fromkeys(CELLS, 20), calls)
    assert result[CELLS[0]] == []
    assert "real-" not in str(result)


@pytest.mark.parametrize("name, value", [
    *((name, value) for name in ("app_share", "pool_rate") for value in (None, True, "0.5", -0.1, 1.1, float("nan"))),
    *(("party_weights", value) for value in (None, [1, 1, 1], [0, 0, 0, 0], [1, 1, 1, -1], [1, 1, 1, True],
                                             [1, 1, 1, float("nan")], [1, 1, 1, float("inf")]))])
def test_rejects_bad_profile(name, value):
    with pytest.raises(ValueError, match="^PARTY_PROFILE$"):
        predict(make_ctx(**{name: value}), {}, [])


@pytest.mark.parametrize("name, value, code", [
    ("forecast_id", "", "FORECAST_ID"), ("as_of", AS_OF.replace(tzinfo=None), "AS_OF"), ("starts", STARTS[:2], "STARTS"),
    ("starts", [STARTS[0], STARTS[2], STARTS[1]], "STARTS"), ("origins", [HERE, HERE], "ORIGINS"), ("profiles", None, "PARTY_PROFILE")])
def test_rejects_bad_context(name, value, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        predict({**make_ctx(), name: value}, {}, [])


@pytest.mark.parametrize("ctx", [None, [], "ctx", 1])
def test_rejects_context_that_is_not_a_dict(ctx):
    with pytest.raises(ValueError, match="^CONTEXT$"):
        predict(ctx, {}, [])


@pytest.mark.parametrize("as_of, minutes", [
    (AS_OF, 10), (AS_OF - TICK, 10), (AS_OF - 5 * MINUTE + TICK, 10), (AS_OF + TICK, 15), (AS_OF + MINUTE, 15),
    (AS_OF.astimezone(timezone(timedelta(hours=9))), 10)])
def test_first_start_is_ten_minutes_later_rounded_up(as_of, minutes):
    """minutes는 11:05부터 센 올바른 첫 구간이다. 앞뒤로 1분이나 한 구간만 어긋나도 거부한다."""
    def run(shift):
        first = AS_OF + MINUTE * (minutes + shift)
        return predict({**make_ctx(), "as_of": as_of, "starts": [first + 5 * MINUTE * i for i in range(3)]}, {}, [])

    assert len(run(0)) == 6
    for shift in (-5, -1, 1, 5):
        with pytest.raises(ValueError, match="^STARTS$"):
            run(shift)


@pytest.mark.parametrize("taxi_people, code", [
    ({CELLS[0]: True}, "TAXI_PEOPLE"), ({CELLS[0]: 1.0}, "TAXI_PEOPLE"), ({CELLS[0]: -1}, "TAXI_PEOPLE"),
    ({(AS_OF, HERE): 1}, "TAXI_CELL"), (None, "TAXI_CELL")])
def test_rejects_bad_taxi_people(taxi_people, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        predict(make_ctx(), taxi_people, [])


@pytest.mark.parametrize("calls, code", [
    (None, "CALLS"),
    ([make_call(size=True)], "CALL_SIZE"), ([make_call(size=0)], "CALL_SIZE"), ([make_call(size=5)], "CALL_SIZE"),
    ([make_call(status="WAITING")], "CALL_STATUS"), ([make_call(origin=None)], "CALL_ORIGIN"), ([make_call(leaves_at=None)], "CALL_TIME"),
    ([make_call(requested_at=AS_OF.replace(tzinfo=None))], "CALL_TIME"), ([make_call(first_requested_at=AS_OF)], "CALL_TIME"),
    ([make_call("a"), make_call("b", parent_call_id="a", requested_at=AS_OF)], "CALL_TIME"),
    ([make_call(requested_at=AS_OF + TICK, first_requested_at=AS_OF)], "CALL_TIME"),
    ([make_call(parent_call_id=[])], "CALL_FIELDS"), ([make_call(status=[])], "CALL_STATUS"),
    ([make_call("b", parent_call_id="a", first_requested_at=AS_OF - 3 * MINUTE)], "CALL_CHAIN"),
    ([make_call(), make_call(size=3)], "CALL_DUPLICATE"), ([make_call(parent_call_id="gone")], "CALL_CHAIN"),
    ([make_call("a", parent_call_id="b"), make_call("b", parent_call_id="a")], "CALL_CHAIN"), ([{"call_id": "a"}], "CALL_FIELDS")])
def test_rejects_bad_calls(calls, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        predict(make_ctx(), {}, calls)
