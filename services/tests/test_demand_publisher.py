"""회차와 호출 조회 → 모델 → 저장의 연결. 모델은 시험용 가짜이고 조회와 저장의 세부는 각 시험이 본다."""

import os
import re
import statistics
import sys
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

import worker_predict
from prediction import demand_worker as worker

KST = timezone(timedelta(hours=9))
AS_OF = datetime(2027, 1, 5, 11, 5, tzinfo=timezone.utc)  # 20:05 KST
PROFILES = {"test_only": 1}
# 재생 자료가 없는 회차: 예정 종료만 있고 이닝과 점수 차를 모른다
SESSION = {
    "id": "session_test",
    "kind": "CONCERT",
    "starts_at": AS_OF - timedelta(hours=2),
    "expected_end_at": AS_OF + timedelta(minutes=10),
    "attendance": 1000,
    "inning": None,
    "score_gap": None,
    "capacity": None,
    "kopis_hall_id": None,
}
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def context(as_of=AS_OF):
    return worker.make_context("venue_test", as_of, PROFILES)


@pytest.fixture
def models(monkeypatch):
    """models[모듈] = {(구간 순번, 격자 순번): 값}으로 그 모델의 결과를 바꾼다. 값이 ...이면 칸을 뺀다."""
    changes = {name: {} for name in worker.MODULES}

    def finish(name, ctx, cells):
        for (slot, origin), value in changes[name].items():
            key = ctx["starts"][slot], ctx["origins"][origin]
            cells[key] = value
        return {key: v for key, v in cells.items() if v is not ...}

    def egress(ctx, events):
        people = sum(e["attendance"] for e in events) // 100
        return finish(
            "crowd_egress",
            ctx,
            {(s, o): people for s in ctx["starts"] for o in ctx["origins"]},
        )

    def taxi(ctx, events, exits):
        cells = {k: None if v is None else v // 5 for k, v in exits.items()}
        return finish("taxi_demand", ctx, cells)

    def party(ctx, people, calls):
        def team(key):
            name = f"{ctx['forecast_id']}:{key[0]:%H%M}:{key[1]}"
            return {"id": name, "size": 2, "pool": False}

        cells = {k: None if v is None else [team(k)] * (v > 0) for k, v in people.items()}
        return finish("new_parties", ctx, cells)

    predicts = (lambda session, as_of: {**session, "method": "TEST"}, egress, taxi, party)
    for name, predict in zip(worker.MODULES, predicts, strict=True):
        module = SimpleNamespace(predict=predict)
        monkeypatch.setitem(sys.modules, f"prediction.{name}", module)
    return changes


def fail_model(monkeypatch, name, error):
    """models를 쓴 시험에서 그 모델이 예외를 내게 한다."""

    def fail(*args):
        raise error

    monkeypatch.setattr(sys.modules[f"prediction.{name}"], "predict", fail)


@pytest.fixture
def given(monkeypatch):
    """조회 결과를 정한다. 예외를 넣으면 조회가 실패한다."""
    box = SimpleNamespace(sessions=[SESSION], calls=[], as_of=AS_OF)

    def give(name):
        def read(conn, _):
            found = getattr(box, name)
            if isinstance(found, Exception):
                raise found
            return found

        monkeypatch.setattr(worker.demand_inputs, f"read_{name}", read)

    give("sessions")
    give("calls")
    monkeypatch.setattr(worker, "read_clock", lambda conn: box.as_of)
    return box


@pytest.fixture
def published(monkeypatch):
    saved = []
    monkeypatch.setattr(
        worker.demand_store,
        "publish",
        lambda conn, header, rows: saved.append((header, rows)) or True,
    )
    return saved


@pytest.mark.parametrize(
    "second, first",
    [(-1, "20:15"), (0, "20:15"), (1, "20:20"), (300, "20:20"), (14_100, "00:10")],
)
def test_first_slot_boundary(second, first):
    starts = context(AS_OF + timedelta(seconds=second))["starts"]
    assert f"{starts[0].astimezone(KST):%H:%M}" == first
    assert [b - a for a, b in zip(starts, starts[1:])] == [timedelta(minutes=5)] * 2


def test_clock_is_utc():
    row = (AS_OF.astimezone(KST),)
    conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: row))
    now = worker.read_clock(conn)
    assert now == AS_OF and now.utcoffset() == timedelta(0)


