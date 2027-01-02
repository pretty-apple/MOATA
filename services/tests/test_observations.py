"""관측 저장과 기준 시각 조회, 실행 이력. DB 시험은 Postgres가 있어야 돈다 (DATABASE_URL). 값은 모두 시험용이다."""
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from conftest import temp_db

from prediction import demand_store
from prediction.observations import REGION_FRESH, append, latest, save_run

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
SECOND, HOUR = timedelta(seconds=1), timedelta(hours=1)
AT = datetime(2027, 1, 5, 11, 5, tzinfo=UTC)
PITCH = {"inning": 9, "bottom": 1, "outs": 2, "bases": 0, "home": 3, "away": 2, "balls": 1, "strikes": 2, "pitch_no": 250}
EVENT = {"event_id": "S1", "predicted_end_at": "2027-01-05T12:00:00+00:00", "method": "PITCH", "status": "OK", "end_model_version": "abc"}
INPUT = {"source": "LICENSED", "source_event_id": "G1:250", "revision": 0}


@pytest.fixture
def conn(url):
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("truncate prediction_observations, prediction_runs, demand_forecasts cascade")
        yield conn


def make(at=AT, **changes):
    """at보다 20초 먼저 관측하고 10초 먼저 받은 투구."""
    return {"schema_version": 1, "source": "LICENSED", "source_event_id": "G1:250", "event_session_id": "S1", "kind": "PITCH", "revision": 0,
            "op": "UPSERT", "observed_at": (at - 20 * SECOND).isoformat(), "received_at": (at - 10 * SECOND).isoformat(),
            "payload": dict(PITCH), **changes}


def make_region(kind, observed_at, name):
    payload = {"target_at": (observed_at + HOUR).isoformat()} if kind == "FORECAST" else {"value": 1}
    return make(source="CITYDATA", source_event_id=name, event_session_id=None, kind=kind, payload=payload,
                observed_at=observed_at.isoformat(), received_at=observed_at.isoformat())


def run(conn, **changes):
    return save_run(conn, **{"forecast_id": "F1", "as_of": AT, "model_version": "m1", "events": [EVENT], "inputs": [INPUT],
                             "elapsed_ms": 10, **changes})


def now(conn):
    """시험 기기와 DB의 시계가 달라도 되게 DB 시계만 쓴다."""
    return conn.execute("select clock_timestamp()").fetchone()[0].astimezone(UTC)


def count(conn, table="prediction_observations"):
    return conn.execute(f"select count(*) from {table}").fetchone()[0]


# --- 저장 ---


@needs_db
def test_round_trip_keeps_the_record_and_returns_utc(conn):
    at = now(conn)
    record = make(at, payload={**PITCH, "투수": "가", "speed": 148.5, "extra": [None, True, {"a": 0}]})
    kst = {**record, "observed_at": datetime.fromisoformat(record["observed_at"]).astimezone(timezone(9 * HOUR)).isoformat()}
    assert append(conn, kst) is True
    conn.execute("set timezone = 'Asia/Seoul'")
    assert latest(conn, "S1", now(conn)) == [record]
    assert latest(conn, "S2", now(conn)) == [] and latest(conn, None, now(conn)) == []


@needs_db
def test_same_content_is_stored_once_with_the_first_received_time(conn):
    at = now(conn)
    record = make(at)
    assert append(conn, record) is True
    assert append(conn, {**record, "received_at": (at - SECOND).isoformat()}) is False
    assert append(conn, {**record, "payload": dict(reversed(PITCH.items()))}) is False  # 키 순서는 내용이 아니다
    assert count(conn) == 1 and latest(conn, "S1", now(conn)) == [record]


@needs_db
@pytest.mark.parametrize("change", [{"payload": {**PITCH, "outs": 1}}, {"payload": {**PITCH, "note": True}}, {"op": "CANCEL"},
                                    {"observed_at": (AT - 21 * SECOND).isoformat()}, {"observed_at": None}])
