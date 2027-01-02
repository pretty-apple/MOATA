import asyncio
import logging
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import temp_db
from sqlalchemy.exc import DBAPIError

from prediction import event_schedule as schedule
from tools.import_event_sessions import HEADER, import_sessions

TODAY = date(2099, 1, 1)
KEY = "test-private-value"
START = datetime.fromisoformat("2099-01-03T09:00:00Z")
GAME = "g,stadium,본관,LG-두산,BASEBALL,2099-01-03T18:00:00+09:00,,SCHEDULED"
RECEIPT = "select covers_from, covers_until, received_at from event_schedule_receipts"
SESSION = "select event_session_id, source_key, status from event_sessions"


def test_weekday_ranges_and_holidays() -> None:
    assert schedule.weekday_times("목요일 ~ 수요일(19:30)") == {
        day: ["19:30"] for day in range(7)
    }
    times = schedule.weekday_times(
        "화요일 ~ 금요일(20:00), 토요일(15:00,19:00), HOL(15:00)"
    )
    assert times == {
        1: ["20:00"], 2: ["20:00"], 3: ["20:00"], 4: ["20:00"],
        5: ["15:00", "19:00"], 7: ["15:00"],
    }
    day = date(2027, 2, 9)
    assert schedule.session_starts(times, day, day) == [
        datetime.fromisoformat("2027-02-09T06:00Z")
    ]
    del times[7]
    assert schedule.session_starts(times, day, day) == [
        datetime.fromisoformat("2027-02-09T11:00Z")
    ]
    start = date(2027, 1, 2)
    days = [start + timedelta(days=n) for n in range(60)]
    holidays = [date(2027, 2, d) for d in range(6, 10)] + [date(2027, 3, 1)]
    assert [day for day in days if schedule.is_holiday(day)] == holidays
    with pytest.raises(schedule.ScheduleError, match="2199"):
        schedule.session_starts(times, date(2199, 1, 1), date(2199, 1, 1))


@pytest.mark.parametrize("day, text", [
    ("2024-08-24", "금요일(17:00)"),
    ("2024-09-06", "토요일(11:30)"),
    ("2025-05-03", "수요일(14:00,17:30)"),
])
def test_conflicting_day_has_no_guessed_time(day: str, text: str) -> None:
    at = date.fromisoformat(day)
    assert schedule.session_starts(schedule.weekday_times(text), at, at) == []


def test_unreadable_schedule_and_runtime() -> None:
    for text in ("", "추후 공지", "토요일(25:00)", "금요일(19:00), 토요일(미정)"):
        assert schedule.weekday_times(text) == {}
    assert schedule.parse_runtime("") is schedule.parse_runtime("미정") is None
    assert schedule.parse_runtime("1시간 60분") == timedelta(hours=2)
    assert schedule.parse_runtime("1시간 05분") == timedelta(minutes=65)
    assert schedule.parse_runtime("30시간") == timedelta(hours=30)


def show(
    text: str = "토요일(18:00)", name: str = "공연", runtime: str = "",
    facility: str = "FC1", hall_id: str = "hall",
) -> str:
    return (
        f"<db><mt10id>{facility}</mt10id><mt13id>{hall_id}</mt13id>"
        f"<prfnm>{name}</prfnm><fcltynm>다른 공연장</fcltynm>"
        "<prfpdfrom>2099.01.03</prfpdfrom><prfpdto>2099.01.03</prfpdto>"
        f"<dtguidance>{text}</dtguidance><prfruntime>{runtime}</prfruntime>"
        "<genrenm>대중음악</genrenm></db>"
    )


