"""관측이 매분 발행에 반영되는지, 이력이 예측과 함께 저장되는지 본다.

모델과 관측 저장소는 가짜이고 값은 모두 지어냈다. 진짜 event_end.py와 맞는지는 그 모듈이
있을 때만 맨 아래 시험이 본다.
"""

import hashlib
import importlib.util
import json
import os
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest

from prediction import demand_worker as worker
from prediction import live_inputs
from prediction.schedule_estimates import RUNTIME

UTC = timezone.utc
AS_OF = datetime(2027, 1, 5, 11, 5, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
PLANNED = AS_OF + 30 * MINUTE
PROFILES = {"test_only": 1}
MODEL = {"b": [1.5, 2], "a": {"이름": "시험"}}
MODEL_HASH = hashlib.sha256('{"a":{"이름":"시험"},"b":[1.5,2]}'.encode()).hexdigest()
HEADER = {"forecast_id", "event_venue_id", "model_version", "as_of", "status", "reason"}
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def make_session(session_id="game", **changes):
    return {
        "id": session_id,
        "kind": "BASEBALL",
        "starts_at": AS_OF - 180 * MINUTE,
        "expected_end_at": PLANNED,
        "attendance": 1000,
        "inning": None,
        "score_gap": None,
        "capacity": None,
        "kopis_hall_id": None,
        **changes,
    }


def observe(kind, payload, name=None, observed=AS_OF - MINUTE, **changes):
    return {
        "schema_version": 1,
        "source": "FEED",
        "source_event_id": name or kind,
        "event_session_id": "game",
        "kind": kind,
        "revision": 0,
        "op": "UPSERT",
        "observed_at": observed and observed.isoformat(),
        "received_at": (observed or AS_OF - MINUTE).isoformat(),
        "payload": payload,
        **changes,
    }


def pitch(no, observed=AS_OF - MINUTE, name=None, changes=None, **record):
    payload = {
        "inning": 9,
        "bottom": 1,
        "outs": 2,
        "bases": 0,
        "home": 3,
        "away": 5,
        "balls": 0,
        "strikes": 0,
        "pitch_no": no,
        **(changes or {}),
    }
    return observe("PITCH", payload, name or f"pitch-{no}", observed, **record)


def end_at(at, **changes):
    return observe("END", {"confirmed_end_at": at.isoformat()}, **changes)


def key(record):
    return {k: record[k] for k in ("source", "source_event_id", "revision")}


def predict_end(session, as_of):
    """#563과 같은 입출력. 투구가 있으면 10분 뒤, 없으면 예정에 끝난다."""
    if at := session.get("confirmed_end_at"):
        return {**session, "method": "CONFIRMED", "end_samples": [at]}
    method, middle = "SCHEDULE", session["expected_end_at"]
    if "pitch" in session:
        method, middle = "PITCH_RIDGE", as_of + 10 * MINUTE
    if middle is None:
        raise ValueError("END_UNKNOWN")
    samples = [middle - 5 * MINUTE, middle, middle + 5 * MINUTE]
    return {**session, "method": method, "end_samples": samples}


@pytest.fixture
def box(monkeypatch):
    """가짜 모델, 조회, 저장소를 잇고 모든 결과를 모은다."""
    box = SimpleNamespace(
        sessions=[make_session()], calls=[], records=[], runs=[], seen=[], is_new=True
    )

    def egress(ctx, events):
        box.seen.append(events)
        people = sum(e["attendance"] for e in events) // 100
        return {(s, o): people for s in ctx["starts"] for o in ctx["origins"]}

    predicts = {
        "event_end": predict_end,
        "crowd_egress": egress,
        "taxi_demand": lambda ctx, events, exits: exits,
        "new_parties": lambda ctx, people, calls: {k: [] for k in people},
    }
    for name, predict in predicts.items():
        module = SimpleNamespace(predict=predict, model=lambda: MODEL)
        monkeypatch.setitem(sys.modules, f"prediction.{name}", module)

    def latest(conn, session_id, as_of):
        assert as_of == AS_OF or box.is_db
        return [r for r in box.records if r["event_session_id"] == session_id]

    def read_calls(conn, ctx):
        if isinstance(box.calls, Exception):
            raise box.calls
        return box.calls

    box.is_db = False
    box.store = SimpleNamespace(latest=latest, save_run=lambda conn, *run: box.runs.append(run))
    monkeypatch.setitem(sys.modules, live_inputs.STORE, box.store)
    monkeypatch.setattr(worker.demand_inputs, "read_sessions", lambda *a: box.sessions)
    monkeypatch.setattr(worker.demand_inputs, "read_calls", read_calls)
    monkeypatch.setenv("DEMAND_OBSERVATIONS", "1")
    return box


@pytest.fixture
def run(box, monkeypatch):
    """한 번 돌리고 (문서, 행, events, inputs)를 준다."""
    monkeypatch.setattr(worker, "read_clock", lambda conn: AS_OF)
    monkeypatch.setattr(worker.demand_store, "publish", lambda *a: box.is_new)
    conn = SimpleNamespace(transaction=nullcontext)

    def run(*records):
        box.records = list(records)
        header, rows, _ = worker.run_once(conn, "venue_test", PROFILES)
        assert set(header) == HEADER
        return header, rows, *box.runs[-1][3:5]

    return run


def get_end(events):
    (event,) = events
    at = event["predicted_end_at"]
    return event["method"], at and datetime.fromisoformat(at), event["status"]


@pytest.mark.parametrize("value", [None, "", "0", "true"])
def test_default_mode_needs_no_store(box, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("DEMAND_OBSERVATIONS")
    else:
        monkeypatch.setenv("DEMAND_OBSERVATIONS", value)
    monkeypatch.setitem(sys.modules, live_inputs.STORE, None)
    monkeypatch.setattr(worker, "read_clock", lambda conn: AS_OF)
    monkeypatch.setattr(worker.demand_store, "publish", lambda *a: True)
    header, rows, is_new = worker.run_once(None, "venue_test", PROFILES)
    assert (header["status"], len(rows), is_new) == ("OK", 24, True)


def test_enabled_without_store_publishes_nothing(box, run, monkeypatch):
    monkeypatch.setitem(sys.modules, live_inputs.STORE, None)
    monkeypatch.setattr(worker.demand_store, "publish", lambda *a: pytest.fail("발행"))
    with pytest.raises(RuntimeError, match="OBSERVATIONS_NOT_INSTALLED"):
        run()


def test_without_observations_the_plan_is_used(box, run):
    header, rows, events, inputs = run()
    assert (header["status"], len(rows), inputs) == ("OK", 24, [])
    assert get_end(events) == ("SCHEDULE", PLANNED, "OK")
    assert events[0]["end_model_version"] == "SCHEDULE"
    forecast_id, as_of, version, *_, elapsed_ms = box.runs[0]
    assert (forecast_id, as_of) == (header["forecast_id"], AS_OF)
    assert version == header["model_version"]
    assert type(elapsed_ms) is int and elapsed_ms >= 0


def test_confirmed_end_beats_pitches_and_delay(box, run):
    ended = AS_OF - 7 * MINUTE
    end = end_at(ended)
    _, _, events, inputs = run(end, pitch(1), observe("SHOW", {"delay_min": 20}))
    assert get_end(events) == ("CONFIRMED", ended, "OK")
    assert events[0]["end_model_version"] == "CONFIRMED"
    assert inputs == [key(end)]
    (given,) = box.seen[0]
    assert given["confirmed_end_at"] == ended and "pitch" not in given
    assert given["expected_end_at"] == PLANNED  # 지연을 더하지 않는다


def test_operator_end_beats_a_later_feed(run):
    ended = AS_OF - 20 * MINUTE
    operator = end_at(ended, name="a", source="OPERATOR", observed=AS_OF - 15 * MINUTE)
    licensed = end_at(AS_OF - 9 * MINUTE, name="b", source="LICENSED")
    _, _, events, inputs = run(end_at(AS_OF - 5 * MINUTE, name="c"), licensed, operator)
    assert get_end(events)[1] == ended and inputs == [key(operator)]


@pytest.mark.parametrize(
    "value",
    [
        (AS_OF + MINUTE).isoformat(),  # 아직 오지 않은 종료
        (AS_OF - 200 * MINUTE).isoformat(),  # 시작 전
        "2027-01-05T11:00:00",  # 시간대 없음
        "곧",
        None,
    ],
)
def test_wrong_confirmed_end_is_not_used(run, value):
    _, _, events, inputs = run(observe("END", {"confirmed_end_at": value}))
    assert get_end(events) == ("SCHEDULE", PLANNED, "OK") and inputs == []


def test_pitches_are_ordered_and_corrected(box, run):
    old = pitch(2, AS_OF - 3 * MINUTE, name="old")
    fixed = pitch(2, AS_OF - 2 * MINUTE, name="fixed", changes={"outs": 1})
    first = pitch(1, AS_OF - 4 * MINUTE)
    _, _, events, inputs = run(pitch(3), old, first, fixed)
    now = box.seen[0][0]["pitch"]
    times = {"observed_at": AS_OF - MINUTE, "received_at": AS_OF - MINUTE}
    assert now == {**pitch(3)["payload"], **times, "recent": now["recent"]}
    assert [(p["pitch_no"], p["outs"]) for p in now["recent"]] == [(1, 2), (2, 1)]
    times = {"observed_at": AS_OF - 4 * MINUTE, "received_at": AS_OF - 4 * MINUTE}
    assert now["recent"][0] == {**first["payload"], **times}
    assert get_end(events) == ("PITCH_RIDGE", AS_OF + 10 * MINUTE, "OK")
    assert events[0]["end_model_version"] == MODEL_HASH
    assert inputs == [key(pitch(3))]  # RIDGE는 현재 투구만 쓴다


def test_only_the_last_20_valid_pitches(box, run):
    broken = pitch(26, changes={"outs": None})
    run(*(pitch(n) for n in range(1, 26)), broken)
    now = box.seen[0][0]["pitch"]
    numbers = [p["pitch_no"] for p in (*now["recent"], now)]  # 현재까지 20개
    assert numbers == list(range(6, 26))


def test_pitches_before_the_start_are_not_used(box, run):
    """시작 전 투구만 있으면 예정으로 돌아가고, 섞여 있으면 시작 뒤의 것만 쓴다."""
    starts_at = AS_OF - 2 * MINUTE
    box.sessions = [make_session(starts_at=starts_at)]
    early = pitch(9, starts_at - timedelta(seconds=1))
    _, _, events, inputs = run(early)
    assert get_end(events) == ("SCHEDULE", PLANNED, "OK") and inputs == []
    assert "pitch" not in box.seen[0][0]

    _, _, events, inputs = run(early, pitch(1, starts_at))
    now = box.seen[-1][0]["pitch"]
    assert (now["pitch_no"], now["recent"]) == (1, [])
    assert events[0]["method"] == "PITCH_RIDGE" and inputs == [key(pitch(1))]


@pytest.mark.parametrize("seconds, method", [(300, "PITCH_RIDGE"), (301, "SCHEDULE")])
def test_stale_pitch_is_not_used(run, seconds, method):
    _, _, events, inputs = run(pitch(1, AS_OF - timedelta(seconds=seconds)))
    assert events[0]["method"] == method and len(inputs) == (method != "SCHEDULE")


@pytest.mark.parametrize(
    "wrong",
    [{"home": True}, {"bases": 8}, {"strikes": "2"}, {"outs": 3}, {"balls": 4}, {"strikes": 3}],
)
def test_wrong_pitch_is_not_used(run, wrong):
    _, _, events, inputs = run(pitch(1, changes=wrong))
    assert events[0]["method"] == "SCHEDULE" and inputs == []


def test_score_is_not_a_pitch(box, run):
    """이닝 점수와 공지는 모델에 넣지 않는다."""
    score = observe("GAME_SCORE", pitch(1)["payload"])
    plan = observe("SHOW_PLAN", {"attendance": 9, "status": "CANCELLED"})
    _, _, events, inputs = run(score, plan)
    assert events[0]["method"] == "SCHEDULE" and inputs == []
    assert box.seen[0][0]["attendance"] == 1000


@pytest.mark.parametrize(
    "method, version, used",
    [
        ("PITCH_RIDGE", MODEL_HASH, [3]),
        ("PITCH_PACE", MODEL_HASH, [1, 2, 3]),
        ("SCHEDULE", "SCHEDULE", []),
    ],
)
def test_method_decides_version_and_used_pitches(run, monkeypatch, method, version, used):
    """투구를 넘겼어도 모델이 예정으로 답하면 썼다고 적지 않는다."""
    found = {"method": method, "attendance": 100, "end_samples": [PLANNED]}
    end = sys.modules["prediction.event_end"]
    monkeypatch.setattr(end, "predict", lambda session, as_of: found)
    _, _, events, inputs = run(pitch(1), pitch(2), pitch(3))
    assert (events[0]["method"], events[0]["end_model_version"]) == (method, version)
    assert inputs == [key(pitch(n)) for n in used]


def test_pace_records_only_the_last_20_numbers(box, run, monkeypatch):
    """번호가 빠지면 넘긴 투구 중 현재 번호 - 20 이하는 모델이 쓰지 않는다."""
    found = {"method": "PITCH_PACE", "attendance": 100, "end_samples": [PLANNED]}
    end = sys.modules["prediction.event_end"]
    given = []
    monkeypatch.setattr(end, "predict", lambda session, as_of: given.append(session) or found)
    _, _, _, inputs = run(*(pitch(n) for n in (10, 30, 31, 50)))
    now = given[0]["pitch"]
    assert [p["pitch_no"] for p in (*now["recent"], now)] == [10, 30, 31, 50]
    assert inputs == [key(pitch(31)), key(pitch(50))]


def test_version_follows_the_loaded_model(run, monkeypatch):
    """파일이 아니라 모델이 들고 있는 계수를 본다. 키 순서는 상관없고 값이 다르면 바뀐다."""
    end = sys.modules["prediction.event_end"]

    def get_version(model):
        monkeypatch.setattr(end, "model", lambda: model)
        return run(pitch(1))[2][0]["end_model_version"]

    assert get_version(dict(reversed(MODEL.items()))) == MODEL_HASH
    assert get_version({**MODEL, "b": [1.5, 3]}) != MODEL_HASH


def test_delay_without_a_plan_is_added_to_the_estimate(box, run):
    session = make_session(expected_end_at=None)
    box.sessions = [session]
    late = observe("SHOW", {"delay_min": 20, "encore_min": 10})
    header, _, events, inputs = run(late)
    end = session["starts_at"] + RUNTIME[session["kind"]] + timedelta(minutes=30)
    assert header["status"] == "OK" and header["model_version"].endswith("+EST")
    assert get_end(events)[0] == "SCHEDULE" and inputs == [key(late)]
    assert datetime.fromisoformat(events[0]["predicted_end_at"]) == end

    header, _, events, inputs = run(late, pitch(1))
    assert header["status"] == "OK" and get_end(events)[0] == "PITCH_RIDGE"
    assert pitch(1)["source_event_id"] in {i["source_event_id"] for i in inputs}


def test_delay_encore_and_attendance_come_from_different_notices(box, run):
    late = observe("SHOW", {"delay_min": 20, "attendance": 3000}, "late")
    encore = observe("SHOW", {"encore_min": 10, "attendance": None}, "encore", AS_OF)
    _, rows, events, inputs = run(late, encore)
    assert get_end(events) == ("SCHEDULE", PLANNED + 30 * MINUTE, "OK")
    assert {r["exits"] for r in rows} == {30}
    assert inputs == [key(encore), key(late)]
    assert box.sessions == [make_session()]  # 읽은 회차는 고치지 않는다


def test_wrong_show_values_are_not_used(box, run):
    wrong = {"delay_min": -1, "encore_min": 601, "attendance": "3000"}
    _, _, events, inputs = run(observe("SHOW", wrong))
    assert get_end(events)[1] == PLANNED and inputs == []
    assert box.seen[0][0]["attendance"] == 1000


def test_cancelled_session_is_left_out(box, run):
    box.sessions = [make_session(), make_session("concert", attendance=500)]
    cancel = observe("SHOW", {"status": "CANCELLED"})
    header, rows, events, inputs = run(cancel, pitch(1))
    assert header["status"] == "OK" and {r["exits"] for r in rows} == {5}
    assert [e["id"] for e in box.seen[0]] == ["concert"]
    assert {e["event_id"]: e["status"] for e in events} == {
        "concert": "OK",
        "game": "CANCELLED",
    }
    assert inputs == [key(cancel)]


def test_all_cancelled_is_unknown_not_zero(run):
    header, rows, events, _ = run(observe("SHOW", {"status": "CANCELLED"}))
    assert (header["status"], rows) == ("UNKNOWN", [])
    assert header["reason"] == "ALL_SESSIONS_CANCELLED"
    assert get_end(events) == ("CANCELLED", None, "CANCELLED")


@pytest.mark.parametrize("reason", worker.demand_store.EXPIRING)
def test_call_reason_comes_before_cancellation(box, run, reason):
    """모두 취소됐어도 앞 OK를 만료시키는 호출 사유를 가리지 않는다."""
    box.calls = ValueError(reason)
    header, _, events, _ = run(observe("SHOW", {"status": "CANCELLED"}))
    assert (header["status"], header["reason"]) == ("UNKNOWN", reason)
    assert get_end(events) == ("CANCELLED", None, "CANCELLED")


@pytest.mark.parametrize("reason", ["ALL_SESSIONS_CANCELLED", "PRIVATE_TOKEN"])
def test_model_reason_is_not_taken_as_it_is(run, monkeypatch, reason):
    def fail(session, as_of):
        raise ValueError(reason)

    monkeypatch.setattr(sys.modules["prediction.event_end"], "predict", fail)
    header, _, events, inputs = run()
    assert (header["status"], header["reason"]) == ("UNKNOWN", "INVALID_INPUT")
    assert get_end(events) == (None, None, "UNKNOWN")
    assert reason not in json.dumps([events, inputs])


def test_failed_session_read_is_recorded_too(box, run, monkeypatch):
    def fail(*args):
        raise ValueError("INPUT_INVALID")

    monkeypatch.setattr(worker.demand_inputs, "read_sessions", fail)
    header, rows, events, inputs = run()
    assert (header["status"], header["reason"]) == ("UNKNOWN", "INPUT_INVALID")
    assert (rows, events, inputs) == ([], [], [])


@pytest.mark.parametrize(
    "changes",
    [
        {"source": ""},
        {"source_event_id": None},
        {"op": "CANCEL"},
        {"schema_version": 2},
        {"revision": True},
        {"payload": None},
        {"observed_at": None},
        {"observed_at": "2027-01-05T11:00:00"},
        {"observed_at": (AS_OF + MINUTE).isoformat()},
        {"received_at": (AS_OF + MINUTE).isoformat()},
        {"received_at": (AS_OF - 2 * MINUTE).isoformat()},  # 관측보다 먼저 받음
    ],
)
def test_unknown_origin_or_time_is_not_used(run, changes):
    record = {**observe("SHOW", {"status": "CANCELLED"}), **changes}
    header, _, events, inputs = run(record)
    assert header["status"] == "OK" and get_end(events)[0] == "SCHEDULE" and inputs == []


def test_unknown_forecast_is_recorded_too(box, run):
    box.calls = ValueError("CALL_WRITES_PENDING")
    header, rows, events, _ = run()
    assert (header["status"], header["reason"]) == ("UNKNOWN", "CALL_WRITES_PENDING")
    assert rows == [] and get_end(events) == ("SCHEDULE", PLANNED, "OK")


def test_missing_end_model_is_recorded_as_unknown(run, monkeypatch):
    monkeypatch.setitem(sys.modules, "prediction.event_end", None)
    header, _, events, inputs = run(pitch(1))
    assert header["reason"] == "MODEL_NOT_INSTALLED"
    assert get_end(events) == (None, None, "UNKNOWN") and inputs == []


def test_no_end_samples_is_unknown(run, monkeypatch):
    found = {"method": "SCHEDULE", "attendance": 100, "end_samples": []}
    end = sys.modules["prediction.event_end"]
    monkeypatch.setattr(end, "predict", lambda session, as_of: found)
    _, _, events, _ = run()
    assert get_end(events) == ("SCHEDULE", None, "UNKNOWN")


@pytest.mark.parametrize("minutes, middle", [([7], 7), ([0, 1, 9], 1), ([0, 2, 4, 30], 3)])
def test_median_of_end_samples(minutes, middle):
    samples = [AS_OF + n * MINUTE for n in minutes]
    assert live_inputs._find_median(samples) == AS_OF + middle * MINUTE


def test_retry_keeps_the_first_run(box, run):
    run()
    box.is_new = False
    run()
    assert len(box.runs) == 1


def test_run_holds_only_keys(run):
    """관측 본문은 이력에 옮기지 않는다."""
    _, _, events, inputs = run(pitch(1), observe("SHOW", {"attendance": 1234}))
    assert all(set(i) == {"source", "source_event_id", "revision"} for i in inputs)
    assert "1234" not in json.dumps([events, inputs])
    assert set(events[0]) == {
        "event_id",
        "method",
        "predicted_end_at",
        "status",
        "end_model_version",
    }


@needs_db
@pytest.mark.parametrize("is_broken", [False, True])
def test_forecast_and_run_are_saved_together(box, url, monkeypatch, is_broken):
    """D의 표 대신 임시 표를 쓴다. 이력 저장이 실패하면 예측도 남지 않는다."""
    box.is_db = True
    with psycopg.connect(url, autocommit=True) as conn:
        venue_id = conn.execute(
            "insert into event_venues (name) values ('관측 시험') returning event_venue_id"
        ).fetchone()[0]
        conn.execute("create temp table test_runs (forecast_id text)")
        as_of = conn.execute("select date_trunc('second', now())").fetchone()[0]
        box.sessions = [make_session(expected_end_at=as_of + 30 * MINUTE)]
        monkeypatch.setattr(worker, "read_clock", lambda conn: as_of)

        def save_run(conn, forecast_id, *_):
            conn.execute("insert into test_runs values (%s)", (forecast_id,))
            if is_broken:
                conn.execute("select 1 / 0")

        box.store.save_run = save_run
        if is_broken:
            with pytest.raises(psycopg.errors.DivisionByZero):
                worker.run_once(conn, venue_id, PROFILES)
        else:
            assert worker.run_once(conn, venue_id, PROFILES)[2]
            assert worker.run_once(conn, venue_id, PROFILES)[2] is False
        saved = conn.execute(
            "select (select count(*) from demand_forecasts where event_venue_id = %s),"
            " (select count(*) from test_runs)",
            (venue_id,),
        ).fetchone()
    assert saved == ((0, 0) if is_broken else (1, 1))


@pytest.mark.skipif(
    importlib.util.find_spec("prediction.event_end") is None, reason="#563 미설치"
)
@pytest.mark.parametrize("name", ["pitch", "end", "plan", "no_plan"])
def test_real_end_model_reads_our_fields(name):
    """회차에 넣는 이름이나 결과의 이름이 진짜 모델과 다르면 여기서 실패한다."""
    from prediction import event_end

    ended = AS_OF - 7 * MINUTE
    given = {
        # 20초마다 하나씩, 마지막이 기준 시각이다
        "pitch": [pitch(281 + n, AS_OF - (19 - n) * MINUTE / 3) for n in range(20)],
        "end": [end_at(ended)],
        "plan": [],
        "no_plan": [observe("SHOW", {"delay_min": 20})],
    }[name]
    session = make_session(expected_end_at=None if name == "no_plan" else PLANNED)
    live = live_inputs.Live()
    records = [live_inputs._parse(r, "game", AS_OF) for r in given]
    live_inputs._apply(live, session, records, AS_OF)
    (event,), inputs = live_inputs.describe(live, AS_OF, lambda _: event_end)
    if name == "no_plan":
        assert (event["status"], event["predicted_end_at"]) == ("UNKNOWN", None)
        assert inputs == []
        return
    assert event["status"] == "OK", event
    if name == "pitch":
        assert len(inputs) == live_inputs.PITCH_USED[event["method"]]
        assert event["end_model_version"] == live_inputs._hash_model(event_end)
    elif name == "end":
        assert event["method"] == event["end_model_version"] == "CONFIRMED"
        assert datetime.fromisoformat(event["predicted_end_at"]) == ended
        assert inputs == [key(given[0])]
    else:
        assert event["method"] == event["end_model_version"] == "SCHEDULE"
        assert inputs == []
