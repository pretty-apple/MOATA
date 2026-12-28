"""요금 나누기. DB 없이 돈다."""

import random

import pytest

from fares.rules import (
    EarlyExit,
    Passenger,
    Segment,
    apply_cap,
    split_early_exits,
    split_fare,
    split_trip,
)


def test_remainder_goes_to_the_first():
    assert split_fare(18000, ["민지", "윤서", "지호"]) == {
        "민지": 6000,
        "윤서": 6000,
        "지호": 6000,
    }
    assert split_fare(10000, ["민지", "윤서", "지호"]) == {
        "민지": 3334,
        "윤서": 3333,
        "지호": 3333,
    }
    assert split_fare(10001, ["민지", "윤서", "지호"]) == {
        "민지": 3334,
        "윤서": 3334,
        "지호": 3333,
    }


def test_everyone_pays_only_for_the_ride():
    segments = [
        Segment("1", 1, 2, 18000, 3),
        Segment("2", 2, 3, 6000, 2),
        Segment("3", 3, 4, 1000, 1),
    ]
    riders = [
        Passenger("민지", "a", 1, 2),
        Passenger("윤서", "b", 1, 3),
        Passenger("지호", "c", 1, 4),
    ]
    split = split_trip(segments, riders)
    assert {
        r.ride_id: sum(s.get(r.ride_id, 0) for s in split.values()) for r in riders
    } == {"민지": 6000, "윤서": 9000, "지호": 10000}
    # 중간에 타면 앞 구간은 내지 않는다
    late = [
        riders[0],
        riders[1],
        Passenger("지호", "c", 2, 4),
    ]
    assert split_trip([Segment("1", 1, 2, 18000, 2), *segments[1:]], late)["1"] == {
        "민지": 9000,
        "윤서": 9000,
    }


def test_cap_keeps_the_ratio():
    assert (
        apply_cap({"a": 6000, "b": 9000}, None)
        == apply_cap({"a": 6000, "b": 9000}, 15000)
        == {"a": 6000, "b": 9000}
    )
    assert apply_cap({"a": 6000, "b": 9000}, 10000) == {"a": 4000, "b": 6000}
    assert apply_cap({"a": 5000, "b": 5000, "c": 5000}, 10000) == {
        "a": 3334,
        "b": 3333,
        "c": 3333,
    }
    # 0.67과 1.33: 버린 소수가 큰 a가 1원을 더 낸다
    assert apply_cap({"a": 1, "b": 2}, 2) == {
        "a": 1,
        "b": 1,
    }
    assert apply_cap({"a": 100, "b": 0}, 0) == {"a": 0, "b": 0}


def test_no_won_is_lost():
    rng = random.Random(0)
    for _ in range(5000):
        people = list(range(rng.randint(1, 8)))
        fare = rng.randint(0, 200_000)
        shares = split_fare(fare, people)
        assert (
            sum(shares.values()) == fare
            and max(shares.values()) - min(shares.values()) <= 1
        )
        amounts, cap = (
            {p: rng.randint(0, 50_000) for p in people},
            rng.randint(0, 200_000),
        )
        after = apply_cap(amounts, cap)
        assert sum(after.values()) == min(cap, sum(amounts.values())) and all(
            0 <= after[p] <= amounts[p] for p in people
        )


def test_records_that_disagree_are_refused():
    with pytest.raises(ValueError, match="다릅니다"):
        split_trip([Segment("1", 1, 2, 1000, 2)], [Passenger("a", "p", 1, 2)])
    with pytest.raises(ValueError, match="탄 사람이 없습니다"):
        split_trip([Segment("1", 1, 2, 1000, 0)], [])


# --- 먼저 내린 사람 (설정으로 켜기 전에는 쓰지 않는다) ---


def total(*tables):
    out = {}
    for shares in (s for table in tables for s in table.values()):
        for who, won in shares.items():
            out[who] = out.get(who, 0) + won
    return out


def early(
    fares, exits, riders=(("민지", 1), ("윤서", 3), ("지호", 4)), stops=(0, 1, 3, 4)
):
    """민지는 2번에서 내리려다 1번에서 내렸고, 차는 2번에 들르지 않았다."""
    people = [Passenger(who, who, 0, last) for who, last in riders]
    segments = [
        Segment(str(i), a, b, fare, sum(last >= b for _, last in riders))
        for i, (a, b, fare) in enumerate(zip(stops, stops[1:], fares))
    ]
    split_trip(segments, people)
    return total(
        *split_early_exits(
            segments, people, {who: EarlyExit(*e) for who, e in exits.items()}
        )
    )