class Responses:
    def __init__(self) -> None:
        self.shows = {"PF1": show()}
        self.calls: list[httpx.Request] = []
        self.fail = ""
        self.sales = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        assert request.url.params["service"] == KEY
        assert request.extensions["timeout"]["read"] == 30
        path = request.url.path.split("/restful/")[1]
        if path == self.fail:
            return httpx.Response(
                200,
                text=f"<dbs><returncode>99</returncode><message>{KEY}</message></dbs>",
            )
        if path == "prfstsPrfByFct":
            return httpx.Response(200, text=self.sales)
        if path.startswith("prfplc/"):
            body = (
                "<db><fcltynm>공연장</fcltynm><mt13s><mt13><mt13id>hall</mt13id>"
                "<prfplcnm>본관</prfplcnm><seatscale>1,200</seatscale></mt13>"
                "<mt13><mt13id>annex</mt13id><prfplcnm>별관</prfplcnm>"
                "<seatscale>0</seatscale></mt13></mt13s></db>"
            )
        elif path == "pblprfr":
            assert request.url.params["rows"] == "100"
            start = (int(request.url.params["cpage"]) - 1) * 100
            ids = list(self.shows)[start:start + 100]
            body = "".join(f"<db><mt20id>{key}</mt20id></db>" for key in ids)
            if not body:
                body = "<returncode>04</returncode>"
        else:
            body = self.shows[path.split("/")[1]]
        return httpx.Response(200, text=f"<dbs>{body}</dbs>")


@pytest.fixture
def responses(monkeypatch: pytest.MonkeyPatch) -> Responses:
    responses = Responses()
    monkeypatch.setitem(schedule.HOLIDAYS, 2099, "0101")
    monkeypatch.setattr(schedule, "transport", httpx.MockTransport(responses))
    monkeypatch.setattr(schedule.time, "sleep", lambda seconds: None)
    return responses


@pytest.fixture
def venue_url() -> Iterator[str]:
    with temp_db() as url:
        yield url