def test_same_revision_with_other_content_is_refused(conn, change):
    append(conn, make(payload={**PITCH, "note": 1} if "note" in (change.get("payload") or {}) else PITCH))
    with pytest.raises(ValueError, match="OBSERVATION_CONFLICT"):
        append(conn, make(**change))
    assert count(conn) == 1


@needs_db
@pytest.mark.parametrize("revision", [0, 1, 3])
@pytest.mark.parametrize("change", [{"event_session_id": "S2"}, {"kind": "GAME_SCORE"}])
def test_revision_cannot_move_to_another_session_or_kind(conn, change, revision):
    append(conn, make(revision=2))
    with pytest.raises(ValueError, match="OBSERVATION_TARGET_CHANGED"):
        append(conn, make(revision=revision, **change))
    assert count(conn) == 1


@needs_db
def test_same_id_from_another_source_is_another_observation(conn):
    append(conn, make())
    assert append(conn, make(source="OPERATOR", event_session_id="S2")) is True


@needs_db
@pytest.mark.parametrize("change", ["update prediction_observations set payload = '{}'", "delete from prediction_observations"])
def test_history_cannot_be_rewritten(conn, change):
    append(conn, make())
    with pytest.raises(psycopg.errors.RestrictViolation, match="OBSERVATION_IMMUTABLE"):
        conn.execute(change)
    assert count(conn) == 1


@needs_db
def test_append_leaves_commit_to_the_caller(conn, url):
    with psycopg.connect(url) as writer:  # autocommit이 아닌 연결
        assert append(writer, make()) is True and run(writer) is True
        assert count(conn) == count(conn, "prediction_runs") == 0
        writer.rollback()
        assert count(writer) == 0
        append(writer, make())
        with pytest.raises(ValueError, match="OBSERVATION_CONFLICT"):
            append(writer, make(op="CANCEL"))
        writer.commit()
    assert count(conn) == 1


@needs_db
def test_conflict_inside_an_outer_transaction_keeps_the_rest(conn):
    with conn.transaction():
        append(conn, make())
        with pytest.raises(ValueError, match="OBSERVATION_CONFLICT"):
            append(conn, make(op="CANCEL"))
        append(conn, make(source_event_id="G1:251"))
    assert count(conn) == 2
    with conn.transaction(force_rollback=True):
        append(conn, make(source_event_id="G1:252"))
    assert count(conn) == 2


def wait_for_first(conn, url, is_kept, first, second):
    """first가 끝나지 않은 동안 second가 잠금을 기다리는지 보고, first를 끝낸 뒤 second의 답을 준다."""
    def work():
        with psycopg.connect(url, autocommit=True) as other:
            try:
                return second(other)
            except ValueError as e:
                return str(e)

    with ThreadPoolExecutor(1) as pool, psycopg.connect(url, autocommit=True) as one:
        with one.transaction(force_rollback=not is_kept):
            assert first(one) is True
            waiting = pool.submit(work)
            until = time.monotonic() + 5
            while not conn.execute("select count(*) from pg_stat_activity where datname = current_database()"
                                   " and wait_event_type = 'Lock'").fetchone()[0]:
                assert time.monotonic() < until and not waiting.done(), "잠금을 기다리지 않음"
                time.sleep(0.005)
        return waiting.result(10)


@needs_db
@pytest.mark.parametrize("change, is_kept, expected, rows", [
    ({}, True, False, 1),
    ({}, False, True, 1),
    ({"op": "CANCEL"}, True, "OBSERVATION_CONFLICT", 1),
    ({"revision": 3}, True, True, 2),
    ({"revision": 1}, True, True, 2),  # 낮은 revision이 늦게 와도 이력에는 남는다
    ({"revision": 3, "event_session_id": "S2"}, True, "OBSERVATION_TARGET_CHANGED", 1),
])
def test_concurrent_append_waits_for_the_first(conn, url, change, is_kept, expected, rows):
    first, second = make(revision=2), make(**{"revision": 2, **change})
    assert wait_for_first(conn, url, is_kept, lambda c: append(c, first), lambda c: append(c, second)) == expected
    assert count(conn) == rows


# --- 기준 시각 조회 ---


