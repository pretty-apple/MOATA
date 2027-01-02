"""수요 예측 한 회차를 demand_forecasts와 demand_forecast_rows에 한 트랜잭션으로 발행한다.

발행 시각, 만료, 배차 금지는 부르는 쪽이 정하지 못한다. 모르는 값은 0이 아니라 None으로 받는다.
"""
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from itertools import product

from psycopg import Connection
from psycopg.types.json import Jsonb

LIFETIME = timedelta(seconds=120)
LEAD_SECONDS, SLOT_SECONDS, SLOT_COUNT = 600, 300, 3
HEADER = ("forecast_id", "event_venue_id", "model_version", "as_of", "status", "reason")
ROW = ("start_at", "origin", "status", "reason", "exits", "taxi_people", "parties")
# 앞 OK까지 끝내는 사유(demand_inputs가 낸다). 바뀐 예약이 있으면 재호출 검사 전에 CHANGED로 끝나 재호출이 가려질 수 있다
EXPIRING = ("CALL_REBOOKED_AFTER_AS_OF", "CALL_CHANGED_AFTER_AS_OF")


def publish(conn: Connection, header: Mapping, rows: Sequence[Mapping]) -> bool:
    """새로 저장하면 True, 같은 내용의 재시도면 False. 틀린 문서, 같은 ID의 다른 내용, 역순 발행은 ValueError다.

    사유가 EXPIRING에 드는 미상을 새로 저장하면 같은 행사장의 앞 OK도 그 발행 시각에 만료시킨다. 다른 미상은 앞 OK를 두고 간다.
    """
    _check(header, rows)
    forecast_id, venue_id, as_of = header["forecast_id"], header["event_venue_id"], header["as_of"]
    given = [tuple(r[k] for k in ROW) for r in rows]
    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"demand_forecasts {venue_id}",))
        saved = conn.execute("select forecast_id, event_venue_id, model_version, as_of, status, reason from demand_forecasts"
                             " where forecast_id = %s", (forecast_id,)).fetchone()
        if saved:
            found = conn.execute("select start_at, origin, status, reason, exits, taxi_people, parties from demand_forecast_rows"
                                 " where forecast_id = %s", (forecast_id,)).fetchall()
            if saved == tuple(header[k] for k in HEADER) and {r[:2]: r[2:] for r in found} == {r[:2]: r[2:] for r in given}:
                return False
            raise ValueError("FORECAST_CONFLICT")
        last = conn.execute("select as_of, issued_at from demand_forecasts where event_venue_id = %s order by issued_at desc limit 1",
                            (venue_id,)).fetchone()
        # 잠금을 얻은 뒤의 시각이다. 초 아래를 버리면 같은 초의 두 예측 중 무엇이 최신인지 소비자가 가리지 못한다
        issued_at = conn.execute("select clock_timestamp()").fetchone()[0]
        if as_of > issued_at or (last and (as_of <= last[0] or issued_at <= last[1])):
            raise ValueError("OUT_OF_ORDER")
        made = conn.execute(
            "insert into demand_forecasts (forecast_id, event_venue_id, model_version, as_of, status, reason, issued_at, valid_until)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict (forecast_id) do nothing",
            (*(header[k] for k in HEADER), issued_at, issued_at + LIFETIME))
        if not made.rowcount:  # 잠금은 행사장별이라, 다른 행사장이 같은 ID를 동시에 발행하면 여기서 걸린다
            raise ValueError("FORECAST_CONFLICT")
        if header["reason"] in EXPIRING:
            # 앞 예측도 다시 부른 일행을 빼지 않아 그대로 읽히면 두 번 센다. 매분 발행이라 살아 있는 OK가 둘일 수 있다
            conn.execute("update demand_forecasts set valid_until = %s where event_venue_id = %s and status = 'OK' and valid_until > %s",
                         (issued_at, venue_id, issued_at))
        with conn.cursor() as cur:
            cur.executemany(
                "insert into demand_forecast_rows (forecast_id, start_at, origin, status, reason, exits, taxi_people, parties)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s)",
                [(forecast_id, *r[:-1], None if r[-1] is None else Jsonb(r[-1])) for r in given])
    return True


def slot_starts(as_of: datetime) -> list[datetime]:
    """as_of + 10분을 5분 경계로 올린 시각부터 세 구간. 정각은 그대로 쓴다."""
    first = -(-(int(as_of.timestamp()) + LEAD_SECONDS) // SLOT_SECONDS) * SLOT_SECONDS
    return [datetime.fromtimestamp(first + SLOT_SECONDS * n, UTC) for n in range(SLOT_COUNT)]


def _check(header: Mapping, rows: Sequence[Mapping]) -> None:
    if set(header) != set(HEADER) or not all(_is_text(header[k]) for k in HEADER[:3]) or not _is_status(header):
        raise ValueError("INVALID_HEADER")
    as_of = header["as_of"]
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None or as_of.microsecond:
        raise ValueError("INVALID_HEADER")
    if header["status"] == "UNKNOWN":
        if rows:
            raise ValueError("INVALID_ROWS")
        return
    if any(set(r) != set(ROW) or not _is_text(r["origin"]) or not _is_status(r) for r in rows):
        raise ValueError("INVALID_ROWS")
    keys = [(r["start_at"], r["origin"]) for r in rows]
    if len(keys) != len(set(keys)) or set(keys) != set(product(slot_starts(as_of), {o for _, o in keys})):
        raise ValueError("INVALID_ROWS")
    # 전부 모르면 행이 아니라 문서가 UNKNOWN이어야 한다
    if all(r["status"] == "UNKNOWN" for r in rows) or not all(_is_filled(r) for r in rows):
        raise ValueError("INVALID_ROWS")
    parties = [p for r in rows for p in r["parties"] or ()]
    if not all(_is_party(p, header["forecast_id"]) for p in parties) or len({p["id"] for p in parties}) != len(parties):
        raise ValueError("INVALID_PARTIES")


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_status(doc: Mapping) -> bool:
    return doc["reason"] is None if doc["status"] == "OK" else doc["status"] == "UNKNOWN" and _is_text(doc["reason"])


def _is_filled(row: Mapping) -> bool:
    counts = (row["exits"], row["taxi_people"])
    if row["status"] == "UNKNOWN":
        return counts == (None, None) and row["parties"] is None
    return all(type(n) is int and n >= 0 for n in counts) and isinstance(row["parties"], list)


def _is_party(party: object, forecast_id: str) -> bool:
    """id는 '{forecast_id}:'로 시작한다. 들어 있기만 하면 되면 F1:F2:p가 F1과 F2 양쪽에서 통과한다."""
    return (isinstance(party, dict) and set(party) == {"id", "size", "pool"}
            and isinstance(party["id"], str) and party["id"].startswith(f"{forecast_id}:")
            and type(party["size"]) is int and 1 <= party["size"] <= 4 and type(party["pool"]) is bool)
