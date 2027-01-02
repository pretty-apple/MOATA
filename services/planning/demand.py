"""예측 워커가 저장한 새 호출 예상(demand_forecasts)을 읽어 실제 호출과 합친다.

as_of 뒤에 들어온 호출 중 예측이 지금 칸·구간에서 빼지 못한 일행을 여기서 뺀다. 쓸 수 있는 예측이 없으면 실제 호출만으로 계획한다.
모르는 것을 0명으로 적지 않고 몇 칸을 모르는지 함께 남긴다.
"""
import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from itertools import pairwise

from psycopg import AsyncConnection, DataError, Error
from psycopg.rows import dict_row

from core.http import utc_z
from planning.contract import LIFETIME_SECONDS, SLOT_COUNT, SLOT_SECONDS, is_count
from planning.spatial.site_map import CELL_METERS, grid_corner
from planning.supply.calls import as_party

log = logging.getLogger("uvicorn.error")
SLOT = timedelta(seconds=SLOT_SECONDS)
SAVED_SLOTS = 3  # 계획하는 사이 5분 경계를 넘어도 두 구간이 남게 하나를 더 받는다
# 계획의 시각은 초까지만 적어, 예측의 시한도 초 아래를 버리고 본다. 기준 시각이 발행보다 늦으면 이미 센 호출을 가릴 수 없다
LATEST = f"""
    select forecast_id, model_version, as_of, valid_until from demand_forecasts
     where event_venue_id = %(venue)s and status = 'OK' and as_of <= issued_at and issued_at <= %(now)s and date_trunc('second', valid_until) > %(now)s
       and valid_until <= issued_at + interval '{LIFETIME_SECONDS} seconds' order by issued_at desc, forecast_id desc limit 1"""
ROWS = "select start_at, origin, status, exits, parties from demand_forecast_rows where forecast_id = %s"
# 여러 번 다시 불러도 as_of에 유효하던 앞 호출과 견준다. 격자와 구간이 같으면 인원이 달라도 이미 한 팀을 뺀 자리다.
MISSED = f"""
    with placed as not materialized (
        select c.call_id, c.parent_call_id, c.requested_at, c.status, k.zone_id,
               floor(st_x(st_transform(c.origin::geometry, 5179)) / {CELL_METERS}) as x,
               floor(st_y(st_transform(c.origin::geometry, 5179)) / {CELL_METERS}) as y,
               date_bin(interval '{SLOT_SECONDS} seconds', coalesce(c.scheduled_at, k.ready_at), timestamptz 'epoch') as slot
          from calls c left join call_conditions k using (call_id))
    select c.call_id from placed c
     where c.requested_at > %(as_of)s and c.parent_call_id is not null
       and c.status in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED')
       and not exists (
           with recursive up as (
               select c.parent_call_id as id
               union select o.parent_call_id from up join calls o on o.call_id = up.id)
           select 1 from up join placed a on a.call_id = up.id
             left join zones z on z.zone_id = a.zone_id
            where a.requested_at <= %(as_of)s and (z.event_venue_id is null or z.event_venue_id = %(venue)s)
              and (a.x, a.y, a.slot) = (c.x, c.y, c.slot)
              and coalesce((select e.after_status from call_events e
                             where e.call_id = a.call_id and e.occurred_at <= %(as_of)s
                             order by e.occurred_at desc, e.event_no desc limit 1),
                           'REQUESTED') in ('REQUESTED', 'PROVISIONAL', 'CONFIRMED'))"""


async def read(conn: AsyncConnection, venue_id: str, now: datetime) -> dict | None:
    """가장 늦게 발행된 유효한 예측과 지금 칸에서 빼지 못한 재호출 ID 집합(missed). 없으면 None.

    예측 워커의 표가 아직 없는 환경과 값을 파이썬으로 옮기지 못하는 예측도 없는 것으로 본다. 연결이나 쿼리의 실패는 그대로 올린다.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        # 없는 표를 읽어 오류가 나면 같은 트랜잭션에서 더 읽지 못하므로 먼저 본다
        await cur.execute("select to_regclass('demand_forecasts') is null as is_missing")
        if (await cur.fetchone())["is_missing"]:
            log.warning("예측을 쓰지 않음: 예측 표가 없음")
            return None
        await cur.execute(ROWS, (None,))  # 행 표만 없는 것은 예측이 없는 것이 아니라 고장이다. 쓸 예측이 있는지 보기 전에 멈춘다
        try:
            await cur.execute(LATEST, {"venue": venue_id, "now": now})
            if not (found := await cur.fetchone()):
                return None
            await cur.execute(ROWS, (found["forecast_id"],))
            found["rows"] = await cur.fetchall()
        except Exception as e:  # 값을 옮기다 나는 오류는 종류가 많아(infinity 날짜, 긴 숫자, 깊은 JSON) 하나씩 세지 않는다
            if isinstance(e, Error) and (e.sqlstate or not isinstance(e, DataError)):  # sqlstate가 있으면 DB가 쿼리에서 낸 오류다
                raise
            log.warning("예측을 쓰지 않음: %s", type(e).__name__)
            return None
        await cur.execute(MISSED, {"venue": venue_id, "as_of": found["as_of"]})
        found["missed"] = {row["call_id"] for row in await cur.fetchall()}
        return found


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
        key = _expected_at(c, found["as_of"], found.get("missed", ()), starts, origins)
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
    if not found["forecast_id"].strip() or not found["model_version"].strip():
        return "HEADER"
    rows = found["rows"]
    given = sorted({r["start_at"] for r in rows})
    if (len(given) != SAVED_SLOTS or not set(starts) <= set(given) or any(b - a != SLOT for a, b in pairwise(given))
            or sorted((r["start_at"], r["origin"]) for r in rows) != sorted((at, o) for at in given for o in origins)):
        return "GRID_ROWS"
    seen = set(calls)
    for r in rows:
        if r["status"] == "UNKNOWN" and not r["parties"]:  # 모른다면서 일행을 적은 칸은 아래에서 틀린 값으로 본다
            continue
        if r["status"] != "OK" or not is_count(r["exits"]) or not isinstance(r["parties"], list):
            return "ROW"
        for p in r["parties"]:
            if (not isinstance(p, dict) or not isinstance(p.get("id"), str) or not p["id"] or p["id"] in seen
                    or type(p.get("size")) is not int or not 1 <= p["size"] <= 4 or type(p.get("pool")) is not bool):
                return "PARTY"
            seen.add(p["id"])
    return None


def _expected_at(
    call: Mapping,
    as_of: datetime,
    missed: Collection[str],
    starts: Sequence[datetime],
    origins: Sequence[str],
) -> tuple[datetime, str] | None:
    """예측에서 한 팀을 뺄 칸. 예측이 이미 뺀 일행과 구간보다 먼저 나서는 손님은 건너뛴다."""
    if call["first_requested_at"] <= as_of and call["call"] not in missed:
        return None
    at = next((s for s in starts if s <= call["leaves_at"] < s + SLOT), None)
    east, north = call["grid_point"]
    for origin in origins if at else ():
        x, y = grid_corner(origin)
        if x <= east < x + CELL_METERS and y <= north < y + CELL_METERS:
            return at, origin
    return None