@needs_db
def test_highest_revision_wins_whatever_the_arrival_order(conn):
    at = now(conn)

    def add(revision, **changes):
        append(conn, make(at, revision=revision, payload={**PITCH, "outs": revision % 3}, **changes))
        return [r["revision"] for r in latest(conn, "S1", now(conn))]

    assert add(1) == [1]
    assert add(0) == [1]
    assert add(3, op="CANCEL") == []
    assert add(2) == []  # 철회보다 늦게 온 옛 정정이 되살리지 않는다
    assert add(4) == [4]
    assert count(conn) == 5


@needs_db
@pytest.mark.parametrize("op", ["UPSERT", "CANCEL"])
def test_correction_received_later_is_unknown_at_the_earlier_time(conn, op):
    at = now(conn)
    append(conn, make(at))
    append(conn, make(at, revision=1, op=op, received_at=(at + HOUR).isoformat()))
    assert [r["revision"] for r in latest(conn, "S1", at + HOUR - SECOND)] == [0]
    assert [r["revision"] for r in latest(conn, "S1", at + HOUR)] == ([1] if op == "UPSERT" else [])


@needs_db
def test_backfilled_observation_does_not_appear_in_the_past(conn):
    """받은 시각을 옛날로 적어도 DB에 들어온 때보다 앞선 기준 시각에는 보이지 않는다."""
    before = now(conn)
    append(conn, make(before))
    assert latest(conn, "S1", before) == []
    assert len(latest(conn, "S1", now(conn))) == 1


@needs_db
@pytest.mark.parametrize("seconds", [None, 1])
def test_unusable_correction_does_not_fall_back_to_the_old_one(conn, seconds):
    """최고 revision의 관측 시각이 없거나 받은 시각보다 늦으면 그 관측은 쓰지 않는다."""
    at = now(conn)
    append(conn, make(at))
    observed_at = None if seconds is None else (at + seconds * SECOND).isoformat()
    append(conn, make(at, revision=1, observed_at=observed_at, received_at=at.isoformat()))
    assert latest(conn, "S1", at + HOUR) == []


@needs_db
def test_observation_in_the_future_waits_for_its_time(conn):
    at = now(conn) + HOUR
    append(conn, make(observed_at=at.isoformat(), received_at=at.isoformat()))
    assert latest(conn, "S1", at - SECOND) == [] and len(latest(conn, "S1", at)) == 1


@needs_db
def test_order_is_source_rank_then_newest(conn):
    at = now(conn)
    for source, name, observed, received in [("ZZZ", "new", 5, 5), ("LICENSED", "a", 30, 20), ("LICENSED", "b", 30, 20), ("LICENSED", "late", 30, 10),
                                             ("LICENSED", "newer", 25, 20), ("OPERATOR", "old", 60, 60), ("AAA", "newest", 4, 4)]:
        append(conn, make(source=source, source_event_id=name, observed_at=(at - observed * SECOND).isoformat(),
                          received_at=(at - received * SECOND).isoformat()))
    assert [r["source_event_id"] for r in latest(conn, "S1", now(conn))] == ["old", "newer", "late", "b", "a", "newest", "new"]


@needs_db
def test_region_is_separate_and_expires_by_kind(conn):
    as_of = now(conn) + HOUR
    append(conn, make(as_of - HOUR))
    for kind, limit in REGION_FRESH.items():
        append(conn, make_region(kind, as_of - limit, f"{kind}:fresh"))
        append(conn, make_region(kind, as_of - limit - SECOND, f"{kind}:old"))
    assert {r["source_event_id"] for r in latest(conn, None, as_of)} == {f"{kind}:fresh" for kind in REGION_FRESH}
    assert [r["kind"] for r in latest(conn, "S1", as_of)] == ["PITCH"]


@pytest.mark.parametrize("as_of", [AT.replace(tzinfo=None), AT.isoformat(), None])
def test_as_of_needs_a_time_zone(as_of):
    with pytest.raises(ValueError, match="AS_OF_INVALID"):
        latest(None, "S1", as_of)


