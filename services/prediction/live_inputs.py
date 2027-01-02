"""기준 시각까지 받은 실제 관측을 회차에 반영하고, 그 실행의 종료 추정과 입력 버전을 적는다.

    observations.latest → 취소 제외 → 확정 종료 > 최근 투구 > 예정(+지연, 앙코르) → build_rows

DEMAND_OBSERVATIONS=1일 때만 쓴다. 규칙과 한계는 docs/live-inputs.md.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from importlib import import_module

STORE = "prediction.observations"
PITCH_COUNT, PITCH_FRESH = 20, timedelta(minutes=5)
# event_end가 투구로 답했을 때의 method와 그때 쓰는 투구 번호의 폭. 현재 번호에서 이만큼 뺀
# 번호보다 큰 투구만 쓴다. RIDGE는 현재만, PACE는 빠진 번호가 있으면 20개보다 적게 쓴다
PITCH_USED = {"PITCH_RIDGE": 1, "PITCH_PACE": PITCH_COUNT}
# 정수 값의 허용 범위. bases는 0~7(비트)까지 받는다
PITCH_RANGES = {
    "inning": (1, 99),
    "bottom": (0, 1),
    "outs": (0, 2),
    "bases": (0, 7),
    "home": (0, 999),
    "away": (0, 999),
    "balls": (0, 3),
    "strikes": (0, 2),
    "pitch_no": (1, 9_999),
}
MAX_DELAY = 600  # 분. 이보다 크면 잘못 적은 값으로 본다
SOURCE_RANK = {"OPERATOR": 2, "LICENSED": 1}


@dataclass
class Live:
    sessions: list = field(default_factory=list)  # 관측을 반영한 회차. 취소는 없다
    cancelled: list = field(default_factory=list)  # 취소된 회차 ID
    used: list = field(default_factory=list)  # 반영한 관측. 투구는 따로 둔다
    pitches: dict = field(default_factory=dict)  # {회차 ID: 모델에 넘긴 투구 관측}


def is_enabled():
    return os.getenv("DEMAND_OBSERVATIONS") == "1"


def load_store():
    """켰는데 저장소가 없으면 이력을 남길 수 없으므로 발행하지 않는다."""
    try:
        return import_module(STORE)
    except ModuleNotFoundError as e:
        if e.name != STORE:
            raise
        raise RuntimeError("OBSERVATIONS_NOT_INSTALLED") from e


def read(conn, sessions, as_of):
    """회차마다 as_of까지 받은 관측을 읽어 반영한다. 받은 회차는 고치지 않는다."""
    store, live = load_store(), Live()
    for session in sessions:
        found = store.latest(conn, session["id"], as_of)
        records = [_parse(r, session["id"], as_of) for r in found]
        _apply(live, session, [r for r in records if r], as_of)
    return live


def describe(live, as_of, load_module):
    """prediction_runs에 남길 (events, inputs).

    build_rows는 종료 추정을 돌려주지 않아 같은 회차로 종료 모델을 한 번 더 부른다. 투구는
    모델이 투구로 답했을 때만(method) 쓴 것으로 적는다.
    """
    try:
        end = load_module("event_end")
    except ValueError:  # MODEL_NOT_INSTALLED. 문서도 같은 사유로 미상이다
        end = None
    events, used = [], list(live.used)
    for session in live.sessions:
        event = _describe_end(session, as_of, end)
        events.append(event)
        width = PITCH_USED.get(event["method"])
        pitches = live.pitches.get(session["id"])
        if width and pitches:
            first = pitches[-1]["payload"]["pitch_no"] - width + 1
            used += [r for r in pitches if r["payload"]["pitch_no"] >= first]
    events += [_make_event(i, "CANCELLED", "CANCELLED") for i in live.cancelled]
    keys = {(r["source"], r["source_event_id"], r["revision"]) for r in used}
    names = ("source", "source_event_id", "revision")
    return events, [dict(zip(names, key)) for key in sorted(keys)]


def _parse(record, session_id, as_of):
    """시각을 UTC datetime으로 바꾼 관측. 원천이나 시각을 믿을 수 없으면 None."""
    observed = _parse_time(record.get("observed_at"))
    received = _parse_time(record.get("received_at"))
    is_usable = (
        record.get("schema_version") == 1
        and record.get("op") == "UPSERT"
        and record.get("event_session_id") == session_id
        and all(_is_text(record.get(k)) for k in ("source", "source_event_id", "kind"))
        and _is_int(record.get("revision"), 0)
        and isinstance(record.get("payload"), dict)
        and observed is not None
        and received is not None
        and observed <= received <= as_of
    )
    if not is_usable:
        return None
    return {**record, "observed_at": observed, "received_at": received}


def _apply(live, session, records, as_of):
    ranked = sorted(records, key=_rank, reverse=True)
    shows = [r for r in ranked if r["kind"] == "SHOW"]
    status = _pick(shows, "status", _is_text)
    if status and status["payload"]["status"] == "CANCELLED":
        live.cancelled.append(session["id"])
        live.used.append(status)
        return
    changed = dict(session)
    attendance = _pick(shows, "attendance", lambda v: _is_int(v, 0))
    if attendance:
        changed["attendance"] = attendance["payload"]["attendance"]
        live.used.append(attendance)
    end = next((r for r in ranked if _find_confirmed_end(r, session)), None)
    if end:
        changed["confirmed_end_at"] = _find_confirmed_end(end, session)
        live.used.append(end)
    else:
        for name in ("delay_min", "encore_min"):
            late = _pick(shows, name, _is_delay)
            # 예정을 모르면 더할 곳이 없다. 미상은 종료 모델이 정한다
            if late and changed["expected_end_at"] is not None:
                changed["expected_end_at"] += timedelta(minutes=late["payload"][name])
                live.used.append(late)
        played = [r for r in ranked if r["observed_at"] >= session["starts_at"]]
        if pitches := _pick_pitches(played, as_of):
            times = ("observed_at", "received_at")
            *recent, now = ({**r["payload"], **{k: r[k] for k in times}} for r in pitches)
            changed["pitch"] = {**now, "recent": recent}
            live.pitches[session["id"]] = pitches
    live.sessions.append(changed)


def _rank(r):
    """현장 > 계약 > 기타. 같으면 늦게 관측하고 늦게 받은 것이 먼저다."""
    return (
        SOURCE_RANK.get(r["source"], 0),
        r["observed_at"],
        r["received_at"],
        r["source_event_id"],
    )


def _pick(ranked, name, is_valid):
    """그 항목을 바르게 적은 관측 중 가장 앞선 것. 항목마다 다른 관측이 올 수 있다."""
    return next((r for r in ranked if is_valid(r["payload"].get(name))), None)


def _find_confirmed_end(r, session):
    """실제 종료. 시작 전이거나 관측보다 늦은 종료는 믿지 않는다."""
    if r["kind"] != "END":
        return None
    at = _parse_time(r["payload"].get("confirmed_end_at"))
    return at if at and session["starts_at"] <= at <= r["observed_at"] else None


def _pick_pitches(ranked, as_of):
    """투구 번호마다 가장 앞선 관측 하나씩, 번호순으로 마지막 20개. 현재 투구가 오래됐으면 없다."""
    by_no = {}
    for r in ranked:
        if r["kind"] == "PITCH" and all(
            _is_int(r["payload"].get(k), *limits) for k, limits in PITCH_RANGES.items()
        ):
            by_no.setdefault(r["payload"]["pitch_no"], r)
    last = [by_no[no] for no in sorted(by_no)][-PITCH_COUNT:]
    return last if last and as_of - last[-1]["observed_at"] <= PITCH_FRESH else []


def _describe_end(session, as_of, end):
    try:
        event = end.predict(session, as_of) if end else None
    except ValueError:
        event = None
    if event is None:
        return _make_event(session["id"], None, "UNKNOWN")
    method, at = event["method"], _find_median(event["end_samples"])
    # SCHEDULE과 CONFIRMED는 학습한 값을 쓰지 않아 이름이 곧 버전이다
    version = _hash_model(end) if method in PITCH_USED else method
    return _make_event(session["id"], method, "OK" if at else "UNKNOWN", at, version)


def _make_event(session_id, method, status, at=None, version=None):
    return {
        "event_id": str(session_id),
        "method": method,
        "predicted_end_at": at and at.astimezone(timezone.utc).isoformat(),
        "status": status,
        "end_model_version": version,
    }


def _find_median(samples):
    """정렬된 종료 후보의 중앙값. 짝수면 가운데 둘의 중간, 없으면 None."""
    if not samples:
        return None
    low, high = samples[(len(samples) - 1) // 2], samples[len(samples) // 2]
    return low + (high - low) / 2


def _hash_model(end):
    """지금 메모리에서 쓰는 계수의 해시. 파일은 워커가 읽은 뒤 바뀌었을 수 있어 보지 않는다."""
    text = json.dumps(
        end.model(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _parse_time(text):
    """시간대가 있는 ISO 8601만 UTC로 바꾼다."""
    try:
        at = datetime.fromisoformat(text)
        return at.astimezone(timezone.utc) if at.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_text(value):
    return isinstance(value, str) and bool(value.strip())


def _is_int(value, low, high=float("inf")):
    return type(value) is int and low <= value <= high


def _is_delay(value):
    return type(value) in (int, float) and 0 <= value <= MAX_DELAY
