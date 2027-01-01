"""실제 회차와 호출로 앞으로 나올 새 호출을 250m 격자마다 예상해 발행한다.

    demand_inputs(회차, 호출) → 종료 → 이탈 → 택시 → 새 일행 → demand_store

규격은 docs/contracts/demand-forecast.md. 모르는 칸은 0이 아니라 UNKNOWN이다.
"""

import hashlib
import json
import re
from datetime import timezone
from importlib import import_module

from prediction import demand_inputs, demand_store

MODEL = "DEMAND-01"
# 잠실 모델의 출발 격자(EPSG:5179 좌하단, 250m). 다른 행사장에는 쓰지 않는다
ORIGINS = (
    "다사62254600",
    "다사62254625",
    "다사62004600",
    "다사62004625",
    "다사62504600",
    "다사62504625",
    "다사62254575",
    "다사62004575",
)
MODULES = ("event_end", "crowd_egress", "taxi_demand", "new_parties")


def read_clock(conn):
    """DB의 지금을 초로 올린 기준 시각. 그때가 될 때까지(1초 미만) 기다렸다 돌려준다.

    내리면 바로 앞에 읽은 회차가 기준 시각보다 늦은 것일 수 있다.
    """
    as_of = conn.execute(
        "select date_trunc('second', clock_timestamp() + interval '999999 microseconds')"
    ).fetchone()[0]
    conn.execute("select pg_sleep_until(%s)", (as_of,))
    return as_of.astimezone(timezone.utc)


def make_context(event_venue_id, as_of, profiles):
    return {
        "forecast_id": f"{event_venue_id}:{as_of:%Y%m%dT%H%M%SZ}",
        "event_venue_id": event_venue_id,
        "as_of": as_of,
        "starts": demand_store.slot_starts(as_of),
        "origins": list(ORIGINS),
        "profiles": profiles,
    }


def build_rows(ctx, sessions, calls):
    """DB를 쓰지 않는 계산. 앱과 SUMO가 함께 부른다. 전체를 모르면 ValueError(사유)."""
    if not sessions:  # 행사가 없는 날인지 아직 수집하지 못했는지 모른다
        raise ValueError("NO_SESSION")
    end, egress, taxi, party = map(_load_module, MODULES)
    events = [end.predict(s, ctx["as_of"]) for s in sessions]
    # 모르는 칸은 None 그대로 다음 모델에 넘긴다. 0으로 바꾸면 이웃 칸까지 적게 센다
    exits = _fill(ctx, egress.predict(ctx, events), _is_people)
    people = _fill(ctx, taxi.predict(ctx, events, exits), _is_people)
    parties = _fill(ctx, party.predict(ctx, people, calls), _is_list)
    rows = []
    for key in exits:
        values = {
            "exits": exits[key],
            "taxi_people": people[key],
            "parties": parties[key],
        }
        unknown = next((name for name, v in values.items() if v is None), None)
        rows.append(
            {
                "start_at": key[0],
                "origin": key[1],
                "status": "UNKNOWN" if unknown else "OK",
                "reason": f"{unknown.upper()}_UNKNOWN" if unknown else None,
                **(dict.fromkeys(values) if unknown else values),
            }
        )
    if all(r["status"] == "UNKNOWN" for r in rows):
        raise ValueError("ALL_CELLS_UNKNOWN")
    return rows


def run_once(conn, event_venue_id, profiles):
    """한 번 발행하고 (문서, 행, 새로 저장했는지)를 돌려준다.

    입력과 모델의 ValueError만 전체 미상으로 발행한다. DB 오류, 코드 오류, 저장 충돌은
    그대로 올린다. 그동안 앞 예측은 자기 만료까지만 쓰인다.

    회차를 먼저 읽고 기준 시각을 정한다. 늦은 호출을 기다리는 동안 바뀐 회차는 쓰지 않는다.
    """
    sessions, failed = [], None
    try:
        sessions = demand_inputs.read_sessions(conn, event_venue_id)
    except ValueError as e:  # 미상으로 발행하려면 기준 시각이 있어야 한다
        failed = e
    ctx = make_context(event_venue_id, read_clock(conn), profiles)
    rows, status, reason = [], "OK", None
    try:
        if failed:
            raise failed
        rows = build_rows(ctx, sessions, demand_inputs.read_calls(conn, ctx))
    except ValueError as e:
        is_code = re.fullmatch(r"[A-Z][A-Z0-9_]*", str(e))
        status, reason = "UNKNOWN", str(e) if is_code else "INVALID_INPUT"
    digest = hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest()
    header = {
        "forecast_id": ctx["forecast_id"],
        "event_venue_id": event_venue_id,
        "model_version": f"{MODEL}+{digest[:8]}",  # 설정이 바뀐 예측을 가려 채점한다
        "as_of": ctx["as_of"],
        "status": status,
        "reason": reason,
    }
    return header, rows, demand_store.publish(conn, header, rows)


def _load_module(name):
    """아직 설치하지 않은 모델만 미상이다. 모델 안에서 난 import 오류는 숨기지 않는다."""
    path = f"prediction.{name}"
    try:
        return import_module(path)
    except ModuleNotFoundError as e:
        if e.name != path:
            raise
        raise ValueError("MODEL_NOT_INSTALLED") from e


def _fill(ctx, found, is_valid):
    """모든 구간과 격자를 채운다. 모델이 빠뜨린 칸은 미상(None)이다."""
    cells = {(s, o): found.get((s, o)) for s in ctx["starts"] for o in ctx["origins"]}
    if found.keys() - cells.keys() or not all(
        v is None or is_valid(v) for v in cells.values()
    ):
        raise ValueError("INVALID_MODEL_OUTPUT")
    return cells


def _is_people(value):
    return type(value) is int and value >= 0


def _is_list(value):
    return isinstance(value, list)