# --- 규격 ---

LATER = (AT + HOUR).isoformat()
BROKEN = {
    "version": {"schema_version": 2},
    "version_bool": {"schema_version": True},
    "blank_source": {"source": " "},
    "id_number": {"source_event_id": 250},
    "id_null_character": {"source_event_id": "a\0"},
    "event_without_session": {"event_session_id": None},
    "region_with_session": {"kind": "CITY"},
    "unknown_kind": {"kind": "REPLAY"},
    "negative_revision": {"revision": -1},
    "boolean_revision": {"revision": True},
    "huge_revision": {"revision": 2**63},
    "unknown_op": {"op": "DELETE"},
    "naive_observed_at": {"observed_at": "2027-01-05T11:05:00"},
    "no_received_at": {"received_at": None},
    "received_at_is_not_text": {"received_at": AT},
    "time_out_of_range": {"observed_at": "0001-01-01T00:00:00+09:00"},
    "payload_list": {"payload": []},
    "payload_nan": {"payload": {**PITCH, "speed": float("nan")}},
    "payload_null_character": {"payload": {**PITCH, "note": "a\0"}},
    "payload_surrogate": {"payload": {**PITCH, "note": "\ud800"}},
    "payload_datetime": {"payload": {**PITCH, "at": AT}},
    "pitch_field_missing": {"payload": {k: v for k, v in PITCH.items() if k != "pitch_no"}},
    "pitch_field_boolean": {"payload": {**PITCH, "bottom": True}},
    "end_without_time": {"kind": "END", "payload": {}},
    "end_not_yet": {"kind": "END", "payload": {"confirmed_end_at": LATER}},
    "forecast_without_target": {"kind": "FORECAST", "event_session_id": None, "payload": {"temperature": 1}},
    "extra_key": {"note": "x"},
}


@pytest.mark.parametrize("name", BROKEN)
def test_broken_record_is_refused_before_the_database(name):
    with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
        append(None, make(**BROKEN[name]))


@pytest.mark.parametrize("name", make())
def test_every_field_is_required(name):
    record = make()
    del record[name]
    with pytest.raises(ValueError, match="INVALID_OBSERVATION"):
        append(None, record)


@needs_db
@pytest.mark.parametrize("change", [
    {"kind": "END", "payload": {"confirmed_end_at": (AT - 30 * SECOND).isoformat()}},
    {"kind": "SHOW", "payload": {"status": "CANCELLED"}},
    {"kind": "SHOW_PLAN", "payload": {}},
    {"op": "CANCEL", "observed_at": None, "payload": {}},  # 철회에는 본문이 없어도 된다
    {"revision": 2**63 - 1, "observed_at": "2027-01-05T11:04:40Z"},
])
def test_valid_records_are_stored(conn, change):
    assert append(conn, make(**change)) is True and append(conn, make(**change)) is False


# --- 실행 이력 ---


@needs_db
def test_largest_revision_survives_reading_and_the_run(conn):
    """revision은 bigint다. 32비트나 실수로 읽으면 값이 달라진다."""
    at, largest = now(conn), 2**63 - 1
    append(conn, make(at, revision=largest - 1))
    append(conn, make(at, revision=largest))
    found = latest(conn, "S1", now(conn))
    assert [r["revision"] for r in found] == [largest]
    run(conn, inputs=[{k: r[k] for k in INPUT} for r in found])
    assert conn.execute("select inputs from prediction_runs").fetchone()[0] == [{**INPUT, "revision": largest}]
    assert conn.execute("select count(*) from prediction_runs r, jsonb_to_recordset(r.inputs) as i(source text, source_event_id text, revision bigint)"
                        " join prediction_observations o using (source, source_event_id, revision)").fetchone() == (1,)