def test_assumed_profiles_are_marked(models, given, published):
    version = worker.run_once(None, "venue_test", PROFILES)[0]["model_version"]
    assert "ASM" not in version
    assumed = PROFILES | {"assumed": True}
    version = worker.run_once(None, "venue_test", assumed)[0]["model_version"]
    assert version.endswith("+ASM")


def test_session_without_replay_fills_every_cell(models, given, published):
    header, rows, is_new = worker.run_once(None, "venue_test", PROFILES)
    assert published == [(header, rows)] and is_new
    assert set(header) == {
        "forecast_id",
        "event_venue_id",
        "model_version",
        "as_of",
        "status",
        "reason",
    }
    assert (header["status"], header["reason"], header["as_of"]) == ("OK", None, AS_OF)
    assert len({(r["start_at"], r["origin"]) for r in rows}) == len(rows) == 24
    assert {(r["status"], r["exits"], r["taxi_people"]) for r in rows} == {("OK", 10, 2)}
    assert len({p["id"] for r in rows for p in r["parties"]}) == 24


def test_app_and_sumo_share_one_calculation(models, given, published):
    """SUMO는 DB 없이 build_rows를 부른다. 같은 입력이면 앱이 발행한 행과 같다."""
    _, rows, _ = worker.run_once(None, "venue_test", PROFILES)
    assert worker.build_rows(context(), [SESSION], []) == rows


@pytest.mark.parametrize("value", [None, ...])
@pytest.mark.parametrize(
    "module, reason",
    [
        ("crowd_egress", "EXITS_UNKNOWN"),
        ("taxi_demand", "TAXI_PEOPLE_UNKNOWN"),
        ("new_parties", "PARTIES_UNKNOWN"),
    ],
)
def test_unknown_cell_is_not_zero(models, given, published, module, reason, value):
    models[module][0, 0] = value
    models["taxi_demand"][1, 1] = 0  # 0명은 아는 값이다
    header, rows, _ = worker.run_once(None, "venue_test", PROFILES)
    unknown = [r for r in rows if r["status"] == "UNKNOWN"]
    assert header["status"] == "OK" and len(rows) == 24 and len(unknown) == 1
    assert (unknown[0]["start_at"], unknown[0]["origin"]) == (
        context()["starts"][0],
        worker.ORIGINS[0],
    )
    assert unknown[0]["reason"] == reason
    assert [unknown[0][k] for k in ("exits", "taxi_people", "parties")] == [None] * 3
    zero = next(r for r in rows if r["taxi_people"] == 0)
    assert (zero["status"], zero["exits"], zero["parties"]) == ("OK", 10, [])


@pytest.mark.parametrize(
    "name, result, reason",
    [
        ("calls", ValueError("CALL_WRITES_PENDING"), "CALL_WRITES_PENDING"),  # 늦은 데이터
        ("calls", ValueError("could not parse 3"), "INVALID_INPUT"),
        ("sessions", ValueError("INPUT_INVALID"), "INPUT_INVALID"),
        ("sessions", [], "NO_SESSION"),  # 미수집일 수 있어 0명으로 발행하지 않는다
    ],
)
def test_late_or_missing_input_is_unknown_as_a_whole(
    models, given, published, name, result, reason
):
    setattr(given, name, result)
    header, rows, _ = worker.run_once(None, "venue_test", PROFILES)
    assert (header["status"], header["reason"], rows) == ("UNKNOWN", reason, [])
    assert published == [(header, [])]


def test_all_cells_unknown_is_unknown_as_a_whole(models, given, published):
    models["crowd_egress"].update({(s, o): None for s in range(3) for o in range(8)})
    header, rows, _ = worker.run_once(None, "venue_test", PROFILES)
    assert (header["status"], header["reason"]) == ("UNKNOWN", "ALL_CELLS_UNKNOWN")
    assert rows == []


