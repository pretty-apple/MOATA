"""예측에 쓰는 실제 관측을 수정 이력째 쌓고, 기준 시각에 알 수 있던 최신 관측만 돌려준다.

규격은 docs/contracts/prediction-observations.md. 틀린 입력과 충돌은 ValueError(사유 코드)다.
여기서는 commit하지 않는다. 여러 건을 묶거나 되돌리는 일은 부르는 쪽의 트랜잭션이 정한다.
"""
import math
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from psycopg import Connection
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb

FIELDS = ("schema_version", "source", "source_event_id", "event_session_id", "kind", "revision", "op", "observed_at", "received_at", "payload")
EVENT_KINDS = ("PITCH", "GAME_SCORE", "END", "SHOW", "SHOW_PLAN")
# 회차가 없는 잠실 지역 관측과, 기준 시각에서 거슬러 쓸 수 있는 시간
REGION_FRESH = {
    "CITY": timedelta(minutes=90),
    "WEATHER": timedelta(minutes=120),
    "FORECAST": timedelta(hours=6),
    "TRAFFIC": timedelta(minutes=10),
    "SUBWAY": timedelta(minutes=10),
}
PITCH_FIELDS = ("inning", "bottom", "outs", "bases", "home", "away", "balls", "strikes", "pitch_no")
RUN_EVENT_FIELDS = {"event_id", "predicted_end_at", "method", "status", "end_model_version"}
RUN_INPUT_FIELDS = {"source", "source_event_id", "revision"}
MAX_REVISION, MAX_ELAPSED_MS = 2**63 - 1, 2**31 - 1

# 같은 revision이 있으면 그것을, 없으면 아무 revision이나 하나를 견준다. 회차와 kind는 모든 revision이 같다
SAVED = """
    select event_session_id is not distinct from %(event_session_id)s and kind = %(kind)s,
      revision = %(revision)s,
      op = %(op)s and observed_at is not distinct from %(observed_at)s and payload = %(payload)s
    from prediction_observations
    where source = %(source)s and source_event_id = %(source_event_id)s
    order by revision = %(revision)s desc limit 1"""
INSERT = f"""
    insert into prediction_observations ({", ".join(FIELDS)})
    values ({", ".join(f"%({name})s" for name in FIELDS)})"""
# 그때까지 받은 더 높은 revision이 있으면 그것이 철회나 시각 미상이어도 옛 값으로 돌아가지 않는다
LATEST = f"""
    select {", ".join("o." + name for name in FIELDS)}
    from prediction_observations o
    where {{scope}} and o.op = 'UPSERT'
      and o.observed_at <= %(as_of)s and o.observed_at <= o.received_at
      and o.received_at <= %(as_of)s and o.ingested_at <= %(as_of)s
      and not exists (select 1 from prediction_observations n
        where n.source = o.source and n.source_event_id = o.source_event_id and n.revision > o.revision
          and n.received_at <= %(as_of)s and n.ingested_at <= %(as_of)s)
    order by case o.source when 'OPERATOR' then 0 when 'LICENSED' then 1 else 2 end,
      o.observed_at desc, o.received_at desc, o.source_event_id collate "C" desc, o.source"""
SESSION_SCOPE = "o.event_session_id = %(event_session_id)s"
REGION_SCOPE = "o.event_session_id is null and o.observed_at >= %(since)s"


def append(conn: Connection, record: Mapping) -> bool:
    """새로 저장하면 True, 이미 있는 내용이면 False. received_at만 다른 재수신은 처음 것을 남긴다."""
    row = _read_record(record)
    with _scope(conn), conn.cursor(row_factory=tuple_row) as cur:
        # 같은 관측의 revision이 동시에 들어와도 회차와 kind가 갈라지지 않게 관측마다 줄을 세운다
        cur.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"prediction_observations {row['source']} {row['source_event_id']}",))
        saved = cur.execute(SAVED, row).fetchone()
        if saved:
            is_same_target, is_same_revision, is_same_body = saved
            if not is_same_target:
                raise ValueError("OBSERVATION_TARGET_CHANGED")
            if is_same_revision and not is_same_body:
                raise ValueError("OBSERVATION_CONFLICT")
            if is_same_revision:
                return False
        cur.execute(INSERT, row)
    return True


def latest(conn: Connection, event_session_id: str | None, as_of: datetime) -> list[dict]:
    """as_of까지 받은 관측마다 최고 revision 하나. 철회, 관측 시각 미상, 미래, 역전은 뺀다.

    OPERATOR, LICENSED, 기타 순이고 같은 순위는 최근 관측이 앞이다. None은 잠실 지역 관측이며
    kind별 유효 시간이 지난 것도 뺀다. 시각은 UTC ISO 8601 문자열이다.
    """
    if not _is_aware(as_of):
        raise ValueError("AS_OF_INVALID")
    is_region = event_session_id is None
    values = {"event_session_id": event_session_id, "as_of": as_of, "since": as_of - max(REGION_FRESH.values())}
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(LATEST.format(scope=REGION_SCOPE if is_region else SESSION_SCOPE), values).fetchall()
    if is_region:
        rows = [r for r in rows if as_of - r["observed_at"] <= REGION_FRESH[r["kind"]]]
    return [{**r, **{k: r[k].astimezone(UTC).isoformat() for k in ("observed_at", "received_at")}} for r in rows]