@needs_db
def test_run_retry_keeps_the_first_and_other_content_is_refused(conn):
    assert run(conn) is True
    assert run(conn, elapsed_ms=99, as_of=AT.astimezone(timezone(9 * HOUR))) is False
    for change in [{"as_of": AT + SECOND}, {"model_version": "m2"}, {"events": []}, {"inputs": [{**INPUT, "revision": 1}]}]:
        with pytest.raises(ValueError, match="RUN_CONFLICT"):
            run(conn, **change)
    assert conn.execute("select * from prediction_runs").fetchall() == [("F1", AT, "m1", [EVENT], [INPUT], 10)]


@needs_db
@pytest.mark.parametrize("change, is_kept, expected", [({"elapsed_ms": 20}, True, False), ({"events": []}, True, "RUN_CONFLICT"), ({}, False, True)])
def test_concurrent_run_waits_for_the_first(conn, url, change, is_kept, expected):
    assert wait_for_first(conn, url, is_kept, run, lambda c: run(c, **change)) == expected
    assert count(conn, "prediction_runs") == 1


@pytest.mark.parametrize("change", [
    {"forecast_id": ""}, {"as_of": AT.isoformat()}, {"as_of": AT.replace(tzinfo=None)}, {"model_version": None}, {"elapsed_ms": -1},
    {"elapsed_ms": 1.5}, {"elapsed_ms": 2**31}, {"events": None}, {"events": [{**EVENT, "event_id": None}]},
    {"events": [{k: v for k, v in EVENT.items() if k != "end_model_version"}]}, {"events": [{**EVENT, "predicted_end_at": AT}]},
    {"inputs": [{**INPUT, "payload": {}}]}, {"inputs": [{**INPUT, "revision": None}]},
])
def test_broken_run_is_refused_before_the_database(change):
    with pytest.raises(ValueError, match="INVALID_RUN"):
        run(None, **change)


@needs_db
def test_forecast_and_run_are_stored_together_or_not_at_all(conn):
    conn.execute("insert into event_venues (event_venue_id, name) values ('VENUE-1', '잠실') on conflict do nothing")
    header = {"forecast_id": "F1", "event_venue_id": "VENUE-1", "model_version": "m1", "as_of": now(conn).replace(microsecond=0),
              "status": "UNKNOWN", "reason": "NO_SESSION"}

    def publish(**changes):
        with conn.transaction():
            is_new = demand_store.publish(conn, header, [])
            return is_new and run(conn, as_of=header["as_of"], events=[{**EVENT, "predicted_end_at": None}], inputs=[], **changes)

    with pytest.raises(ValueError, match="INVALID_RUN"):
        publish(elapsed_ms=-1)
    assert count(conn, "demand_forecasts") == count(conn, "prediction_runs") == 0
    assert publish() is True and publish(elapsed_ms=99) is False
    assert conn.execute("select elapsed_ms from prediction_runs join demand_forecasts using (forecast_id)").fetchall() == [(10,)]


# --- 마이그레이션 ---


def alembic_config():
    return Config(str(Path(__file__).parents[1] / "alembic.ini"))


def test_migration_follows_0022_with_a_single_head():
    """0021(#569)이 들어와 0022의 부모가 바뀌어도 그대로 통과해야 한다."""
    scripts = ScriptDirectory.from_config(alembic_config())
    assert scripts.get_revision("0023").down_revision == "0022" and len(scripts.get_heads()) == 1


@needs_db
def test_migration_goes_down_and_up_alone(monkeypatch):
    def tables(conn):
        return conn.execute("select to_regclass('prediction_observations') is not null, to_regclass('prediction_runs') is not null,"
                            " to_regproc('refuse_observation_change') is not null, to_regclass('demand_forecasts') is not null").fetchone()

    with temp_db() as url, psycopg.connect(url, autocommit=True) as conn:
        monkeypatch.setenv("DATABASE_URL", url)
        append(conn, make())
        command.downgrade(alembic_config(), "0022")
        assert tables(conn) == (False, False, False, True)
        command.upgrade(alembic_config(), "0023")
        assert tables(conn) == (True, True, True, True)
        assert append(conn, make()) is True and run(conn) is True


STUB_0021 = ("0021", "0020", "create table stub_0021 (id int)")  # #569의 실제 파일이 아닌 대역
MERGE = ("0024", ("0021", "0023"), "select 1")