@pytest.mark.parametrize(
    "module, value", [("crowd_egress", -1), ("taxi_demand", 1.5), ("new_parties", {})]
)
def test_wrong_model_output_is_unknown(models, given, published, module, value):
    models[module][0, 0] = value
    header, _, _ = worker.run_once(None, "venue_test", PROFILES)
    assert header["reason"] == "INVALID_MODEL_OUTPUT"


PARTY = {"id": f"{context()['forecast_id']}:test", "size": 4, "pool": False}


@pytest.mark.parametrize(
    "cells",
    [
        [[{**PARTY, "size": 5}]],
        [[{**PARTY, "size": 0}]],
        [[{**PARTY, "size": True}]],
        [[{**PARTY, "pool": None}]],
        [[{**PARTY, "id": "다른 예측:test"}]],
        [[{**PARTY, "id": f"다른 예측:{PARTY['id']}"}]],
        [[{**PARTY, "id": ["test"]}]],
        [[{**PARTY, "id": PARTY["id"] + "\0"}]],  # 아래 셋은 jsonb에 넣지 못한다
        [[{**PARTY, "id": PARTY["id"] + "\ud800"}]],
        [[{**PARTY, "id": PARTY["id"] + "\udfff"}]],
        [[{"id": PARTY["id"], "size": 4}]],
        [["test"]],
        [[PARTY, PARTY]],  # 한 칸 안의 중복
        [[PARTY], [PARTY]],  # 다른 칸과의 중복
    ],
)
def test_wrong_party_is_published_as_unknown(models, given, published, cells):
    """저장 단계까지 가면 예외로 끝나 아무 문서도 남지 않는다."""
    models["new_parties"][0, 0] = [PARTY]
    assert worker.run_once(None, "venue_test", PROFILES)[0]["status"] == "OK"
    models["new_parties"].update({(0, n): cell for n, cell in enumerate(cells)})
    header, rows, _ = worker.run_once(None, "venue_test", PROFILES)
    assert (header["status"], header["reason"]) == ("UNKNOWN", "INVALID_MODEL_OUTPUT")
    assert rows == [] and published[-1] == (header, [])


