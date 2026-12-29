"""요금 나누기 계산. DB도 네트워크도 쓰지 않는다. 금액은 모두 원 단위 정수다.

사람은 항상 먼저 신청한 순서로 받는다. 똑같이 나누고 남은 1원은 앞사람부터 낸다.
"""

from collections.abc import Hashable
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Segment:
    """승하차 지점 사이의 한 구간.

    from_stop과 to_stop은 운행 안에서 몇 번째 지점인지다.
    """

    segment_id: str
    from_stop: int
    to_stop: int
    fare: int
    rider_count: int


@dataclass(frozen=True)
class Passenger:
    ride_id: str
    party_id: str
    pickup: int
    dropoff: int


@dataclass(frozen=True)
class EarlyExit:
    """같이 타다가 예정보다 먼저 내린 기록.

    planned는 원래 내릴 지점, estimate는 호출할 때 동의한 1인 예상액(모르면 None)이다.
    """

    planned: int | None
    estimate: int | None


def split_fare(fare: int, people: list) -> dict:
    """10,000원을 3명이 나누면 3334, 3333, 3333. 합은 항상 fare와 같다."""
    share, left = divmod(fare, len(people))
    return {person: share + (1 if i < left else 0) for i, person in enumerate(people)}


def apply_cap(amounts: dict[Hashable, int], cap: int | None) -> dict:
    """합이 상한을 넘으면 원래 비율대로 줄여 합을 상한에 맞춘다.

    넘은 만큼은 서비스가 낸다.
    """
    total = sum(amounts.values())
    if cap is None or total <= cap:
        return dict(amounts)
    parts = {who: divmod(amount * cap, total) for who, amount in amounts.items()}
    left = cap - sum(share for share, _ in parts.values())
    # 버린 소수가 큰 사람부터. 같으면 먼저 신청한 사람
    first = sorted(parts, key=lambda who: -parts[who][1])[:left]
    return {who: share + (who in first) for who, (share, _) in parts.items()}


def find_passengers_in(segment: Segment, riders: list[Passenger]) -> list[Passenger]:
    return [
        r
        for r in riders
        if r.pickup <= segment.from_stop and segment.to_stop <= r.dropoff
    ]


def split_trip(
    segments: list[Segment], riders: list[Passenger]
) -> dict[str, dict[str, int]]:
    """{구간: {사람: 몫}}. 구간마다 그때 타고 있던 사람끼리만 나눈다."""
    result = {}
    for segment in segments:
        on_board = [r.ride_id for r in find_passengers_in(segment, riders)]
        if len(on_board) != segment.rider_count:
            raise ValueError(
                f"{segment.segment_id}: 기록된 인원 {segment.rider_count}명과 승하차"
                f" 기록 {len(on_board)}명이 다릅니다"
            )
        if segment.fare and not on_board:
            raise ValueError(f"{segment.segment_id}: 요금은 있는데 탄 사람이 없습니다")
        result[segment.segment_id] = (
            split_fare(segment.fare, on_board) if on_board else {}
        )
    return result


def split_early_exits(
    segments: list[Segment], riders: list[Passenger], exits: dict[str, EarlyExit]
) -> tuple[dict, dict]:
    """먼저 내린 사람도 원래 목적지까지 간 만큼 내게 나눈다.

    ({구간: {사람: 똑같이 나눈 몫}}, {구간: {사람: 내린 뒤에 더 내는 돈}})

    차가 원래 목적지에 들렀으면 거기까지 타고 있던 것으로 본다. 들르지 않았으면
    예상액에서 모자란 만큼을 뒤 구간에서 먼저 내고,
    나머지를 타고 있는 사람이 나눈다. 뒤 구간이 없거나 예상액을 모르면 실제로 탄 구간만
    낸다.
    구간마다 합은 미터 금액과 같다. 기록이 맞는지는 split_trip으로 먼저 확인한다.
    """
    dropoff = {r.ride_id: r.dropoff for r in riders}
    for who, e in exits.items():
        if who not in dropoff or e.planned is None or e.planned < dropoff[who]:
            raise ValueError(f"{who}: 먼저 내린 기록이 승하차 기록과 맞지 않습니다")
    visited = {s.to_stop for s in segments}
    stayed = [
        (
            replace(r, dropoff=exits[r.ride_id].planned)
            if r.ride_id in exits and exits[r.ride_id].planned in visited
            else r
        )
        for r in riders
    ]
    estimates = {
        who: exits[who].estimate
        for who in dropoff
        if who in exits
        and exits[who].planned not in visited
        and exits[who].estimate is not None
    }
    split, extras, paid = {}, {}, dict.fromkeys(dropoff, 0)
    for segment in segments:
        owed = {
            who: won - paid[who]
            for who, won in estimates.items()
            if dropoff[who] <= segment.from_stop and won > paid[who]
        }
        # 모자란 돈이 구간 요금보다 많으면 비율대로
        extra = {who: won for who, won in apply_cap(owed, segment.fare).items() if won}
        payers = [r.ride_id for r in find_passengers_in(segment, stayed)]
        shares = (
            split_fare(segment.fare - sum(extra.values()), payers) if payers else {}
        )
        for who, won in (*extra.items(), *shares.items()):
            paid[who] += won
        split[segment.segment_id], extras[segment.segment_id] = shares, extra
    return split, extras
