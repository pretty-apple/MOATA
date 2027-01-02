"""공연 공지와 현장 실측 수집. 외부 통신은 모두 가짜이고 XML과 실측은 지어낸 예시다."""

import asyncio
import json
import logging
import os
import socket
import sys
import threading
from contextlib import suppress
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import psycopg
import pytest

from prediction import show_feed

NOW = datetime(2027, 1, 2, 13, 0, tzinfo=timezone.utc)
SHOW, SESSION, KEY = "PF000001", "EXAMPLE-1", "secret-key"
REAL_SESSION = "session-under-test"
FIELDS = {
    "mt20id": SHOW,
    "prfpdfrom": "2027.01.01",
    "prfpdto": "2027.01.03",
    "prfruntime": "1시간 30분",
    "dtguidance": "토요일(16:00,19:00), 일요일(15:00)",
    "updatedate": "2026-12-30 09:00:00",
}


def xml(**changes):
    rows = {**FIELDS, **changes}
    inner = "".join(f"<{k}>{v}</{k}>" for k, v in rows.items() if v is not None)
    head = '<?xml version="1.0" encoding="UTF-8"?>'
    return f"{head}<dbs><db>{inner}</db></dbs>"


def line(**changes):
    return {
        "source_event_id": "gate-1",
        "event_session_id": SESSION,
        "kind": "SHOW",
        "revision": 0,
        "op": "UPSERT",
        "observed_at": "2027-01-02T21:00:00+09:00",
        "payload": {"attendance": 1200},
        **changes,
    }


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(show_feed, "utc_now", lambda: NOW)