@pytest.mark.parametrize("name", worker.MODULES)
def test_only_a_missing_model_is_unknown(models, given, published, monkeypatch, name):
    monkeypatch.setitem(sys.modules, f"prediction.{name}", None)
    header, _, _ = worker.run_once(None, "venue_test", PROFILES)
    assert header["reason"] == "MODEL_NOT_INSTALLED"

    def broken(path):
        raise ModuleNotFoundError("No module named 'numpy'", name="numpy")

    monkeypatch.setattr(worker, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        worker.run_once(None, "venue_test", PROFILES)
    assert len(published) == 1  # 설치된 모델의 고장은 미상으로 숨기지 않는다


@pytest.mark.parametrize("name", ["sessions", "calls"])
def test_database_failure_publishes_nothing(models, given, published, name):
    setattr(given, name, psycopg.OperationalError("down"))
    with pytest.raises(psycopg.OperationalError):
        worker.run_once(None, "venue_test", PROFILES)
    assert published == []


@pytest.fixture
def venue(url):
    """(연결, 새 행사장). 시험마다 행사장이 달라 발행 순서가 섞이지 않는다."""
    with psycopg.connect(url, autocommit=True) as conn:
        yield conn, add_venue(conn)


def add_venue(conn):
    return conn.execute(
        "insert into event_venues (name) values ('발행 시험') returning event_venue_id"
    ).fetchone()[0]


def add_session(conn, venue_id):
    conn.execute(
        "insert into event_sessions (event_venue_id, name, kind, starts_at,"
        " expected_end_at, attendance) values (%s, '시험 공연', 'CONCERT',"
        " now() - interval '2 hours', now() + interval '20 minutes', 1000)",
        (venue_id,),
    )


def count(conn, venue_id):
    return conn.execute(
        "select count(distinct f.forecast_id), count(r.origin) from demand_forecasts f"
        " left join demand_forecast_rows r using (forecast_id) where event_venue_id = %s",
        (venue_id,),
    ).fetchone()


@needs_db
def test_publish_retry_conflict_and_order(models, given, venue):
    conn, venue_id = venue
    given.as_of = conn.execute("select date_trunc('second', now())").fetchone()[0]
    header, _, is_new = worker.run_once(conn, venue_id, PROFILES)
    assert is_new and count(conn, venue_id) == (1, 24)
    assert conn.execute(
        "select valid_until - issued_at <= interval '120 seconds', dispatch_enabled,"
        " as_of <= issued_at from demand_forecasts where forecast_id = %s",
        (header["forecast_id"],),
    ).fetchone() == (True, False, True)

    assert worker.run_once(conn, venue_id, PROFILES)[2] is False
    models["taxi_demand"][0, 0] = 0
    with pytest.raises(ValueError, match="FORECAST_CONFLICT"):
        worker.run_once(conn, venue_id, PROFILES)
    given.as_of -= timedelta(minutes=1)
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        worker.run_once(conn, venue_id, PROFILES)
    assert count(conn, venue_id) == (1, 24)


@needs_db
@pytest.mark.parametrize(
    "reason, is_from_model, is_kept",
    [
        ("CALL_REBOOKED_AFTER_AS_OF", False, False),
        ("CALL_CHANGED_AFTER_AS_OF", False, False),
        ("CALL_WRITES_PENDING", False, True),
        ("CALL_REBOOKED_AFTER_AS_OF", True, True),  # 모델은 앞 OK를 만료시키지 못한다
        ("CALL_CHANGED_AFTER_AS_OF", True, True),
    ],
)
def test_only_a_moved_call_expires_the_last_ok_early(
    models, given, venue, monkeypatch, reason, is_from_model, is_kept
):
    """앞의 OK도 옮긴 일행을 지금 칸에서 뺐다고 볼 수 없다. 추천이 읽는 조건으로 본다."""
    conn, venue_id = venue

    def read_usable():
        return conn.execute(
            "select forecast_id from demand_forecasts where event_venue_id = %s"
            " and status = 'OK' and as_of <= issued_at and issued_at <= clock_timestamp()"
            " and valid_until > clock_timestamp() order by issued_at desc limit 1",
            (venue_id,),
        ).fetchone()

    now = conn.execute("select date_trunc('second', now())").fetchone()[0]
    given.as_of = now - timedelta(minutes=1)
    last = worker.run_once(conn, venue_id, PROFILES)[0]["forecast_id"]
    assert read_usable() == (last,)
    given.as_of = now
    if is_from_model:
        fail_model(monkeypatch, "new_parties", ValueError(reason))
        reason = "INVALID_INPUT"
    else:
        given.calls = ValueError(reason)
    header, _, is_new = worker.run_once(conn, venue_id, PROFILES)
    assert (header["status"], header["reason"], is_new) == ("UNKNOWN", reason, True)
    assert read_usable() == ((last,) if is_kept else None)


@needs_db
def test_failure_in_the_middle_leaves_nothing(models, given, venue):
    conn, venue_id = venue
    given.as_of = conn.execute("select date_trunc('second', now())").fetchone()[0]
    conn.execute(
        "alter table demand_forecast_rows add constraint stop_last"
        f" check (origin <> '{worker.ORIGINS[-1]}') not valid"
    )
    try:
        with pytest.raises(psycopg.errors.CheckViolation):
            worker.run_once(conn, venue_id, PROFILES)
    finally:
        conn.execute("alter table demand_forecast_rows drop constraint stop_last")
    assert count(conn, venue_id) == (0, 0)
    assert worker.run_once(conn, venue_id, PROFILES)[2] and count(conn, venue_id) == (1, 24)


@needs_db
def test_clock_is_rounded_up_and_already_passed(venue):
    conn, _ = venue
    read_now = "select clock_timestamp()"
    before = conn.execute(read_now).fetchone()[0]
    as_of = worker.read_clock(conn)
    assert before <= as_of <= conn.execute(read_now).fetchone()[0]
    assert as_of.microsecond == 0


@needs_db
def test_session_changed_while_waiting_is_not_used(models, venue, url, monkeypatch):
    """기준 시각 전에 시작한 저장을 기다리는 사이 회차가 바뀌어도 먼저 읽은 회차로 계산한다."""
    conn, venue_id = venue
    add_session(conn, venue_id)
    waits = []
    with psycopg.connect(url) as writer:
        writer.execute("select 1")

        def commit_late(seconds):  # 기준 시각이 지난 뒤, 호출을 읽기 전이다
            waits.append(seconds)
            writer.execute(
                "update event_sessions set attendance = 9000 where event_venue_id = %s",
                (venue_id,),
            )
            writer.commit()

        monkeypatch.setattr(worker.demand_inputs.time, "sleep", commit_late)
        header, rows, _ = worker.run_once(conn, venue_id, PROFILES)
    assert waits and header["status"] == "OK"
    assert {r["exits"] for r in rows} == {10}  # 9000명이면 90이다
    sessions = worker.demand_inputs.read_sessions(conn, venue_id)
    assert [s["attendance"] for s in sessions] == [9000]


@needs_db
def test_real_read_to_write_time(models, venue):
    """실제 조회와 저장을 잇고 시간을 잰다. 값은 pytest -s로 본다. 모델이 가짜라 모델 시간은 빠진다.

    기준 시각의 초가 될 때까지 기다리는 1초 미만도 들어 있다.
    """
    conn, empty_venue = venue
    header, rows, is_new = worker.run_once(conn, empty_venue, PROFILES)
    assert (header["reason"], rows, is_new) == ("NO_SESSION", [], True)

    took = []
    for venue_id in [add_venue(conn) for _ in range(20)]:
        add_session(conn, venue_id)
        began = time.perf_counter()
        header, _, is_new = worker.run_once(conn, venue_id, PROFILES)
        took.append(time.perf_counter() - began)
        assert (header["status"], header["reason"], is_new) == ("OK", None, True)
        assert count(conn, venue_id) == (1, 24)
    print(
        f"조회~저장 n={len(took)} 평균 {statistics.mean(took):.4f}초"
        f" 최대 {max(took):.4f}초"
    )
    assert max(took) < worker_predict.INTERVAL


def set_demand(monkeypatch, venue_id="venue_test", profiles='{"test_only": 1}'):
    for name, value in zip(worker_predict.DEMAND_SETTINGS, (venue_id, profiles)):
        monkeypatch.setenv(name, value)


class Stop(BaseException):
    """끝없이 도는 main을 시험에서 멈춘다. 워커는 Exception을 잡고 계속 돈다."""


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(worker_predict.psycopg, "connect", lambda *a, **k: nullcontext())


@pytest.mark.parametrize("values", [("", ""), ("venue_test", ""), ("", "{}")])
def test_without_settings_only_the_old_worker_runs(monkeypatch, connected, values):
    def stop(conn):
        raise Stop

    set_demand(monkeypatch, *values)
    monkeypatch.setattr(worker_predict, "run_forecast", stop)
    monkeypatch.setattr(
        worker_predict.threading, "Thread", lambda **k: pytest.fail("발행하면 안 됨")
    )
    with pytest.raises(Stop):
        worker_predict.main()


# 예상하지 못한 오류가 지나온 곳. 발행 함수에서 시험의 fail까지다
PLACES = r"\(worker_predict\.py:\d+ > test_demand_publisher\.py:\d+\)"


class Unprintable(ValueError):
    def __str__(self):
        raise RuntimeError("secret")


@pytest.mark.parametrize(
    "error, logged",
    [
        (TypeError("password=secret"), f"TypeError {PLACES}"),
        (ValueError("password=secret"), f"ValueError {PLACES}"),
        (ValueError("PRIVATE_TOKEN"), f"ValueError {PLACES}"),  # 사유 코드처럼 생긴 비밀값
        (ValueError(Unprintable()), f"ValueError {PLACES}"),
        (Unprintable("OUT_OF_ORDER"), f"Unprintable {PLACES}"),
        (psycopg.ProgrammingError("password=secret"), f"ProgrammingError {PLACES}"),
        (psycopg.OperationalError("password=secret"), "OperationalError"),
        (ValueError("OUT_OF_ORDER"), "ValueError OUT_OF_ORDER"),
    ],
)
def test_demand_failure_is_logged_without_its_text(
    monkeypatch, connected, capsys, error, logged
):
    def fail(*args):
        raise error

    set_demand(monkeypatch)
    monkeypatch.setattr(worker, "run_once", fail)
    worker_predict.publish_demand()
    out = capsys.readouterr().out
    assert re.search(f"다시: {logged}\n", out)
    assert "secret" not in out and "PRIVATE_TOKEN" not in out


@pytest.mark.parametrize("name", worker.MODULES)
@pytest.mark.parametrize(
    "error",
    [
        ValueError("PRIVATE_TOKEN"),
        ValueError("CALL_REBOOKED_AFTER_AS_OF"),  # 앞 OK를 만료시키는 사유는 조회만 낸다
        ValueError("CALL_CHANGED_AFTER_AS_OF"),
        ValueError("NO_SESSION", "PRIVATE_TOKEN"),
        ValueError(Unprintable()),
        Unprintable("PRIVATE_TOKEN"),
    ],
)
def test_model_error_text_is_not_published(
    models, given, published, connected, monkeypatch, capsys, name, error
):
    set_demand(monkeypatch)
    fail_model(monkeypatch, name, error)
    worker_predict.publish_demand()
    [(header, rows)] = published
    assert (header["status"], header["reason"], rows) == ("UNKNOWN", "INVALID_INPUT", [])
    out = capsys.readouterr().out
    assert "UNKNOWN INVALID_INPUT" in out
    assert not any(text in out for text in ("PRIVATE_TOKEN", "CALL_", "secret"))


@pytest.mark.parametrize(
    "name, error",
    [
        ("calls", ValueError("PRIVATE_TOKEN")),
        ("calls", Unprintable("CALL_WRITES_PENDING")),
        ("sessions", ValueError("PRIVATE_TOKEN")),
        ("sessions", ValueError("CALL_REBOOKED_AFTER_AS_OF")),
        ("sessions", Unprintable("INPUT_INVALID")),
    ],
)
def test_unknown_input_reason_is_not_published(models, given, published, name, error):
    setattr(given, name, error)
    header, _, _ = worker.run_once(None, "venue_test", PROFILES)
    assert (header["status"], header["reason"]) == ("UNKNOWN", "INVALID_INPUT")


@pytest.mark.parametrize("reason", worker.CALL_REASONS)
def test_call_reason_is_published_as_it_is(models, given, published, reason):
    given.calls = ValueError(reason)
    assert worker.run_once(None, "venue_test", PROFILES)[0]["reason"] == reason


@pytest.mark.parametrize(
    "module, reasons",
    [
        (worker.demand_inputs, worker.CALL_REASONS),
        (worker.demand_store, worker_predict.STORE_REASONS),
    ],
)
def test_every_reason_in_the_code_is_known(module, reasons):
    """새 사유를 만들고 목록에 넣지 않으면 INVALID_INPUT이나 코드 위치로만 보인다."""
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert set(re.findall(r'ValueError\("([A-Z_]+)"\)', source)) == set(reasons)


def test_city_failure_is_logged_without_its_text(monkeypatch, capsys):
    def fail(conn):
        raise worker_predict.city.CityError("서울시 PRIVATE_TOKEN")

    monkeypatch.setattr(worker_predict.city, "collect_snapshot", fail)
    worker_predict.collect_city(None)
    out = capsys.readouterr().out
    assert re.search(f"경고: 서울시 .*: CityError {PLACES}\n", out)
    assert "PRIVATE_TOKEN" not in out


def test_broken_settings_do_not_stop_demand(monkeypatch, connected, capsys):
    set_demand(monkeypatch, profiles="{broken")
    worker_predict.publish_demand()
    assert "JSONDecodeError" in capsys.readouterr().out


@pytest.fixture
def runs(monkeypatch, connected):
    calls = []

    def run_once(conn, venue_id, profiles):
        calls.append((venue_id, profiles))
        if venue_id == "venue_broken":
            raise ValueError("OUT_OF_ORDER")
        return {"as_of": AS_OF, "status": "OK", "reason": None}, [], True

    monkeypatch.setattr(worker, "run_once", run_once)
    return calls


def test_each_venue_is_published_once_even_after_another_fails(monkeypatch, runs, capsys):
    set_demand(monkeypatch, " venue_broken, venue_b,,venue_b ")
    worker_predict.publish_demand()
    assert runs == [("venue_broken", PROFILES), ("venue_b", PROFILES)]
    failed, done = capsys.readouterr().out.splitlines()
    assert "venue_broken" in failed and "OUT_OF_ORDER" in failed
    assert "venue_b " in done and "저장" in done


def test_connection_failure_of_one_venue_does_not_stop_the_next(monkeypatch, runs, capsys):
    tries = []

    def connect(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise psycopg.OperationalError("password=secret")
        return nullcontext()

    monkeypatch.setattr(worker_predict.psycopg, "connect", connect)
    set_demand(monkeypatch, "venue_a,venue_b")
    worker_predict.publish_demand()
    assert runs == [("venue_b", PROFILES)]
    assert "secret" not in capsys.readouterr().out


def test_venue_profiles_are_never_shared(monkeypatch, runs, capsys):
    profiles = '{"venue_a": {"test_only": 1}, "venue_c": {"test_only": 3}}'
    set_demand(monkeypatch, "venue_a,venue_b,venue_c", profiles)
    worker_predict.publish_demand()
    assert runs == [("venue_a", {"test_only": 1}), ("venue_c", {"test_only": 3})]
    assert "venue_b: DEMAND_PROFILES에 이 행사장의 값이 없음" in capsys.readouterr().out


def test_one_set_of_profiles_may_hold_a_direction(monkeypatch, runs):
    set_demand(monkeypatch, "venue_a", '{"app_share": 1, "direction": {"다사67004650": 1}}')
    worker_predict.publish_demand()
    assert runs == [("venue_a", {"app_share": 1, "direction": {"다사67004650": 1}})]


def test_null_population_does_not_end_the_old_worker(monkeypatch, connected, capsys):
    """city_snapshots.population_next가 JSON null이면 그 차례만 건너뛴다."""
    row = (AS_OF, 100, None, None, None, None, None)
    conn = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: row))
    forecasts, waits = [], []

    def forecast(_):
        forecasts.append(1)
        if len(forecasts) == 2:
            raise Stop
        worker_predict.city.get_latest_snapshot(conn, AS_OF)

    set_demand(monkeypatch, "", "")
    monkeypatch.setattr(worker_predict, "run_forecast", forecast)
    monkeypatch.setattr(worker_predict, "wait_next", waits.append)
    with pytest.raises(Stop):
        worker_predict.main()
    assert waits == [worker_predict.INTERVAL]
    out = capsys.readouterr().out
    # 오류 원문 없이 난 곳만 남긴다
    assert re.search(r"다시: TypeError \(worker_predict\.py:\d+ > .*\bcity\.py:\d+.*\)\n", out)