def make_scripts(folder, parent_of_0022, *extra):
    """0020까지의 실제 파일, 부모를 정한 0022, 실제 0023에 extra를 더한 revision 폴더의 설정.

    부를 때마다 새 폴더를 쓴다. 같은 파일을 고쳐 쓰면 앞의 .pyc가 읽힐 수 있다.
    """
    folder.mkdir()
    real = ScriptDirectory.from_config(alembic_config())
    for script in [*real.iterate_revisions("0020", "base"), real.get_revision("0023")]:
        shutil.copy(script.path, folder)
    text, changed = re.subn(r"^down_revision = .*$", f'down_revision = "{parent_of_0022}"',
                            Path(real.get_revision("0022").path).read_text(encoding="utf-8"), flags=re.M)
    assert changed == 1
    (folder / "0022_copy.py").write_text(text, encoding="utf-8")
    for revision, parent, sql in extra:
        (folder / f"{revision}_stub.py").write_text(
            f"from alembic import op\nrevision = {revision!r}\ndown_revision = {parent!r}\nbranch_labels = depends_on = None\n"
            f"def upgrade():\n    op.execute({sql!r})\n", encoding="utf-8")
    config = alembic_config()
    config.set_main_option("version_locations", str(folder))
    return config


def heads(config):
    return sorted(ScriptDirectory.from_config(config).get_heads())


def applied(conn):
    """(DB에 적힌 revision, 0021의 표가 있는지)"""
    return ([r[0] for r in conn.execute("select version_num from alembic_version order by 1").fetchall()],
            conn.execute("select to_regclass('stub_0021') is not null").fetchone()[0])


@pytest.fixture
def before_0022(monkeypatch):
    """0020까지만 적용한 DB. 저장소에 0021이나 0024가 생겨도 여기서는 되돌리고 시작한다."""
    with temp_db() as url, psycopg.connect(url, autocommit=True) as conn:
        monkeypatch.setenv("DATABASE_URL", url)
        command.downgrade(alembic_config(), "0020")
        assert applied(conn) == (["0020"], False)
        yield conn


@needs_db
def test_0021_before_the_first_install_makes_one_line(before_0022, tmp_path):
    config = make_scripts(tmp_path / "line", "0021", STUB_0021)
    line = ScriptDirectory.from_config(config).iterate_revisions("0023", "0020")
    assert heads(config) == ["0023"] and [s.revision for s in line] == ["0023", "0022", "0021"]
    command.upgrade(config, "head")
    assert applied(before_0022) == (["0023"], True) and append(before_0022, make()) is True


@needs_db
@pytest.mark.parametrize("installed", ["0022", "0023"])
def test_0021_after_install_needs_a_merge_revision(before_0022, tmp_path, installed):
    conn = before_0022
    command.upgrade(make_scripts(tmp_path / "now", "0020"), installed)
    if installed == "0023":
        append(conn, make())
    parallel = make_scripts(tmp_path / "parallel", "0020", STUB_0021)
    assert heads(parallel) == ["0021", "0023"]
    with pytest.raises(CommandError):  # head가 둘이면 head로 올리지 못한다
        command.upgrade(parallel, "head")
    assert applied(conn) == ([installed], False)

    merged = make_scripts(tmp_path / "merged", "0020", STUB_0021, MERGE)
    assert heads(merged) == ["0024"]
    command.upgrade(merged, "head")
    assert applied(conn) == (["0024"], True)
    assert append(conn, make()) is (installed == "0022")  # 0023에서 쌓은 관측은 그대로 있다


@needs_db
def test_changing_the_parent_after_install_skips_0021(before_0022, tmp_path):
    """금지하는 이유. head는 하나이고 오류도 없지만 0021의 표가 생기지 않는다."""
    command.upgrade(make_scripts(tmp_path / "now", "0020"), "head")
    changed = make_scripts(tmp_path / "changed", "0021", STUB_0021)
    command.upgrade(changed, "head")
    assert heads(changed) == ["0023"] and applied(before_0022) == (["0023"], False)
