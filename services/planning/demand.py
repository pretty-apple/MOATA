"""예측 워커가 저장한 새 호출 예상(demand_forecasts)을 읽어 실제 호출과 합친다.

예측은 as_of까지 들어온 호출을 이미 뺐다. 그 뒤에 들어온 호출은 여기서 뺀다. 쓸 수 있는 예측이 없으면 실제 호출만으로 계획한다.
모르는 것을 0명으로 적지 않고 몇 칸을 모르는지 함께 남긴다.
"""
import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta

from psycopg import AsyncConnection

from core.http import utc_z
from dispatch import repository as repo
from planning.contract import SLOT_COUNT, SLOT_SECONDS, is_count
from planning.spatial.site_map import CELL_METERS, grid_corner
from planning.supply.calls import as_party

log = logging.getLogger("uvicorn.error")
SLOT = timedelta(seconds=SLOT_SECONDS)
SAVED_SLOTS = 3  # 계획하는 사이 5분 경계를 넘어도 두 구간이 남게 하나를 더 받는다
# 계획의 시각은 초까지만 적어, 예측의 시한도 초 아래를 버리고 본다
LATEST = """
    select forecast_id, model_version, as_of, valid_until from demand_forecasts
     where event_venue_id = %s and status = 'OK' and date_trunc('second', valid_until) > %s order by issued_at desc, forecast_id desc limit 1"""
ROWS = "select start_at, origin, status, exits, parties from demand_forecast_rows where forecast_id = %s"


async def read(conn: AsyncConnection, venue_id: str, now: datetime) -> dict | None:
    """가장 늦게 발행된 유효한 예측 {forecast_id, model_version, as_of, valid_until, rows}. 없으면 None."""
    found = await repo.row(conn, LATEST, venue_id, now)
    return found and {**found, "rows": await repo.rows(conn, ROWS, found["forecast_id"])}


def compose(found: Mapping | None, start: datetime, origins: Sequence[str], ledger: Sequence[Mapping]) -> dict:
    """{forecast_id, model_version, valid_until, unknown_cells, rows}. rows는 구간과 격자마다 예상 일행과 실제 호출을 함께 담는다.

    예측에 빠진 칸이나 틀린 값이 있으면 일부만 믿지 않고 통째로 버린다. 계획할 구간을 하나도 모르는 예측도 없는 것과 같다.
    """
    starts = [start + SLOT * n for n in range(SLOT_COUNT)]
    if found and (problem := _find_problem(found, starts, origins, {c["call"] for c in ledger})):
        log.warning("예측을 쓰지 않음: %s %s", found["forecast_id"], problem)
        found = None
    cells = {(r["start_at"], r["origin"]): r for r in found["rows"] if r["status"] == "OK" and r["start_at"] in starts} if found else {}
    found = found if cells else None
    teams = {key: list(r["parties"]) for key, r in cells.items()}
    for c in ledger if found else ():
        key = _expected_at(c, found["as_of"], starts, origins)
        if left := teams.get(key):
            left.remove(min(left, key=lambda p: ((p["size"], p["pool"]) != (c["size"], c["pool"]), abs(p["size"] - c["size"]), p["id"])))
    rows, unknown = [], 0
    for slot, at in enumerate(starts):
        for number, origin in enumerate(origins):
            cell = cells.get((at, origin))
            unknown += cell is None
            parties = [{"id": p["id"], "size": p["size"], "pool": p["pool"], "hold": None, "source": "ESTIMATE"} for p in teams.get((at, origin), ())]
            parties += [party for c in ledger if (c["slot"], c["origin"]) == (slot, number) and (party := as_party(c))]
            # 나오는 사람 수를 모르면 혼잡으로 줄이지 않는다. 실제 호출을 태울 자리까지 없애지 않기 위해서다
            rows.append({"slot": slot, "start": utc_z(at), "origin": origin, "exits": cell["exits"] if cell else 0, "parties": parties})
    return {"forecast_id": found and found["forecast_id"], "model_version": found and found["model_version"],
            "valid_until": found and found["valid_until"], "unknown_cells": unknown, "rows": rows}


def _find_problem(found: Mapping, starts: Sequence[datetime], origins: Sequence[str], calls: Collection[str]) -> str | None:
    """예측을 믿을 수 없는 이유. 이번에 쓰지 않는 구간도 함께 본다."""
    if not found["forecast_id"] or not found["model_version"]:
        return "HEADER"
    rows = found["rows"]
    first = min((r["start_at"] for r in rows), default=starts[0])
    given = [first + SLOT * n for n in range(SAVED_SLOTS)]
    if not set(starts) <= set(given) or sorted((r["start_at"], r["origin"]) for r in rows) != sorted((at, o) for at in given for o in origins):
        return "GRID_ROWS"
    seen = set(calls)
    for r in rows:
        if r["status"] == "UNKNOWN":
            continue
        if r["status"] != "OK" or not is_count(r["exits"]) or not isinstance(r["parties"], list):
            return "ROW"
        for p in r["parties"]:
            if (not isinstance(p, dict) or not isinstance(p.get("id"), str) or not p["id"] or p["id"] in seen
                    or type(p.get("size")) is not int or not 1 <= p["size"] <= 4 or type(p.get("pool")) is not bool):
                return "PARTY"
            seen.add(p["id"])
    return None


def _expected_at(call: Mapping, as_of: datetime, starts: Sequence[datetime], origins: Sequence[str]) -> tuple[datetime, str] | None:
    """예측이 이 손님을 세었을 칸. as_of까지 들어온 호출은 예측이 이미 뺐고, 구간보다 먼저 나서는 손님은 예측이 센 사람이 아니다."""
    if call["first_requested_at"] <= as_of:
        return None
    at = next((s for s in starts if s <= call["leaves_at"] < s + SLOT), None)
    east, north = call["grid_point"]
    for origin in origins if at else ():
        x, y = grid_corner(origin)
        if x <= east < x + CELL_METERS and y <= north < y + CELL_METERS:
            return at, origin
    return None