def test_early_exit_does_not_raise_the_others():
    # 원래대로 갔으면 민지 6000, 윤서 9000, 지호 10000. 탄 구간만 받으면 4000, 10000,
    # 11000이 된다
    assert early((12000, 12000, 1000), {"민지": (2, 6000)}) == {
        "민지": 6000,
        "윤서": 9000,
        "지호": 10000,
    }
    # 덜 달린 만큼 남은 사람이 덜 낸다
    assert early((12000, 10000, 1000), {"민지": (2, 6000)}) == {
        "민지": 6000,
        "윤서": 8000,
        "지호": 9000,
    }


def test_early_exit_when_the_car_still_visits_the_stop():
    # 윤서도 2번에서 내려서 차가 들렀다. 예상액 대신 거기까지의 미터 금액을 나눈다
    paid = early(
        (12000, 6000, 1000),
        {"민지": (2, 9999)},
        riders=(("민지", 1), ("윤서", 2), ("지호", 3)),
        stops=(0, 1, 2, 3),
    )
    assert paid == {"민지": 6000, "윤서": 6000, "지호": 7000}


def test_early_exit_never_collects_more_than_the_meter():
    everyone = (("민지", 1), ("윤서", 1), ("지호", 1))
    assert early(
        (12000,),
        {"민지": (2, 6000), "윤서": (3, 9000), "지호": (4, 10000)},
        everyone,
        (0, 1),
    ) == dict.fromkeys(("민지", "윤서", "지호"), 4000)
    # 예상액을 모르면 탄 구간만
    assert early((12000, 12000, 1000), {"민지": (2, None)}) == {
        "민지": 4000,
        "윤서": 10000,
        "지호": 11000,
    }
    # 이미 예상액보다 많이 냈다
    assert early((12000, 12000, 1000), {"민지": (2, 3000)}) == {
        "민지": 4000,
        "윤서": 10000,
        "지호": 11000,
    }
    # 모자란 돈(6000과 2000)이 남은 구간(1000)보다 많으면 비율대로 낸다
    assert early(
        (12000, 1000),
        {"민지": (2, 10000), "윤서": (3, 6000)},
        (("민지", 1), ("윤서", 1), ("지호", 4)),
        (0, 1, 4),
    ) == {"민지": 4750, "윤서": 4250, "지호": 4000}


def test_wrong_early_exit_is_refused():
    for wrong in (
        {"민지": (None, 6000)},
        {"민지": (0, 6000)},
        {"없는 사람": (2, 6000)},
    ):
        with pytest.raises(ValueError, match="먼저 내린 기록"):
            early((12000, 12000, 1000), wrong)


def test_early_exit_holds_for_any_trip():
    rng = random.Random(0)
    for _ in range(5000):
        stops = sorted(rng.sample(range(1, 12), rng.randint(1, 5)))
        riders = [
            Passenger(str(i), str(i), 0, rng.choice(stops))
            for i in range(rng.randint(1, 5))
        ]
        stops = [0, *(s for s in stops if s <= max(r.dropoff for r in riders))]
        segments = [
            Segment(
                str(b),
                a,
                b,
                rng.randint(0, 30_000),
                sum(r.dropoff >= b for r in riders),
            )
            for a, b in zip(stops, stops[1:])
        ]
        exits = {
            r.ride_id: EarlyExit(
                rng.randint(r.dropoff, 12), rng.choice((None, rng.randint(0, 40_000)))
            )
            for r in riders
            if rng.random() < 0.4
        }
        split, extras = split_early_exits(segments, riders, exits)
        for s in segments:
            assert (
                sum(split[s.segment_id].values()) + sum(extras[s.segment_id].values())
                == s.fare
            )
            assert not split[s.segment_id].keys() & extras[s.segment_id].keys()
        ridden, paid = total(split_trip(segments, riders)), total(split, extras)
        for r in riders:
            if r.ride_id not in exits:
                # 남은 사람은 이 규칙 때문에 더 내지 않는다
                assert paid[r.ride_id] <= ridden[r.ride_id]
            elif exits[r.ride_id].planned not in stops:
                assert paid[r.ride_id] <= max(
                    ridden[r.ride_id], exits[r.ride_id].estimate or 0
                )
