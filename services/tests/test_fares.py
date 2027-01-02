"""요금 나누기. DB 없이 돈다."""

import random

import pytest

from fares.rules import (
    EarlyExit,
    Passenger,
    PoolParty,
    Segment,
    apply_cap,
    split_early_exits,
    split_fare,
    split_pool,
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


# --- 외부 동승: 제안과 같은 비율로 나눈다 (#600) ---

# 21:00 중형. 첫 일행 1명은 5,372m, 둘째 일행 2명은 11,500m. 제안은 7,049원과 11,487원이다
POOL_RIDERS = [
    Passenger("가", "A", 1, 2),
    Passenger("나", "B", 1, 3),
    Passenger("다", "B", 1, 3),
]
POOL_FEE = 5136
POOL = [
    PoolParty(8100, 7290, {"가": 7049}),
    PoolParty(13200, 11880, {"나": 5744, "다": 5743}),
]


def pool_segments(*fares, riders=POOL_RIDERS):
    return [
        Segment(
            str(i), i, i + 1, fare, sum(r.pickup <= i < r.dropoff for r in riders)
        )
        for i, fare in enumerate(fares, 1)
    ]


def check_pool(segments, riders, fee, parties):
    """저장할 때 지켜야 하는 것을 모두 본 뒤 {사람: 낼 금액}을 준다."""
    split, before, after, fees = split_pool(segments, riders, fee, parties)
    for s in segments:
        assert sum(split[s.segment_id].values()) == s.fare
        on_board = {r.ride_id for r in riders if r.pickup <= s.from_stop < r.dropoff}
        # 내린 사람의 몫은 꼭 필요할 때만 적고, 0원이면 적지 않는다
        assert on_board <= split[s.segment_id].keys()
        assert all(
            won > 0 or who in on_board for who, won in split[s.segment_id].items()
        )
    assert sum(before.values()) == sum(s.fare for s in segments) + fee
    assert sum(fees.values()) == fee
    for who in before:
        rode = sum(shares.get(who, 0) for shares in split.values())
        assert rode + fees[who] == before[who] >= after[who] >= 0
        assert min((s.get(who, 0) for s in split.values()), default=0) >= 0
        assert fees[who] >= 0
    for p in parties:
        owed, paid = (sum(t[who] for who in p.estimates) for t in (before, after))
        assert paid == (owed if p.cap is None else min(owed, p.cap))
    return after


def test_pool_pays_the_quoted_price_when_the_meter_agrees():
    args = pool_segments(8100, 5300), POOL_RIDERS, POOL_FEE, POOL
    assert check_pool(*args) == {"가": 7049, "나": 5744, "다": 5743}
    split, _, _, fees = split_pool(*args)
    assert split["2"] == {"나": 2650, "다": 2650}
    # 호출료도 같은 비율이다
    assert (fees["가"], fees["나"] + fees["다"]) == (1954, 3182)


@pytest.mark.parametrize(
    "fares, paid, support",
    [
        ((8505, 5565), (7290, 11880), 36),  # 5% 더
        ((8910, 5830), (7290, 11880), 706),  # 10% 더
        ((9720, 6360), (7290, 11880), 2046),  # 20% 더
        ((6480, 4240), (6030, 9826), 0),  # 20% 덜
    ],
)
def test_pool_follows_the_meter_within_the_cap(fares, paid, support):
    after = check_pool(pool_segments(*fares), POOL_RIDERS, POOL_FEE, POOL)
    assert (after["가"], after["나"] + after["다"]) == paid
    assert sum(fares) + POOL_FEE - sum(after.values()) == support


def test_missing_member_is_paid_by_the_same_party():
    riders = POOL_RIDERS[:2]
    parties = [POOL[0], PoolParty(13200, 11880, {"나": 5744})]
    segments = pool_segments(8100, 5300, riders=riders)
    assert check_pool(segments, riders, POOL_FEE, parties) == {
        "가": 7049,
        "나": 11487,
    }


@pytest.mark.parametrize("fares", [(4800, 8600), (4800, 12600), (0, 13400)])
def test_early_exit_keeps_the_quoted_ratio(fares):
    """첫 일행이 먼저 내려도 비율은 같다. 뒤 구간이 길면 그 구간에 내린 사람의 몫을 적는다."""
    parties = [PoolParty(p.solo, None, p.estimates) for p in POOL]
    after = check_pool(pool_segments(*fares), POOL_RIDERS, POOL_FEE, parties)
    whole = sum(fares) + POOL_FEE
    assert after["가"] == -(-whole * 8100 // 21300)


def test_last_rider_gives_up_the_fee_before_others_pay_for_the_segment():
    riders = [Passenger("a", "A", 1, 2), Passenger("b", "B", 1, 3)]
    parties = [PoolParty(10000, None, {"a": 1}), PoolParty(10000, None, {"b": 1})]
    for fares, split, fees in [
        ((6000, 4000), {"1": {"a": 5000, "b": 1000}, "2": {"b": 4000}}, (1000, 1000)),
        ((4500, 5500), {"1": {"a": 4500, "b": 0}, "2": {"b": 5500}}, (1500, 500)),
        ((3000, 7000), {"1": {"a": 3000, "b": 0}, "2": {"b": 6000, "a": 1000}}, (2000, 0)),
    ]:
        segments = pool_segments(*fares, riders=riders)
        assert list(check_pool(segments, riders, 2000, parties).values()) == [6000, 6000]
        found, _, _, paid = split_pool(segments, riders, 2000, parties)
        assert (found, tuple(paid.values())) == (split, fees)


def test_pool_split_always_adds_up():
    rand = random.Random(600)
    for _ in range(3000):
        stops = rand.randint(1, 3)
        riders, parties = [], []
        for p in range(2):
            people = [f"{p}-{i}" for i in range(rand.randint(1, 2))]
            riders += [
                Passenger(who, str(p), 1, rand.randint(2, stops + 1)) for who in people
            ]
            cap = rand.choice([None, rand.randint(0, 20000)])
            estimates = {who: rand.randint(1, 15000) for who in people}
            parties.append(PoolParty(rand.randint(1, 40000), cap, estimates))
        # 마지막 지점까지 탄 사람이 있어야 한다
        riders[0] = Passenger(riders[0].ride_id, "0", 1, stops + 1)
        fares = [rand.choice([0, rand.randint(1, 20000)]) for _ in range(stops)]
        fee = rand.choice([0, rand.randint(1, 8000)])
        check_pool(pool_segments(*fares, riders=riders), riders, fee, parties)