def test_old_worker_failure_or_block_does_not_stop_demand(monkeypatch, connected):
    """기존 예측이 한 번 실패한 뒤 잠금에 멈춰 있어도 새 발행은 매분 이어진다."""
    twice, ended = threading.Event(), threading.Event()
    forecasts, publishes, waits = [], [], []
    run_demand = worker_predict.run_demand

    def run_until_stop():
        try:
            run_demand()
        except Stop:  # 다른 오류는 그대로 드러난다
            ended.set()

    def forecast(conn):
        forecasts.append(1)
        if len(forecasts) == 1:
            raise psycopg.OperationalError("down")
        twice.wait(5)  # 여기서 assert하면 워커가 잡고 계속 돈다
        raise Stop

    def publish():
        publishes.append(1)
        if len(publishes) == 2:
            twice.set()
            raise Stop

    set_demand(monkeypatch)
    monkeypatch.setattr(worker_predict, "run_demand", run_until_stop)
    monkeypatch.setattr(worker_predict, "INTERVAL", 3600)  # 새 발행 주기와 무관하다
    monkeypatch.setattr(worker_predict, "run_forecast", forecast)
    monkeypatch.setattr(worker_predict, "publish_demand", publish)
    monkeypatch.setattr(worker_predict, "wait_next", waits.append)
    with pytest.raises(Stop):
        worker_predict.main()
    assert twice.is_set(), "기존 예측이 멈추자 새 발행도 멈춤"
    assert ended.wait(5), "발행 스레드가 끝나지 않음"
    assert sorted(waits) == [60, 3600]