def save_run(conn: Connection, forecast_id: str, as_of: datetime, model_version: str,
             events: Sequence[Mapping], inputs: Sequence[Mapping], elapsed_ms: int) -> bool:
    """새로 저장하면 True, 같은 내용의 재시도면 False. 걸린 시간만 다르면 처음 것을 남긴다."""
    if not (_is_text(forecast_id) and _is_text(model_version) and _is_aware(as_of) and _is_count(elapsed_ms, MAX_ELAPSED_MS)
            and isinstance(events, list) and all(_is_run_event(e) for e in events)
            and isinstance(inputs, list) and all(_is_run_input(i) for i in inputs)):
        raise ValueError("INVALID_RUN")
    row = {"forecast_id": forecast_id, "as_of": as_of, "model_version": model_version,
           "events": Jsonb(events), "inputs": Jsonb(inputs), "elapsed_ms": elapsed_ms}
    with _scope(conn), conn.cursor(row_factory=tuple_row) as cur:
        # 같은 ID를 동시에 저장하면 앞 트랜잭션이 끝날 때까지 여기서 기다린다
        cur.execute("insert into prediction_runs (forecast_id, as_of, model_version, events, inputs, elapsed_ms)"
                    " values (%(forecast_id)s, %(as_of)s, %(model_version)s, %(events)s, %(inputs)s, %(elapsed_ms)s)"
                    " on conflict (forecast_id) do nothing", row)
        if cur.rowcount:
            return True
        is_same = cur.execute("select as_of = %(as_of)s and model_version = %(model_version)s and events = %(events)s"
                              " and inputs = %(inputs)s from prediction_runs where forecast_id = %(forecast_id)s", row).fetchone()[0]
        if not is_same:
            raise ValueError("RUN_CONFLICT")
    return False


def _scope(conn: Connection):
    """잠금을 저장까지 쥘 트랜잭션. autocommit이 아니면 부르는 쪽의 것을 그대로 쓴다.

    autocommit이 아닌 쉬는 연결에서 conn.transaction()을 열면 나가면서 commit해 버린다.
    """
    return conn.transaction() if conn.autocommit else nullcontext()


def _read_record(record: Mapping) -> dict:
    """규격을 확인하고 DB에 넣을 값으로 바꾼다."""
    if not isinstance(record, Mapping) or set(record) != set(FIELDS):
        raise ValueError("INVALID_OBSERVATION")
    kind, session, payload = record["kind"], record["event_session_id"], record["payload"]
    is_valid = (
        type(record["schema_version"]) is int and record["schema_version"] == 1
        and _is_text(record["source"]) and _is_text(record["source_event_id"])
        and _is_count(record["revision"], MAX_REVISION) and record["op"] in ("UPSERT", "CANCEL")
        and isinstance(kind, str) and (_is_text(session) if kind in EVENT_KINDS else kind in REGION_FRESH and session is None)
        and isinstance(payload, dict) and _is_json(payload)
    )
    if not is_valid:
        raise ValueError("INVALID_OBSERVATION")
    received_at = _parse_time(record["received_at"])
    if record["op"] == "UPSERT":
        _check_payload(kind, payload, received_at)
    observed_at = record["observed_at"]
    return {**record, "payload": Jsonb(payload), "received_at": received_at,
            "observed_at": None if observed_at is None else _parse_time(observed_at)}


def _check_payload(kind: str, payload: dict, received_at: datetime) -> None:
    if kind == "PITCH" and not all(type(payload.get(name)) is int for name in PITCH_FIELDS):
        raise ValueError("INVALID_OBSERVATION")
    # 아직 오지 않은 종료는 실제 종료가 아니다
    if kind == "END" and _parse_time(payload.get("confirmed_end_at")) > received_at:
        raise ValueError("INVALID_OBSERVATION")
    if kind == "FORECAST":
        _parse_time(payload.get("target_at"))


def _parse_time(value: object) -> datetime:
    """시간대가 있는 ISO 8601 문자열을 UTC로."""
    try:
        at = datetime.fromisoformat(value)
        if at.utcoffset() is not None:
            return at.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError("INVALID_OBSERVATION")


def _is_aware(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and _is_json(value)


def _is_count(value: object, most: int) -> bool:
    return type(value) is int and 0 <= value <= most


def _is_json(value: object) -> bool:
    """Postgres jsonb에 그대로 들어가는 값. NaN, 널 문자, 짝 없는 서로게이트는 들어가지 않는다."""
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json(k) and _is_json(v) for k, v in value.items())
    if isinstance(value, list):
        return all(map(_is_json, value))
    if isinstance(value, str):
        return not any(c == "\0" or "\ud800" <= c <= "\udfff" for c in value)
    return value is None or isinstance(value, (bool, int)) or isinstance(value, float) and math.isfinite(value)


def _is_run_event(event: object) -> bool:
    if not isinstance(event, dict) or not RUN_EVENT_FIELDS <= set(event) or not _is_json(event) or not _is_text(event["event_id"]):
        return False
    try:
        return event["predicted_end_at"] is None or bool(_parse_time(event["predicted_end_at"]))
    except ValueError:
        return False


def _is_run_input(used: object) -> bool:
    return (isinstance(used, dict) and set(used) == RUN_INPUT_FIELDS and _is_text(used["source"]) and _is_text(used["source_event_id"])
            and _is_count(used["revision"], MAX_REVISION))
