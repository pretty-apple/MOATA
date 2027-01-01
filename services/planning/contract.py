"""moata.v4.1 인계 문서의 공통 규격. 예측(forecast) → 구역(zones) → 추천(offers)이 같은 context를 주고받는다.

문서는 팀원끼리 JSON 파일로도 주고받으므로 dict 그대로 두고, 읽는 쪽이 여기서 검사한다. DB와 시계를 쓰지 않는다.
"""
import hashlib
import json
import re
from collections.abc import Iterable
from datetime import datetime, timedelta

from core.http import utc_z
from dispatch import rules

VERSION = "moata.v4.1"
SLOT_SECONDS = 300
SLOT_COUNT = 2
LEAD = timedelta(minutes=10)  # 추천받은 차가 올 시간. 이보다 가까운 구간은 이미 앞에서 계산했다
LIFETIME_SECONDS = 120  # 이보다 오래된 계획으로는 추천하지 않는다
CALL_SOURCES = ("WAITING", "RESERVED")  # 실제 호출. ESTIMATE(예측 일행)는 배차 요청이 될 수 없다
WAITING_PER_CAR = 4  # 차 한 대를 기다리는 사람 수. 현장에서 잰 값이 아니다
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", re.ASCII)
REQUIRED = ("venue_id", "generation", "control_version", "fleet_id", "map_version",
            "issued_at", "bucket_at", "valid_until")
EVENT_COUNTS = ("attendance", "leaving_people", "taxi_people")
# 현장에서 재기 전의 가정값이다. 도보·회전·동승 성사율은 측정한 뒤 바꾼다
DEFAULTS = {"pool_success": 0.0, "walk_limit_s": 360, "bays": 2, "turn_sec": 60, "max_pool_seats": rules.MAX_POOL_SEATS, "is_walk_aligned": True}


class PlanningError(ValueError):
    """계산하거나 저장할 수 없는 이유. 0대·0명이라는 결과와 다르다."""


def parse(value) -> datetime:
    """같은 순간이 다른 글로 적히면 글자 비교가 틀어져 한 가지 표기만 받는다."""
    if not (isinstance(value, str) and TIME.fullmatch(value)):
        raise PlanningError("CLOCK")
    try:
        return datetime.fromisoformat(value)
    except ValueError as e:
        raise PlanningError("CLOCK") from e


def shift(value: str, seconds: float) -> str:
    return utc_z(parse(value) + timedelta(seconds=seconds))


def slot_starts(context: dict) -> list[str]:
    return [shift(context["bucket_at"], SLOT_SECONDS * i) for i in range(SLOT_COUNT)]


def is_count(value) -> bool:
    return type(value) is int and value >= 0


def check_document(doc, stage: str) -> dict:
    """문서의 context를 준다. 빈 문서를 0대로 읽거나 실배차를 켠 문서를 받지 않는다."""
    if not (isinstance(doc, dict) and isinstance(doc.get("context"), dict) and isinstance(doc.get("rows"), list) and doc["rows"]):
        raise PlanningError("EMPTY_INPUT")
    context = doc["context"]
    if not all(context.get(k) for k in REQUIRED) or any(type(context[k]) is not int or context[k] < 1 for k in ("generation", "control_version")):
        raise PlanningError("CONTEXT")
    if (doc.get("stage"), context.get("version")) != (stage, VERSION) or context.get("dispatch_enabled") is not False:
        raise PlanningError("CONTRACT")
    forecast_id = context.get("forecast_id") or None  # 없으면 실제 호출만으로 세우는 계획이다
    if (forecast_id is None) != (not context.get("model_version")):
        raise PlanningError("CONTEXT")
    if (context.get("plan_id") or None) != forecast_id if stage == "forecast" else not context.get("plan_id"):  # 최종 계획의 ID는 구역 단계가 정한다
        raise PlanningError("CONTEXT")
    issued, until = parse(context["issued_at"]), parse(context["valid_until"])
    if not issued < until <= min(parse(context["bucket_at"]), issued + timedelta(seconds=LIFETIME_SECONDS)):
        raise PlanningError("CLOCK")
    # 회차를 싣는 것은 예측의 선택이지만, 실었다면 관중 수가 빠진 채 0명으로 읽히면 안 된다
    if not all(isinstance(e, dict) and e.get("id") and all(is_count(e.get(k)) for k in EVENT_COUNTS) and parse(e.get("end")) for e in doc.get("events", [])):
        raise PlanningError("EVENT")
    return context


def fingerprint(value) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def group_units(parties: Iterable[dict], max_seats: int) -> list[list[dict]]:
    """차 한 대에 함께 탈 단위. 확정된 동승 두 팀은 나누지 않고, 조건이 하나라도 어긋나면 계산을 멈춘다."""
    units: dict[tuple, list[dict]] = {}
    for number, party in enumerate(parties):
        units.setdefault(("pool", party["pool_id"]) if party.get("pool_id") else ("party", number), []).append(party)
    for (kind, _), unit in units.items():
        if kind == "pool":
            _check_pool(unit, max_seats)
    return list(units.values())


def _check_pool(unit: list[dict], max_seats: int) -> None:
    same = {(p.get("slot"), p.get("hold"), p.get("zone"), p.get("pool_version")) for p in unit}
    if (len(unit) != 2 or len(same) != 1 or sum(p["size"] for p in unit) > max_seats
            or not all(p.get("source") in CALL_SOURCES and p.get("consent") is True and p.get("route_ok") is True
                       and p.get("slot") is not None and p.get("hold") and p.get("zone") == p["hold"] and (p.get("pool_version") or 0) > 0 for p in unit)):
        raise PlanningError("INVALID_POOL")