@pytest.fixture
def kopis(monkeypatch):
    """answers를 앞에서부터 쓰고 마지막 것은 되풀이한다."""
    state = SimpleNamespace(answers=[(200, xml())], requests=[], waits=[])

    def answer(request):
        state.requests.append(request)
        found = state.answers.pop(0) if len(state.answers) > 1 else state.answers[0]
        if isinstance(found, Exception):
            raise found
        status, body, *headers = found
        return httpx.Response(status, text=body, headers=dict(*headers))

    monkeypatch.setenv("KOPIS_API_KEY", KEY)
    monkeypatch.setattr(show_feed, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(show_feed.time, "sleep", state.waits.append)
    return state


@pytest.fixture
def write(tmp_path):
    def write(*rows):
        path = tmp_path / "operator.jsonl"
        text = "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows)
        path.write_text(text, encoding="utf-8")
        return path

    return write


@pytest.fixture
def database(monkeypatch):
    """DB와 D의 append를 대신한다. 저장은 오류 없이 끝났을 때만 남는다."""
    state = SimpleNamespace(
        saved=[], session=("CONCERT", None), fail=None, connects=0
    )

    class Conn:
        def __enter__(self):
            self.rows = []
            return self

        def __exit__(self, kind, *_):
            if kind is None:
                state.saved += self.rows

        def execute(self, query, args):
            return SimpleNamespace(fetchone=lambda: state.session)

    def connect(*_, **__):
        state.connects += 1
        return Conn()

    def append(conn, record):
        if state.fail and conn.rows:
            raise state.fail
        known = [(r["source_event_id"], r["revision"]) for r in state.saved + conn.rows]
        if (record["source_event_id"], record["revision"]) in known:
            return False
        conn.rows.append(record)
        return True

    monkeypatch.setattr(show_feed.psycopg, "connect", connect)
    monkeypatch.setitem(
        sys.modules, "prediction.observations", SimpleNamespace(append=append)
    )
    return state


def run_kopis(*more, session=SESSION):
    return show_feed.main(
        ["kopis", "--mt20id", SHOW, "--event-session-id", session, *more]
    )


def run_operator(path, *more, session=SESSION):
    return show_feed.main(
        ["operator", "--file", str(path), "--event-session-id", session, *more]
    )


# KOPIS ------------------------------------------------------------------------


def test_plan_has_only_the_announced_times(kopis, capsys):
    assert run_kopis() == 0
    record = json.loads(capsys.readouterr().out)
    assert record.pop("source_event_id").startswith(f"{SHOW}:")
    assert record == {
        "schema_version": 1,
        "source": "KOPIS",
        "event_session_id": SESSION,
        "kind": "SHOW_PLAN",
        "revision": 0,
        "op": "UPSERT",
        "observed_at": "2026-12-30T00:00:00+00:00",
        "received_at": "2027-01-02T13:00:00+00:00",
        "payload": {
            "mt20id": SHOW,
            "period_from": "2027-01-01",
            "period_to": "2027-01-03",
            "schedule_text": "토요일(16:00,19:00), 일요일(15:00)",
            "runtime_text": "1시간 30분",
            "planned_runtime_min": 90,
        },
    }
    url = kopis.requests[0].url
    assert (url.scheme, url.host, url.path) == (
        "https",
        "www.kopis.or.kr",
        f"/openApi/restful/pblprfr/{SHOW}",
    )
    assert dict(url.params) == {"service": KEY}


def test_plan_id_follows_the_content(kopis, monkeypatch):
    first = show_feed.collect_plan(SHOW, SESSION)
    monkeypatch.setattr(show_feed, "utc_now", lambda: NOW.replace(hour=14))
    again = show_feed.collect_plan(SHOW, SESSION)
    assert again["received_at"] != first["received_at"]
    assert {**again, "received_at": 0} == {**first, "received_at": 0}
    other = show_feed.collect_plan(SHOW, "EXAMPLE-2")
    kopis.answers = [(200, xml(prfruntime="2시간"))]
    changed = show_feed.collect_plan(SHOW, SESSION)
    assert len({r["source_event_id"] for r in (first, other, changed)}) == 3


@pytest.mark.parametrize("value", [None, "", " \n "])
def test_missing_update_time_stays_unknown(kopis, capsys, value):
    kopis.answers = [(200, xml(updatedate=value))]
    assert run_kopis() == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["observed_at"] is None and "관측 시각을 모르는" in err


@pytest.mark.parametrize("tail", ["", ".0", ".123456"])
def test_update_time_formats(kopis, tail):
    kopis.answers = [(200, xml(updatedate=f"2026-12-30 09:00:00{tail}"))]
    record = show_feed.collect_plan(SHOW, SESSION)
    assert record["observed_at"] == "2026-12-30T00:00:00+00:00"


@pytest.mark.parametrize(
    "value",
    [
        "2026-13-30 09:00:00",
        "2026-02-30 09:00:00",
        "2026-12-30",
        "2026.12.30 09:00:00",
        "2026-12-30 09:00:00abc",
        "2026-12-30 09:00:00.",
        "2026-12-30 09:00:00.0x",
        f"2026-12-30 09:00:00 {KEY}",
        "0001-01-01 00:00:00",
        "private-text",
        # 자식 요소
        "<value>bad</value>",
        "<value/>",
        "2026-12-30 09:00:00<value>bad</value>",
        # 같은 항목이 두 번
        "2026-12-30 09:00:00</updatedate><updatedate>2026-12-30 09:00:00",
        "</updatedate><updatedate>2026-12-30 09:00:00",
        "</updatedate><updatedate>",
    ],
)
def test_wrong_update_time_is_an_error(kopis, capsys, value):
    kopis.answers = [(200, xml(updatedate=value))]
    assert run_kopis() == 1
    out, err = capsys.readouterr()
    assert out == "" and "최종 수정 시각" in err
    assert value not in err and KEY not in err


@pytest.mark.parametrize(
    "text, minutes",
    [
        ("1시간 30분", 90),
        ("2시간", 120),
        ("100분", 100),
        ("0분", None),
        ("", None),
        (None, None),
        ("약 2시간", None),
        ("1시간 30분 (인터미션 15분)", None),
    ],
)
def test_runtime_is_not_guessed(text, minutes):
    assert show_feed.parse_runtime(text) == minutes


@pytest.mark.parametrize("value", [None, "", "  "])
def test_no_key_does_not_call(kopis, monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv("KOPIS_API_KEY")
    else:
        monkeypatch.setenv("KOPIS_API_KEY", value)
    assert run_kopis() == 3
    out, err = capsys.readouterr()
    assert out == "" and "KOPIS_API_KEY" in err and kopis.requests == []


@pytest.mark.parametrize(
    "first", [(503, ""), (429, ""), httpx.ConnectTimeout(f"https://x/?service={KEY}")]
)
def test_retries_a_passing_failure(kopis, first):
    kopis.answers = [first, (200, xml())]
    assert show_feed.collect_plan(SHOW, SESSION)["kind"] == "SHOW_PLAN"
    assert len(kopis.requests) == 2 and kopis.waits == [1]


@pytest.mark.parametrize(
    "answer, calls",
    [
        ((500, KEY), 3),
        (httpx.ReadTimeout(f"https://x/?service={KEY}"), 3),
        ((403, KEY), 1),
        ((302, "", {"location": f"https://example.com/?service={KEY}"}), 1),
        ((200, f"<html>{KEY}"), 1),
        ((200, "<dbs/>"), 1),
        ((200, "<dbs><db><returncode>02</returncode></db></dbs>"), 1),
        ((200, f"<dbs><db><returncode>{KEY}</returncode></db></dbs>"), 1),
        ((200, xml(mt20id="PF000002")), 1),
        ((200, xml(prfpdfrom="2027-01-01")), 1),
        ((200, xml(prfpdfrom="2027.01.09")), 1),
        ((200, '<!DOCTYPE dbs [<!ENTITY a "b">]>' + "<dbs/>"), 1),
        ((200, "x" * (show_feed.MAX_BYTES + 1)), 1),
        (
            (
                200,
                xml(
                    prfpdfrom=None,
                    prfpdto=None,
                    prfruntime=None,
                    dtguidance=None,
                ),
            ),
            1,
        ),
    ],
)
def test_failure_hides_the_key(kopis, capsys, caplog, answer, calls):
    caplog.set_level(logging.DEBUG)
    kopis.answers = [answer]
    assert run_kopis() == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("오류: KOPIS")
    assert KEY not in err + caplog.text
    assert len(kopis.requests) == calls


def test_success_does_not_log_the_url(kopis, caplog):
    caplog.set_level(logging.DEBUG)
    show_feed.collect_plan(SHOW, SESSION)
    assert KEY not in caplog.text


def test_slow_body_is_cut(kopis, monkeypatch):
    async def drip():
        while True:
            yield b" "
            await asyncio.sleep(0.01)

    monkeypatch.setattr(show_feed, "TOTAL", 0.1)
    monkeypatch.setattr(
        show_feed,
        "transport",
        httpx.MockTransport(lambda _: httpx.Response(200, content=drip())),
    )
    with pytest.raises(show_feed.FeedError, match="TimeoutError"):
        show_feed.collect_plan(SHOW, SESSION)
    assert kopis.waits == [1, 2]


def test_slow_headers_are_cut(kopis, monkeypatch):
    """헤더를 한 글자씩 보내 읽기 시간제한에 걸리지 않는 서버. 이 컴퓨터 안에서만 돈다."""
    pause = threading.Event()  # time.sleep은 kopis가 바꿔 두었다

    def serve():
        for _ in range(show_feed.TRIES):
            with suppress(OSError):
                conn, _ = server.accept()
                with conn:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    for _ in range(100):
                        conn.sendall(b"a")
                        pause.wait(0.02)

    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(5)
        port = server.getsockname()[1]
        monkeypatch.setattr(show_feed, "URL", f"http://127.0.0.1:{port}")
        monkeypatch.setattr(show_feed, "transport", None)
        monkeypatch.setattr(show_feed, "TOTAL", 0.3)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        # 전체 한도가 헤더를 빼놓으면 서버가 끊을 때까지 기다려 다른 오류가 된다
        with pytest.raises(show_feed.FeedError, match="TimeoutError"):
            show_feed.collect_plan(SHOW, SESSION)
        thread.join(10)
    assert kopis.waits == [1, 2]


@pytest.mark.parametrize("show_id", ["", "123", "PF1/../x", "PF1?a=b", "PF1\n"])
def test_bad_show_id_does_not_call(kopis, show_id):
    with pytest.raises(show_feed.FeedError):
        show_feed.collect_plan(show_id, SESSION)
    assert kopis.requests == []


# 운영자 실측 --------------------------------------------------------------------


def test_operator_records(write, capsys):
    path = write(
        line(),
        line(source_event_id="delay-1", payload={"delay_min": 0, "encore_min": 12}),
        line(source_event_id="stop-1", payload={"status": "CANCELLED"}),
        "",
        line(
            source_event_id="end-1",
            kind="END",
            observed_at="2027-01-02T12:30:00Z",
            payload={"confirmed_end_at": "2027-01-02T21:25:00+09:00"},
        ),
        line(source_event_id="stop-1", revision=1, op="CANCEL", payload={}),
    )
    assert run_operator(path) == 0
    rows = [json.loads(text) for text in capsys.readouterr().out.splitlines()]
    assert [(r["kind"], r["revision"], r["op"], r["payload"]) for r in rows] == [
        ("SHOW", 0, "UPSERT", {"attendance": 1200}),
        ("SHOW", 0, "UPSERT", {"delay_min": 0, "encore_min": 12}),
        ("SHOW", 0, "UPSERT", {"status": "CANCELLED"}),
        ("END", 0, "UPSERT", {"confirmed_end_at": "2027-01-02T12:25:00+00:00"}),
        ("SHOW", 1, "CANCEL", {}),
    ]
    # 정정과 철회도 원래 기록과 같은 ID를 쓴다
    assert [r["source_event_id"] for r in rows] == [
        f"{SESSION}:{name}" for name in ("gate-1", "delay-1", "stop-1", "end-1", "stop-1")
    ]
    assert {r["source"] for r in rows} == {"OPERATOR"}
    assert {r["received_at"] for r in rows} == {NOW.isoformat()}
    assert rows[0]["observed_at"] == "2027-01-02T12:00:00+00:00"


def test_unknown_time_is_not_filled(write, capsys):
    assert run_operator(write(line(observed_at=None))) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["observed_at"] is None and "1건" in err


def test_same_line_twice_is_one_record(write):
    # 같은 순간을 다른 시간대로 적어도 같은 기록이다
    path = write(line(), line(observed_at="2027-01-02T12:00:00Z"))
    assert len(show_feed.read_operator(path, SESSION)) == 1


def end(at="2027-01-02T20:50:00+09:00", **changes):
    return line(kind="END", payload={"confirmed_end_at": at}, **changes)


@pytest.mark.parametrize(
    "bad",
    [
        "{",
        "[]",
        '{"kind": "SHOW", "kind": "END"}',
        {k: v for k, v in line().items() if k != "observed_at"},
        line(received_at="2027-01-02T12:00:00Z"),
        line(source="KOPIS"),
        line(source_event_id=""),
        line(source_event_id=7),
        line(source_event_id="gate%3A1"),
        line(event_session_id="EXAMPLE-2"),
        line(event_session_id=None),
        line(kind="SHOW_PLAN"),
        line(kind=[]),
        line(op="DELETE"),
        line(op="CANCEL", payload={}),
        line(op="CANCEL", revision=1),
        line(revision=-1),
        line(revision=True),
        line(observed_at="2027-01-02T21:00:00"),
        line(observed_at="2027-01-02"),
        line(observed_at=1),
        line(observed_at="2027-01-02T13:00:01Z"),
        line(payload=None),
        line(payload={}),
        line(payload={"attendance": -1}),
        line(payload={"attendance": True}),
        line(payload={"attendance": 1.5}),
        line(payload={"attendance": None}),
        line(payload={"delay_min": 601}),
        line(payload={"delay_min": -1}),
        line(payload={"encore_min": 601}),
        line(payload={"encore_min": -1}),
        line(payload={"status": "DONE"}),
        line(payload={"status": None}),
        line(payload={"confirmed_end_at": "2027-01-02T20:50:00+09:00"}),
        end("2027-01-02T20:50:00"),
        end("2027-01-02T21:00:01+09:00"),
        end("2027-01-02T23:00:00+09:00", observed_at=None),
        end(None),
        line(kind="END", payload={}),
        # 첫 줄과 부딪친다
        line(payload={"attendance": 1300}),
        end(revision=1),
    ],
)
def test_one_bad_line_stops_the_file(write, database, capsys, bad):
    assert run_operator(write(line(), bad), "--store") == 1
    out, err = capsys.readouterr()
    assert out == "" and "2번째 줄" in err
    assert database.connects == 0


@pytest.mark.parametrize("name", ["delay_min", "encore_min"])
@pytest.mark.parametrize("minutes", [0, 600])
def test_minutes_at_the_limits(write, name, minutes):
    path = write(line(payload={name: minutes}))
    assert show_feed.read_operator(path, SESSION)[0]["payload"] == {name: minutes}


def test_error_does_not_show_the_input(write, capsys):
    row = line(payload={"attendance": "private-text"}, **{"private-field": 1})
    assert run_operator(write(row)) == 1
    assert run_operator(write(line(payload={"attendance": "private-text"}))) == 1
    assert run_operator(write("private-text")) == 1
    assert "private" not in capsys.readouterr().err


def test_unreadable_files(tmp_path, capsys):
    assert run_operator(tmp_path / "none.jsonl") == 1
    broken = tmp_path / "broken.jsonl"
    broken.write_bytes(b"\xff\xfe")
    assert run_operator(broken) == 1
    assert capsys.readouterr().out == ""


# 저장 -------------------------------------------------------------------------


def test_stores_only_with_the_flag(write, database, capsys):
    path = write(line(event_session_id=REAL_SESSION))
    assert run_operator(path, session=REAL_SESSION) == 0
    assert database.connects == 0
    capsys.readouterr()
    assert run_operator(path, "--store", session=REAL_SESSION) == 0
    assert run_operator(path, "--store", session=REAL_SESSION) == 0
    out, err = capsys.readouterr()
    assert out == "" and len(database.saved) == 1
    assert "저장 1건, 이미 있음 0건" in err and "저장 0건, 이미 있음 1건" in err


def test_stores_the_plan(kopis, database):
    assert run_kopis("--store", session=REAL_SESSION) == 0
    assert [r["kind"] for r in database.saved] == ["SHOW_PLAN"]


def test_store_failure_keeps_nothing(write, database, capsys):
    database.fail = ValueError("private-text")
    path = write(
        line(event_session_id=REAL_SESSION),
        line(event_session_id=REAL_SESSION, source_event_id="gate-2"),
    )
    assert run_operator(path, "--store", session=REAL_SESSION) == 1
    err = capsys.readouterr().err
    assert "ValueError" in err and "private" not in err and database.saved == []


def test_same_names_in_two_shows_do_not_meet(write, database):
    for session in ("show-a", "show-b"):
        end_at = {"confirmed_end_at": "2027-01-02T20:50:00+09:00"}
        rows = [
            line(),
            line(source_event_id="end-1", kind="END", payload=end_at),
            line(revision=1, payload={"attendance": 1300}),
            line(source_event_id="end-1", kind="END", revision=1, op="CANCEL", payload={}),
        ]
        path = write(*({**row, "event_session_id": session} for row in rows))
        assert run_operator(path, "--store", session=session) == 0
    assert len(database.saved) == 8
    for r in database.saved:
        assert r["source_event_id"].startswith(r["event_session_id"] + ":")


def test_colon_in_the_name_is_kept(write, database):
    """gate:1900 같은 이름과 그 정정·철회가 같은 파일의 END와 함께 저장된다."""
    rows = [
        line(source_event_id="gate:1900"),
        line(source_event_id="gate:1900", revision=1, payload={"attendance": 1300}),
        line(source_event_id="gate:1900", revision=2, op="CANCEL", payload={}),
        line(
            source_event_id="end-1",
            kind="END",
            payload={"confirmed_end_at": "2027-01-02T20:50:00+09:00"},
        ),
    ]
    path = write(*({**row, "event_session_id": REAL_SESSION} for row in rows))
    assert run_operator(path, "--store", session=REAL_SESSION) == 0
    assert [
        (r["source_event_id"], r["revision"], r["op"]) for r in database.saved
    ] == [
        (f"{REAL_SESSION}:end-1", 0, "UPSERT"),
        (f"{REAL_SESSION}:gate:1900", 0, "UPSERT"),
        (f"{REAL_SESSION}:gate:1900", 1, "UPSERT"),
        (f"{REAL_SESSION}:gate:1900", 2, "CANCEL"),
    ]


def test_colon_does_not_mix_two_shows(write, database):
    """회차 a의 b:c와 회차 a:b의 c는 정정과 철회까지 서로 다른 기록이다."""
    for session, name in (("a", "b:c"), ("a:b", "c")):
        rows = [
            line(),
            line(revision=1, payload={"attendance": 1300}),
            line(revision=2, op="CANCEL", payload={}),
        ]
        changes = {"event_session_id": session, "source_event_id": name}
        path = write(*({**row, **changes} for row in rows))
        assert run_operator(path, "--store", session=session) == 0
    assert [(r["source_event_id"], r["revision"]) for r in database.saved] == [
        *(("a:b:c", n) for n in range(3)),
        *(("a%3Ab:c", n) for n in range(3)),
    ]


def test_stores_in_key_order(write, database):
    names = [("z", 0), ("a", 1), ("m", 0), ("a", 0)]
    path = write(
        *(
            line(event_session_id=REAL_SESSION, source_event_id=name, revision=n)
            for name, n in names
        )
    )
    assert run_operator(path, "--store", session=REAL_SESSION) == 0
    assert [(r["source_event_id"], r["revision"]) for r in database.saved] == [
        (f"{REAL_SESSION}:{name}", n) for name, n in sorted(names)
    ]


def test_examples_are_not_stored(write, kopis, database, capsys):
    assert run_operator(write(line()), "--store") == 1
    assert run_kopis("--store") == 1
    assert capsys.readouterr().err.count("예시") == 2
    assert database.connects == 0 and kopis.requests == []


@pytest.mark.parametrize(
    "session, reason",
    [
        (None, "등록되지 않은"),
        (("CONCERT", "rpl_1"), "재생"),
        (("BASEBALL", None), "공연 회차가 아니"),
        (("OTHER", None), "공연 회차가 아니"),
    ],
)
def test_only_real_shows_are_stored(write, kopis, database, capsys, session, reason):
    database.session = session
    path = write(line(event_session_id=REAL_SESSION))
    assert run_operator(path, "--store", session=REAL_SESSION) == 1
    assert run_kopis("--store", session=REAL_SESSION) == 1
    assert capsys.readouterr().err.count(reason) == 2
    assert database.saved == [] and kopis.requests == []


def test_session_is_checked_again_after_the_call(kopis, database, monkeypatch):
    """KOPIS를 기다리는 사이에 바뀐 회차에도 쓰지 않는다."""
    collect = show_feed.collect_plan

    def change(*args):
        database.session = ("CONCERT", "rpl_1")
        return collect(*args)

    monkeypatch.setattr(show_feed, "collect_plan", change)
    assert run_kopis("--store", session=REAL_SESSION) == 1
    assert len(kopis.requests) == 1 and database.saved == []


@pytest.mark.parametrize("key, code", [("", 3), (KEY, 1)])
def test_missing_key_comes_before_a_broken_database(
    kopis, database, monkeypatch, capsys, key, code
):
    tried = []

    def connect(*_, **__):
        tried.append(1)
        raise psycopg.OperationalError("private-text")

    monkeypatch.setenv("KOPIS_API_KEY", key)
    monkeypatch.setattr(show_feed.psycopg, "connect", connect)
    assert run_kopis("--store", session=REAL_SESSION) == code
    err = capsys.readouterr().err
    assert ("KOPIS_API_KEY" if code == 3 else "OperationalError") in err
    assert "private" not in err and kopis.requests == []
    assert len(tried) == (0 if code == 3 else 1)


def test_store_without_the_module(kopis, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "prediction.observations", None)
    assert run_kopis("--store", session=REAL_SESSION) == 1
    assert "prediction.observations" in capsys.readouterr().err
    # 저장할 수 없으면 밖으로도 부르지 않는다
    assert kopis.requests == []


def test_real_database_takes_only_real_shows(request, monkeypatch, write):
    """실제 표로 회차를 가리고, 실패하면 앞서 쓴 줄까지 되돌린다."""
    if not os.getenv("DATABASE_URL"):
        pytest.skip("Postgres 없음")
    url = request.getfixturevalue("url")
    monkeypatch.setattr(show_feed, "database_url", lambda: url)
    with psycopg.connect(url) as conn:
        conn.execute("create table show_feed_probe (id text)")
        conn.execute("insert into event_venues (event_venue_id, name) values ('v', '잠실')")
        conn.execute(
            "insert into event_replays (replay_id, scenario_id, event_venue_id,"
            " story_started_at, started_at) values ('r', 's', 'v', now(), now())"
        )
        for session, replay, kind in (
            ("concert", None, "CONCERT"),
            ("fan-meeting", None, "FAN_MEETING"),
            ("replay", "r", "CONCERT"),
            ("baseball", None, "BASEBALL"),
            ("other", None, "OTHER"),
        ):
            conn.execute(
                "insert into event_sessions (event_session_id, event_venue_id,"
                " replay_id, name, kind, starts_at, expected_end_at, attendance)"
                " values (%s, 'v', %s, '시험', %s, now(), now() + interval '2 hours', 0)",
                (session, replay, kind),
            )

    def append(conn, record):
        name = record["source_event_id"]
        conn.execute("insert into show_feed_probe values (%s)", (name,))
        if name.endswith(":z-bad"):
            raise ValueError
        return True

    def save(session, *names):
        rows = (line(event_session_id=session, source_event_id=n) for n in names)
        records = show_feed.read_operator(write(*rows), session)
        return show_feed.store(records, session, append)

    for session in ("replay", "baseball", "other", "missing", SESSION):
        with pytest.raises(show_feed.FeedError, match="저장하지 않음"):
            save(session, "gate-1")
    with pytest.raises(show_feed.FeedError, match="ValueError"):
        save("concert", "gate-1", "z-bad")
    assert save("concert", "gate-2") == save("fan-meeting", "gate-2") == 1
    with psycopg.connect(url) as conn:
        saved = conn.execute("select id from show_feed_probe order by id").fetchall()
    assert saved == [("concert:gate-2",), ("fan-meeting:gate-2",)]
