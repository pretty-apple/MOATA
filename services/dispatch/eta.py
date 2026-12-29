"""기사가 승차 지점에 언제 닿는지 내비(C)에 묻는다. DB 트랜잭션 밖에서 부른다.

estimate(pickup, candidates, depart_at) -> 후보마다 한 행(받은 순서). 워커는 http_estimator(client),
지도를 읽은 API 프로세스는 service_estimator()로 만든다. 내비의 답을 확인하지 못한 후보는
TIMEOUT(시간 초과)이나 ERROR(그 밖)로 남긴다. 길이 없다(NO_ROUTE)는 뜻이 아니다.
"""
import asyncio
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta

import httpx
from pydantic import AwareDatetime, TypeAdapter, ValidationError

from core.http import utc_z
from navigation.graph import distance_meters
from navigation.schemas import Candidate, Pickup, PickupEta, PickupEtasIn

log = logging.getLogger("uvicorn.error")

PATH = "/internal/pickup-etas"
BATCH_SIZE = 30  # PickupEtasIn의 상한
LIMIT_SECONDS = 3  # 모든 묶음이 함께 쓴다
ID_KEYS = ("pickup_point_id", "driver_id", "vehicle_id")

_aware = TypeAdapter(AwareDatetime)
# 날짜T시:분:초와 시간대. pydantic과 fromisoformat은 숫자나 다른 구분자도 받아들여 먼저 모양을 본다
_ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)", re.ASCII)

Ask = Callable[[PickupEtasIn], Awaitable[list]]


class _BadAnswer(Exception):
    """200이 아니거나 읽을 수 없는 답. 사유만 담고 본문은 담지 않는다."""


def http_estimator(client: httpx.AsyncClient):
    """client는 내부 주소를 base_url로 둔 것. 여기서 닫지 않는다."""
    async def ask(body: PickupEtasIn) -> list:
        res = await client.post(PATH, json=body.model_dump(mode="json", exclude_none=True))
        if res.status_code != 200:
            raise _BadAnswer(f"HTTP {res.status_code}")
        try:
            rows = res.json()["results"]
        except (ValueError, KeyError, TypeError):
            raise _BadAnswer("BODY") from None
        if not isinstance(rows, list):
            raise _BadAnswer("BODY")
        return rows

    return _estimator(ask)


def service_estimator():
    """지도를 준비한 API 프로세스 전용. 워커가 지도를 읽지 않도록 여기서만 내비 서비스를 가져온다."""
    from navigation import service

    async def ask(body: PickupEtasIn) -> list:
        out = await service.estimate_pickup_etas(body)
        return [row.model_dump() for row in out.results]

    return _estimator(ask)


def _estimator(ask: Ask):
    async def estimate(pickup: Mapping, candidates: Sequence[Mapping], depart_at, *,
                       recheck_driver_id: str | None = None, deadline: float | None = None) -> list[dict]:
        """recheck_driver_id는 수락을 다시 확인할 기사. deadline은 time.monotonic() 기준의 상위 마감."""
        rows, batches = _plan(pickup, candidates, depart_at, recheck_driver_id)
        limit = time.monotonic() + LIMIT_SECONDS
        limit = limit if deadline is None else min(limit, deadline)
        failed = Counter()
        for body, asked in batches:
            answer, cause = None, "TIMEOUT"
            left = limit - time.monotonic()
            if left > 0:
                try:
                    answer = await asyncio.wait_for(ask(body), left)
                except TimeoutError:
                    limit = 0  # 공유한 시간을 다 썼다. 타이머가 조금 일찍 울려도 다음 묶음은 보내지 않는다
                except httpx.TimeoutException:
                    pass
                except _BadAnswer as e:
                    cause = str(e)
                except Exception as e:  # 내비가 어떻게 실패하든 다른 묶음은 계속한다. 원문은 좌표가 들 수 있어 남기지 않는다
                    cause = type(e).__name__
            if answer is not None and time.monotonic() < limit:
                _read(answer, body, asked)
                continue
            failed[cause] += 1
            for row in asked:
                row["status"] = "TIMEOUT" if cause == "TIMEOUT" else "ERROR"
        if failed:
            log.warning("기사 도착 시각을 받지 못한 묶음: %s", dict(failed))
        return rows

    return estimate