@pytest.fixture
def conn(venue_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(venue_url, autocommit=True) as conn:
        conn.execute(
            "insert into event_venues (event_venue_id, name) values ('v', '장소')"
        )
        conn.execute(
            "insert into event_venue_sources values"
            " ('KOPIS', 'FC1', 'v'), ('FILE', 'stadium', 'v')"
        )
        yield conn


def test_collect_twice_without_replay(
    conn: psycopg.Connection, responses: Responses, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    responses.shows["PF2"] = show("토요일(15:00,19:00)", "팬미팅", "1시간 30분")
    responses.shows["PF3"] = show(facility="FC2")
    for _ in range(2):
        assert schedule.collect_schedule(conn, KEY, TODAY)
        sessions = conn.execute(
            "select source_key, starts_at, expected_end_at, attendance, capacity, kind"
            " from event_sessions where replay_id is null and source = 'KOPIS'"
            " order by starts_at"
        ).fetchall()
        assert len(sessions) == 3
        assert sessions[1] == (
            "PF1:2099-01-03T09:00:00Z", START, None, None, 1200, "CONCERT"
        )
        assert sessions[0][2] == sessions[0][1] + timedelta(minutes=90)
        assert sessions[0][5] == sessions[2][5] == "FAN_MEETING"
        assert conn.execute(RECEIPT).fetchone()[:2] == (TODAY, date(2099, 3, 1))
    assert "다른 공연장" in caplog.text and KEY not in caplog.text


def test_hall_change_keeps_session(
    conn: psycopg.Connection, responses: Responses
) -> None:
    query = "select event_session_id, kopis_hall_id, hall, capacity from event_sessions"
    assert schedule.collect_schedule(conn, KEY, TODAY)
    session_id, hall_id, hall, capacity = conn.execute(query).fetchone()
    assert (hall_id, hall, capacity) == ("hall", "본관", 1200)
    for hall_id, expected in [
        ("annex", ("annex", "별관", None)),
        ("unknown", ("unknown", None, None)),
        ("", (None, None, None)),
    ]:
        responses.shows["PF1"] = show(hall_id=hall_id)
        assert schedule.collect_schedule(conn, KEY, TODAY)
        assert conn.execute(query).fetchall() == [(session_id, *expected)]


def test_pages_and_date_windows(responses: Responses) -> None:
    responses.shows = {str(i): show() for i in range(101)}
    kopis = schedule.Kopis(KEY, schedule.transport)
    assert kopis.list_shows("공연장", TODAY, date(2099, 3, 1)) == set(responses.shows)
    assert [
        (p["stdate"], p["eddate"], p["cpage"])
        for p in (request.url.params for request in responses.calls)
    ] == [
        ("20990101", "20990131", "1"), ("20990101", "20990131", "2"),
        ("20990201", "20990301", "1"), ("20990201", "20990301", "2"),
    ]


def sales_row(hall="본관", facility="공연장", shows="1", times="2", sold="1,200"):
    return (
        f"<prfst><prfnmfct>{facility}</prfnmfct><prfnmplc>{hall}</prfnmplc>"
        f"<prfcnt>{shows}</prfcnt><prfdtcnt>{times}</prfdtcnt>"
        f"<totnmrs>{sold}</totnmrs></prfst>"
    )


def test_sales_use_the_matching_hall_and_one_work_only(responses):
    responses.sales = "<prfsts>" + "".join([
        sales_row(), sales_row("별관", sold="301", times="1"),
        sales_row("합동", shows="2"), sales_row("무료", sold="0"),
        sales_row("휴관", times="0"), sales_row("오류", sold="-10"),
        sales_row("누락", sold=""), sales_row("다른 곳", facility="다른 공연장"),
        sales_row("중복"), sales_row("중복"),
    ]) + "</prfsts>"
    kopis = schedule.Kopis(KEY, schedule.transport)
    assert kopis.sales("공연장", TODAY) == {"본관": 600, "별관": 301}
    params = responses.calls[0].url.params
    assert params["stdate"] == params["eddate"] == "20990101"
    assert params["shprfnmfct"] == "공연장"
    responses.sales = ""
    assert kopis.sales("공연장", TODAY) == {}
    assert len(responses.calls) == 2


def test_sales_share_one_request_per_facility_day_and_isolate_errors(monkeypatch, caplog):
    monkeypatch.setattr(schedule.time, "sleep", lambda seconds: None)
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = [
        (TODAY, "main", ["a", "b"]), (TODAY, "annex", ["c"]),
        (TODAY + schedule.DAY, "main", ["d"]),
    ]
    names = {"main": ("공연장", "본관"), "annex": ("공연장", "별관")}
    calls = []

    def reply(request):
        calls.append(request.url.params["stdate"])
        if calls[-1] == "20990101":
            return httpx.Response(200, text=f"<prfsts>{sales_row()}</prfsts>")
        raise httpx.ReadTimeout(str(request.url))

    kopis = schedule.Kopis(KEY, httpx.MockTransport(reply))
    schedule._collect_sales(conn, kopis, "v", TODAY + 2 * schedule.DAY, names)
    assert calls == ["20990101", "20990102"]
    assert conn.execute.call_count == 2
    assert conn.execute.call_args.args[1] == (600, ["a", "b"])
    assert "판매 수 조회 실패" in caplog.text
    assert KEY not in caplog.text and schedule.URL not in caplog.text


def add_past(conn, at, show_id="PF1", hall="hall", attendance=None, status="SCHEDULED"):
    conn.execute(
        "insert into event_sessions (event_venue_id, source, source_key, name, kind,"
        " starts_at, status, kopis_hall_id, hall, attendance)"
        " values ('v', 'KOPIS', %s, '공연', 'CONCERT', %s, %s, %s, '본관', %s)",
        (f"{show_id}:{at}", at, status, hall, attendance),
    )


def test_collect_only_missing_sales_once_and_keep_them(conn, responses, monkeypatch):
    add_past(conn, "2098-12-27T01:00+09:00")
    add_past(conn, "2098-12-27T19:00+09:00")
    add_past(conn, "2098-12-27T19:30+09:00", show_id="PF2", status="CANCELED")
    add_past(conn, "2098-12-26T18:00+09:00")
    add_past(conn, "2098-12-28T18:00+09:00", attendance=999)
    add_past(conn, "2098-12-29T18:00+09:00", hall="annex")
    add_past(conn, "2098-12-30T18:00+09:00", show_id="PF2")
    add_past(conn, "2098-12-31T18:00+09:00")
    add_past(conn, "2098-12-31T20:00+09:00", show_id="PF2")
    responses.sales = f"<prfsts>{sales_row()}</prfsts>"

    def check(request):
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        return responses(request)

    monkeypatch.setattr(schedule, "transport", httpx.MockTransport(check))
    conn.autocommit = False
    for _ in range(2):
        assert schedule.collect_schedule(conn, KEY, TODAY)
    sales = [r.url.params["stdate"] for r in responses.calls if r.url.path.endswith("prfstsPrfByFct")]
    assert sales == ["20981227"]
    assert conn.execute(
        "select attendance from event_sessions where attendance is not null order by starts_at"
    ).fetchall() == [(600,), (600,), (999,)]


@pytest.mark.parametrize("failure", [True, False])
def test_missing_sales_do_not_undo_schedule(conn, responses, caplog, failure):
    add_past(conn, "2098-12-31T18:00+09:00")
    if failure:
        responses.fail = "prfstsPrfByFct"
    assert schedule.collect_schedule(conn, KEY, TODAY)
    assert conn.execute(RECEIPT).fetchone()
    assert conn.execute("select attendance from event_sessions").fetchall() == [(None,), (None,)]
    assert "판매" in caplog.text and KEY not in caplog.text
    assert schedule.URL not in caplog.text


def test_reschedule_cancel_and_restore(
    conn: psycopg.Connection, responses: Responses
) -> None:
    assert schedule.collect_schedule(conn, KEY, TODAY)
    original = conn.execute(SESSION).fetchone()
    responses.shows["PF1"] = show("토요일(17:00)")
    assert schedule.collect_schedule(conn, KEY, TODAY)
    statuses = conn.execute("select status from event_sessions order by starts_at")
    assert statuses.fetchall() == [("SCHEDULED",), ("CANCELED",)]
    conn.execute("delete from event_schedule_receipts")
    responses.shows.clear()
    assert schedule.collect_schedule(conn, KEY, TODAY)
    assert conn.execute(RECEIPT).fetchone()
    assert conn.execute(SESSION + " where status = 'SCHEDULED'").fetchone() is None
    responses.shows["PF1"] = show()
    assert schedule.collect_schedule(conn, KEY, TODAY)
    active = conn.execute(SESSION + " where status = 'SCHEDULED'")
    assert active.fetchall() == [original]


@pytest.mark.parametrize("failure", ["prfplc/FC1", "pblprfr", "pblprfr/PF2"])
def test_failure_rolls_back_venue(
    conn: psycopg.Connection, responses: Responses, failure: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert schedule.collect_schedule(conn, KEY, TODAY)
    before = conn.execute(SESSION).fetchall(), conn.execute(RECEIPT).fetchall()
    responses.shows = {"PF1": show("토요일(17:00)"), "PF2": show()}
    responses.fail = failure
    assert not schedule.collect_schedule(conn, KEY, TODAY)
    after = conn.execute(SESSION).fetchall(), conn.execute(RECEIPT).fetchall()
    assert after == before
    assert KEY not in caplog.text and "수집 실패" in caplog.text


@pytest.mark.parametrize("text", ["추후 공지", "금요일(17:00)"])
def test_unreadable_show_preserves_previous_sessions(
    conn: psycopg.Connection, responses: Responses, caplog: pytest.LogCaptureFixture,
    text: str,
) -> None:
    assert schedule.collect_schedule(conn, KEY, TODAY)
    receipt = conn.execute(RECEIPT).fetchone()
    responses.shows = {"PF1": show(text), "PF2": show()}
    assert not schedule.collect_schedule(conn, KEY, TODAY)
    assert conn.execute(RECEIPT).fetchone() == receipt
    assert "PF1" in caplog.text
    assert conn.execute(SESSION + " where status = 'SCHEDULED'").rowcount == 2


@pytest.mark.parametrize("autocommit", [True, False])
def test_lock_and_failure_isolation(
    conn: psycopg.Connection, responses: Responses, venue_url: str,
    monkeypatch: pytest.MonkeyPatch, autocommit: bool,
) -> None:
    conn.execute("insert into event_venues (event_venue_id, name) values ('w', '별관')")
    conn.execute(
        "insert into event_venue_sources values"
        " ('KOPIS', 'FC2', 'w'), ('KOPIS', 'FC3', 'w')"
    )
    responses.fail = "prfplc/FC3"
    conn.autocommit = autocommit
    with psycopg.connect(venue_url, autocommit=True) as other:
        def check_lock(request: httpx.Request) -> httpx.Response:
            assert other.execute(
                "select xact_start from pg_stat_activity where pid = %s",
                (conn.info.backend_pid,),
            ).fetchone() == (None,)
            if request.url.path.endswith("/FC1"):
                assert other.execute(
                    "select pg_try_advisory_xact_lock(hashtextextended('v', 0))"
                ).fetchone() == (False,)
            return responses(request)

        monkeypatch.setattr(schedule, "transport", httpx.MockTransport(check_lock))
        assert not schedule.collect_schedule(conn, KEY, TODAY)
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        for venue in ("v", "w"):
            assert other.execute(
                "select pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (venue,)
            ).fetchone() == (True,)
    assert conn.execute("select event_venue_id from event_sessions").fetchall() == [
        ("v",)
    ]
    receipts = conn.execute("select event_venue_id from event_schedule_receipts")
    assert receipts.fetchall() == [("v",)]


def test_open_transaction_prevents_requests(
    conn: psycopg.Connection, responses: Responses
) -> None:
    with conn.transaction():
        with pytest.raises(schedule.ScheduleError, match="열린 트랜잭션"):
            schedule.collect_schedule(conn, KEY, TODAY)
        assert not responses.calls


def test_busy_venue_skips_requests(
    conn: psycopg.Connection, responses: Responses, venue_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn.execute("set lock_timeout = '500ms'")
    with psycopg.connect(venue_url) as other:
        other.execute("select pg_advisory_xact_lock(hashtextextended('v', 0))")
        assert not schedule.collect_schedule(conn, KEY, TODAY)
        assert "이미 수집 중" in caplog.text
        assert not responses.calls and not conn.execute(RECEIPT).fetchall()
    assert schedule.collect_schedule(conn, KEY, TODAY)


def test_failed_write_rolls_back_and_unlocks(
    conn: psycopg.Connection, responses: Responses, venue_url: str
) -> None:
    conn.execute("alter table event_schedule_receipts add check (false)")
    assert not schedule.collect_schedule(conn, KEY, TODAY)
    assert not conn.execute(SESSION).fetchall()
    with psycopg.connect(venue_url) as other:
        assert other.execute(
            "select pg_try_advisory_xact_lock(hashtextextended('v', 0))"
        ).fetchone() == (True,)


@pytest.mark.parametrize("name", ["", "<fcltynm>  </fcltynm>"])
def test_missing_facility_name_stops_before_list(
    conn: psycopg.Connection, responses: Responses, monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    assert schedule.collect_schedule(conn, KEY, TODAY)
    before = conn.execute(SESSION).fetchall(), conn.execute(RECEIPT).fetchall()
    calls = []

    def missing_name(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, text=f"<dbs><db>{name}</db></dbs>")

    monkeypatch.setattr(schedule, "transport", httpx.MockTransport(missing_name))
    assert not schedule.collect_schedule(conn, KEY, TODAY)
    assert len(calls) == 1 and calls[0].endswith("/prfplc/FC1")
    after = conn.execute(SESSION).fetchall(), conn.execute(RECEIPT).fetchall()
    assert after == before


def test_empty_list_only_cancels_future_in_window(
    conn: psycopg.Connection, responses: Responses
) -> None:
    conn.execute(
        "insert into event_sessions"
        " (event_venue_id, name, kind, starts_at, source, source_key) values"
        " ('v', '과거', 'OTHER', now() - interval '1 day', 'KOPIS', 'old'),"
        " ('v', '경기', 'BASEBALL', %s, 'FILE', 'game'),"
        " ('v', '나중', 'OTHER', '2099-03-02T00:00+09:00', 'KOPIS', 'later')",
        (START,),
    )
    responses.shows.clear()
    assert schedule.collect_schedule(conn, KEY, TODAY)
    assert conn.execute(SESSION + " where status = 'SCHEDULED'").rowcount == 3


@pytest.mark.parametrize("body", [
    "<dbs><returncode>04</returncode></dbs>", "<dbs><error/></dbs>", "<dbs>",
])
def test_missing_or_broken_detail_fails(body: str) -> None:
    http = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    with pytest.raises(schedule.ScheduleError):
        schedule.Kopis(KEY, http).detail("pblprfr/PF1")


def test_transient_errors_recover_on_fourth_call(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    waits = []
    monkeypatch.setattr(schedule.time, "sleep", waits.append)
    caplog.set_level(logging.DEBUG)

    def recover(request: httpx.Request) -> httpx.Response:
        if not waits:
            raise httpx.ConnectError(str(request.url))
        if len(waits) == 1:
            raise httpx.RemoteProtocolError(str(request.url))
        if len(waits) == 2:
            return httpx.Response(503, text=str(request.url))
        return httpx.Response(200, text="<dbs><db/></dbs>")

    assert len(schedule.Kopis(KEY, httpx.MockTransport(recover)).fetch("pblprfr")) == 1
    assert waits == [0.2] * 3
    assert KEY not in caplog.text and schedule.URL not in caplog.text


@pytest.mark.parametrize("status, attempts", [
    (500, 4), (502, 4), (401, 1), (429, 1), (200, 1), (None, 4),
])
def test_retry_limits_and_private_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    status: int | None, attempts: int,
) -> None:
    calls = []
    monkeypatch.setattr(schedule.time, "sleep", lambda seconds: None)
    caplog.set_level(logging.DEBUG)

    def fail(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if status is None:
            raise httpx.ReadError(str(request.url))
        return httpx.Response(status, text=f"<dbs>{request.url}")

    with pytest.raises(schedule.ScheduleError) as error:
        schedule.Kopis(KEY, httpx.MockTransport(fail)).fetch("pblprfr")
    assert len(calls) == attempts
    message = str(error.value) + caplog.text
    assert KEY not in message and schedule.URL not in message


def test_timeout_and_missing_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(str(request.url))

    waits = []
    monkeypatch.setattr(schedule.time, "sleep", waits.append)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(schedule.ScheduleError) as error:
        schedule.Kopis(KEY, httpx.MockTransport(timeout)).fetch("pblprfr")
    assert waits == [0.2] * 3
    assert KEY not in str(error.value) + caplog.text
    assert error.value.__suppress_context__
    monkeypatch.delenv("KOPIS_API_KEY", raising=False)
    assert schedule.main() != 0 and "KOPIS_API_KEY" in caplog.text


def write_csv(path: Path, *rows: str) -> None:
    path.write_text("\n".join([",".join(HEADER), *rows]), encoding="utf-8-sig")


def test_import_game_and_cancel(conn: psycopg.Connection, tmp_path: Path) -> None:
    path = tmp_path / "games.csv"
    write_csv(path, GAME, GAME.replace("g,", "h,", 1))
    import_sessions(conn, path)
    original = conn.execute(SESSION + " where source_key = 'g'").fetchone()[0]
    moved = GAME.replace("18:00", "19:00").replace("본관", "별관")
    write_csv(path, moved.replace("SCHEDULED", "CANCELED"))
    import_sessions(conn, path)
    assert conn.execute(
        "select event_session_id, starts_at, expected_end_at, status,"
        " kopis_hall_id, hall from event_sessions"
        " where source_key = 'g' and source = 'FILE'"
    ).fetchone() == (original, START + timedelta(hours=1), None, "CANCELED", None, "별관")
    assert conn.execute(SESSION + " where status = 'SCHEDULED'").fetchone()[1] == "h"


def test_imported_games_keep_the_seats_of_each_ballpark(conn, tmp_path):
    path = tmp_path / "games.csv"
    halls = ("야구장", "올림픽주경기장", "본관", "")
    write_csv(path, *(GAME.replace("g,", f"g{i},", 1).replace("본관", hall) for i, hall in enumerate(halls)))
    import_sessions(conn, path)
    rows = conn.execute("select capacity from event_sessions where source = 'FILE' order by source_key")
    assert [seats for (seats,) in rows] == [23750, 18000, None, None]


def test_csv_requires_hall_column_but_allows_blank(
    conn: psycopg.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "games.csv"
    old = "key,venue_external_id,name,kind,starts_at,expected_end_at,status"
    path.write_text(old + "\n" + GAME.replace("본관,", ""), encoding="utf-8")
    with pytest.raises(ValueError, match="1줄"):
        import_sessions(conn, path)
    write_csv(path, GAME.replace("본관", ""))
    import_sessions(conn, path)
    halls = conn.execute("select kopis_hall_id, hall from event_sessions")
    assert halls.fetchall() == [(None, None)]


@pytest.mark.parametrize("wrong", [
    "bad", GAME.replace("+09:00", ""), GAME.replace("stadium", "unknown"),
    GAME.replace("BASEBALL", "INVALID"), GAME.replace("SCHEDULED", "INVALID"),
    GAME.replace(",,", ",2099-01-03T17:00+09:00,"),
])
def test_bad_csv_is_atomic(
    conn: psycopg.Connection, tmp_path: Path, wrong: str
) -> None:
    path = tmp_path / "games.csv"
    write_csv(path, GAME, wrong.replace("g,", "h,", 1))
    with pytest.raises(ValueError, match="3줄"):
        import_sessions(conn, path)
    assert conn.execute(SESSION).fetchone() is None


def test_actual_sessions_and_replay_are_separate() -> None:
    from prediction.replays import load_egress_forecast

    async def check(url: str) -> None:
        async with await psycopg.AsyncConnection.connect(url) as conn:
            await conn.execute(
                "insert into event_venues (event_venue_id, name)"
                " values ('v', '장소'), ('v2', '장소2')"
            )
            await conn.execute(
                "insert into event_sessions (event_venue_id, name, kind, starts_at,"
                " source, source_key, status) values"
                " ('v', '공연', 'OTHER', %s, 'KOPIS', 'one', 'SCHEDULED'),"
                " ('v', '경기', 'BASEBALL', %s, 'FILE', 'two', 'CANCELED'),"
                " ('v', '기타', 'OTHER', %s, null, null, 'SCHEDULED'),"
                " ('v2', '공연', 'OTHER', %s, 'KOPIS', 'three', 'SCHEDULED'),"
                " ('v', '경기', 'BASEBALL', %s, 'FILE', 'four', 'SCHEDULED')",
                (START, START, START, START, START + schedule.DAY),
            )
            await conn.execute(
                "update event_sessions set kopis_hall_id = 'FC1-01', hall = '본관'"
                " where source_key = 'one'"
            )
            assert (await load_egress_forecast(conn, "v"))["sessions"] == []
            await conn.execute(
                "insert into zones (zone_id, event_venue_id, name, location, status)"
                " values ('zone_jamsil_east', 'v', '동문',"
                " 'SRID=4326;POINT(127.07684 37.5154)', 'OPEN')"
            )
            await conn.execute(
                "insert into event_replays (replay_id, scenario_id, event_venue_id,"
                " story_started_at, started_at) values ('r', 'jamsil-2024-08-03',"
                " 'v', '2024-08-03T11:45Z', now())"
            )
            await conn.execute(
                "insert into event_sessions (event_venue_id, name, kind, starts_at,"
                " expected_end_at, attendance, replay_id)"
                " values ('v', '야구', 'BASEBALL', %s, %s, 100, 'r')",
                (START, START + schedule.DAY),
            )
            rows = await schedule.list_actual_sessions(
                conn, "v", START, START + schedule.DAY
            )
            assert [row["source_key"] for row in rows] == ["one"]
            assert (rows[0]["kopis_hall_id"], rows[0]["hall"]) == ("FC1-01", "본관")
            assert rows[0]["attendance"] is rows[0]["expected_end_at"] is None
            forecast = await load_egress_forecast(conn, "v")
            assert [s["name"] for s in forecast["sessions"]] == ["야구"]

    with temp_db() as url:
        asyncio.run(check(url))


def test_migration_preserves_data_and_blocks_actual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    with temp_db() as url, monkeypatch.context() as patch:
        patch.setenv("DATABASE_URL", url)
        command.downgrade(config, "0021")
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(
                "insert into event_venues (event_venue_id, name) values ('v', '장소')"
            )
            conn.execute(
                "insert into event_replays (replay_id, scenario_id, event_venue_id,"
                " story_started_at, started_at) values ('r', 's', 'v', now(), now())"
            )
            conn.execute(
                "insert into event_sessions (event_venue_id, name, kind, starts_at,"
                " expected_end_at, attendance, replay_id) values"
                " ('v', '경기', 'BASEBALL', now(), now() + interval '1 hour', 10, 'r')"
            )
            before = conn.execute("select * from event_sessions").fetchall()
            command.upgrade(config, "0024")
            for field in ("attendance", "expected_end_at"):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(f"update event_sessions set {field} = null")
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "insert into event_schedule_receipts values"
                    " ('v', 'KOPIS', '2027-01-02', '2027-01-01', now())"
                )
            command.downgrade(config, "0021")
            assert conn.execute("select * from event_sessions").fetchall() == before
            command.upgrade(config, "0024")
            conn.execute(
                "insert into event_sessions (event_venue_id, name, kind, starts_at,"
                " expected_end_at, attendance, source, source_key) values"
                " ('v', '경기', 'BASEBALL', now(), now() + interval '1 hour',"
                " 10, 'FILE', 'game')"
            )
            with pytest.raises(DBAPIError, match="실제 회차"):
                command.downgrade(config, "0021")
            assert conn.execute(SESSION).rowcount == 2
