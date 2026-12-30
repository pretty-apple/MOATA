"""승차장별로 미리 보낼 택시 대수를 계산한다 (#498). 받은 자료만 계산하고 조회·저장은 하지 않는다.

대수만 정하고 차량은 고르지 않는다. 근거가 모자라면 0이나 앞 값으로 채우지 않고 보류한다.
"""
import math
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import NamedTuple

BUCKET = timedelta(minutes=10)
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)  # 서버의 표기(core.http.utc_z)


class AllocationUnavailable(ValueError):
    """계산할 근거가 모자라거나 어긋난다. 0대라는 결과와 다르다."""


class Zone(NamedTuple):
    zone_id: str
    max_count: int
    is_closed: bool


class Vehicle(NamedTuple):
    vehicle_id: str
    zone_id: str | None  # 대기하거나, 수락하고 가는 중이거나, 응답을 기다리는 승차장. None이면 새로 보낼 수 있다


def _is_count(value) -> bool:
    return type(value) is int and value >= 0


def _is_id(value) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _time(value) -> datetime:
    """같은 순간이 다른 글로 적히면 구간 중복을 놓쳐 한 가지 표기만 받는다."""
    if not (isinstance(value, str) and TIME.fullmatch(value)):
        raise AllocationUnavailable("FORECAST_INVALID")
    try:
        return datetime.fromisoformat(value)
    except ValueError as e:
        raise AllocationUnavailable("FORECAST_INVALID") from e


def _per_taxi(value) -> Fraction:
    if isinstance(value, (int, float, Decimal, Fraction)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return Fraction(str(value))
    raise AllocationUnavailable("INPUT_INVALID")


def _read(forecast: Mapping) -> tuple[datetime, list[tuple[str, list[tuple[str, int]]]]]:
    """(계산 시각, [(승차장, [(구간 시작, 인원)])]). sessions는 이미 zones에 합쳐져 있어 읽지 않는다."""
    try:
        computed_at = _time(forecast["computed_at"])
        found = [(z["pickup_zone_id"], [(b["from"], b["taxi_people"]) for b in z["buckets"]]) for z in forecast["zones"]]
    except (KeyError, TypeError) as e:
        raise AllocationUnavailable("FORECAST_INVALID") from e
    for zone_id, buckets in found:
        if not isinstance(zone_id, str):
            raise AllocationUnavailable("FORECAST_INVALID")
        for start, people in buckets:
            at = _time(start)
            if at.minute % 10 or at.second or not _is_count(people):
                raise AllocationUnavailable("FORECAST_INVALID")
    return computed_at, found


def _demand(forecast: Mapping, bucket_from: str, zone_ids: list[str]) -> tuple[str, dict[str, int]]:
    """(계산 시각 글, {승차장: bucket_from 구간의 인원})."""
    computed_at, found = _read(forecast)
    if sorted(i for i, _ in found) != zone_ids or len(set(zone_ids)) != len(zone_ids):
        raise AllocationUnavailable("ZONES_MISMATCH")
    starts = [sorted(start for start, _ in buckets) for _, buckets in found]
    if any(s != starts[0] or len(set(s)) != len(s) for s in starts):
        raise AllocationUnavailable("BUCKETS_MISMATCH")
    if not starts or bucket_from not in starts[0]:
        raise AllocationUnavailable("BUCKET_MISSING")
    if _time(bucket_from) + BUCKET <= computed_at:
        raise AllocationUnavailable("BUCKET_PASSED")
    return forecast["computed_at"], {i: dict(buckets)[bucket_from] for i, buckets in found}


def _held(vehicles: Iterable[Vehicle], zone_ids: list[str]) -> dict[str, str | None]:
    """{차량: 승차장}. 같은 차가 여러 번 나와도 한 대다."""
    held: dict[str, str | None] = {}
    for vehicle_id, zone_id in vehicles:
        if held.setdefault(vehicle_id, zone_id) != zone_id or zone_id not in (None, *zone_ids):
            raise AllocationUnavailable("VEHICLES_CONFLICT")
    return held


def _share(targets: dict[str, int], existing: dict[str, int], free: int) -> dict[str, int]:
    """{승차장: 새로 보낼 대수}. 한 대씩 목표를 가장 덜 채운 곳, 같으면 더 많이 모자란 곳, 그다음 zone_id 순서로 준다.

    공급이 모자랄 때의 규칙은 확정 전이라 여기서만 정한다.
    """
    sent = dict.fromkeys(targets, 0)
    for _ in range(free):
        short = [i for i in targets if existing[i] + sent[i] < targets[i]]
        if not short:
            break
        sent[min(short, key=lambda i: (Fraction(existing[i] + sent[i], targets[i]), existing[i] + sent[i] - targets[i], i))] += 1
    return sent


def allocate(forecast: Mapping, bucket_from: str, zones: list[Zone], vehicles: list[Vehicle], people_per_taxi) -> dict:
    """bucket_from 구간의 수요에 맞춰 승차장마다 더 보낼 대수를 준다. 기존 차는 회수하거나 옮기지 않는다.

    forecast는 수요 예측 응답(#496)이고 vehicles에는 운행 중처럼 쓸 수 없는 차를 넣지 않는다.
    """
    zones, vehicles = list(zones), list(vehicles)  # 여러 번 훑는다. 반복자를 받으면 두 번째에는 비어 0대가 된다
    per_taxi = _per_taxi(people_per_taxi)
    if not (all(_is_id(z.zone_id) and _is_count(z.max_count) and type(z.is_closed) is bool for z in zones)
            and all(_is_id(v.vehicle_id) for v in vehicles)):
        raise AllocationUnavailable("INPUT_INVALID")
    zones = sorted(zones, key=lambda z: z.zone_id)
    zone_ids = [z.zone_id for z in zones]
    computed_at, people = _demand(forecast, bucket_from, zone_ids)
    held = _held(vehicles, zone_ids)

    needed = {i: math.ceil(people[i] / per_taxi) for i in zone_ids}
    existing = {i: sum(at == i for at in held.values()) for i in zone_ids}
    free = sum(at is None for at in held.values())
    sent = _share({z.zone_id: 0 if z.is_closed else min(needed[z.zone_id], z.max_count) for z in zones}, existing, free)
    return {"computed_at": computed_at, "bucket_from": bucket_from, "people_per_taxi": people_per_taxi, "total_count": len(held),
            "unallocated_count": free - sum(sent.values()),
            "zones": [{"zone_id": z.zone_id, "taxi_people": people[z.zone_id], "max_count": z.max_count, "is_closed": z.is_closed,
                       "needed_count": needed[z.zone_id], "existing_count": existing[z.zone_id], "new_count": sent[z.zone_id],
                       "short_count": max(0, needed[z.zone_id] - existing[z.zone_id] - sent[z.zone_id]),
                       "is_over_max": existing[z.zone_id] > z.max_count} for z in zones]}