def _plan(pickup: Mapping, candidates: Sequence[Mapping], depart_at, recheck_driver_id: str | None):
    """(후보마다 한 행, 보낼 묶음 [(요청, 그 요청의 행)]). 입력은 바꾸지 않고, 못 보내는 후보는 ERROR로 남는다."""
    rows = [{"pickup_point_id": pickup.get("pickup_point_id"), "driver_id": c.get("driver_id"),
             "vehicle_id": c.get("vehicle_id"), "recorded_at": c.get("recorded_at"), "status": "ERROR",
             "distance_meters": None, "duration_seconds": None, "eta": None} for c in candidates]
    try:
        if not (_is_time(depart_at) and _is_place(pickup, "pickup_point_id")):
            raise ValueError
        start = _aware.validate_python(depart_at)
        place = Pickup.model_validate(dict(pickup))
    except ValueError:  # ValidationError를 포함한다
        if rows:
            log.warning("도착 시각 조회의 출발 시각이나 승차 지점이 잘못됨")
        return rows, []
    # 같은 기사·차량이 두 번 오면 답이 어느 쪽 것인지 알 수 없다. 수락 기사는 차가 달라도 한 번만 묻는다
    pairs = Counter(map(_pair, candidates))
    rechecked = sum(c.get("driver_id") == recheck_driver_id for c in candidates)
    ready = []
    for given, row in zip(candidates, rows):
        if not (_is_place(given, "driver_id", "vehicle_id") and _is_time(given.get("recorded_at"))
                and type(given.get("heading_degrees")) in (int, type(None))):
            continue
        if pairs[_pair(given)] > 1 or (rechecked > 1 and given["driver_id"] == recheck_driver_id):
            continue
        try:
            car = Candidate.model_validate(dict(given))
        except ValidationError:
            continue
        # 가까운 순이면 5km 안의 차가 저절로 먼저 온다. 밖의 차도 뒤에 남는다
        order = (car.driver_id != recheck_driver_id, distance_meters((car.lat, car.lng), (place.lat, place.lng)),
                 car.vehicle_id, str(given.get("shift_id") or ""))
        ready.append((order, car, row))
    if len(ready) < len(rows):
        log.warning("입력이 잘못됐거나 겹쳐 도착 시각을 묻지 않은 후보: %d", len(rows) - len(ready))
    ready.sort(key=lambda item: item[0])
    batches = []
    for i in range(0, len(ready), BATCH_SIZE):
        part = ready[i:i + BATCH_SIZE]
        body = PickupEtasIn(depart_at=start, pickup=place, candidates=[car for _, car, _ in part])
        batches.append((body, [row for _, _, row in part]))
    return rows, batches


def _is_time(value) -> bool:
    return isinstance(value, datetime) or (isinstance(value, str) and _ISO.fullmatch(value) is not None)


def _is_text(value) -> bool:
    """JSON으로 보낼 수 있는 문자열. 짝 없는 대리 문자는 UTF-8로 못 바꿔 묶음 전체의 전송을 막는다."""
    if not isinstance(value, str):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _is_place(given: Mapping, *id_keys: str) -> bool:
    """ID는 문자열, 좌표는 수. pydantic이 bool·문자열·bytes를 바꿔 읽지 않도록 먼저 거른다."""
    return (all(_is_text(given.get(k)) for k in id_keys)
            and all(type(given.get(k)) in (int, float) for k in ("lat", "lng")))


def _pair(car: Mapping) -> tuple | None:
    ids = car.get("driver_id"), car.get("vehicle_id")
    return ids if all(isinstance(i, str) for i in ids) else None


def _read(answer: list, body: PickupEtasIn, asked: list[dict]) -> None:
    """세 ID가 모두 같은 답이 정확히 한 건인 후보만 채운다. 나머지는 ERROR로 남는다."""
    found: dict[tuple, list] = {tuple(row[k] for k in ID_KEYS): [] for row in asked}
    for item in answer:
        if isinstance(item, dict) and all(isinstance(item.get(k), str) for k in ID_KEYS):
            found.get(tuple(item[k] for k in ID_KEYS), []).append(item)
    for row in asked:
        same = found[tuple(row[k] for k in ID_KEYS)]
        if len(same) != 1:
            continue
        try:
            # 정수 칸에 bool·문자열·실수가 온 답은 고쳐 읽지 않는다
            got = PickupEta.model_validate(same[0], strict=True)
        except ValidationError:
            continue
        if got.status != "OK":
            row["status"] = got.status
        elif arrives := _arrival(got, body.depart_at):
            row.update(status="OK", distance_meters=got.distance_meters,
                       duration_seconds=got.duration_seconds, eta=arrives)


def _arrival(got: PickupEta, depart_at: datetime) -> str | None:
    """거리·시간이 0 이상이고 eta가 출발+시간과 같은 초일 때의 eta."""
    if got.distance_meters is None or got.duration_seconds is None or got.distance_meters < 0 or got.duration_seconds < 0:
        return None
    if not _is_time(got.eta):
        return None
    try:
        stated = utc_z(_aware.validate_python(datetime.fromisoformat(got.eta)))
        return stated if stated == utc_z(depart_at + timedelta(seconds=got.duration_seconds)) else None
    except (ValueError, OverflowError):
        return None
