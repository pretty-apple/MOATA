import json
from datetime import date, datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from conftest import temp_db

from prediction import baseball_schedule as baseball
from prediction.schedule_estimates import fill

TODAY = date(2099, 4, 1)
AT = datetime(2099, 4, 2, 9, 30, tzinfo=timezone.utc)
ROWS = (
    "select source_key, name, starts_at, expected_end_at, capacity, hall, status from event_sessions"
    " where source = 'FILE' order by source_key"
)


def game(teams="한화 LG", clock="18:30", stadium="잠실", note="-", day=None, score=False):
    away, home = teams.split()
    middle = '<span class="win">5</span><span>vs</span><span class="lose">2</span>' if score else "<span>vs</span>"
    texts = [f"<b>{clock}</b>", f"<span>{away}</span><em>{middle}</em><span>{home}</span>", "", "", stadium, note]
    cells = [{"Text": t, "Class": None} for t in texts]
    return {"row": ([{"Text": f"{day}(수)", "Class": "day"}] if day else []) + cells}


def body(*rows):
    return b"\xef\xbb\xbf" + json.dumps({"rows": rows}, ensure_ascii=False).encode()


@pytest.fixture
def months(monkeypatch):
    months = {"04": body(game(day="04.02"), game("두산 KT", stadium="수원")), "05": body()}

    def answer(request):
        month = dict(httpx.QueryParams(request.content.decode()))["gameMonth"]
        return httpx.Response(200, content=months[month]) if months[month] else httpx.Response(500)

    monkeypatch.setattr(baseball, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(baseball.time, "sleep", lambda seconds: None)
    return months


@pytest.fixture
def conn():
    with temp_db() as url, psycopg.connect(url, autocommit=True) as conn:
        conn.execute("insert into event_venues (event_venue_id, name) values ('v', '장소')")
        conn.execute("insert into event_venue_sources values ('FILE', 'jamsil-baseball', 'v')")
        yield conn


def test_reads_scores_days_and_cancellations():
    rows = body(
        game(day="09.30", score=True), game("KIA 두산", "14:00", note="우천취소"), game(day="10.01", stadium="고척")
    )
    assert baseball.parse(rows, 2026) == [
        (date(2026, 9, 30), "18:30", "한화", "LG", "잠실", False),
        (date(2026, 9, 30), "14:00", "KIA", "두산", "잠실", True),
        (date(2026, 10, 1), "18:30", "한화", "LG", "고척", False),
    ]


def test_both_ballparks_have_their_own_seats_and_audience():
    games = [(day, "18:30", "한화", "LG", "잠실", False) for day in (date(2026, 10, 1), date(2027, 3, 20))]
    found = [(s[7], s[10]) for s in baseball._build_sessions("v", games).values()]
    assert found == [(23750, "야구장"), (18000, "올림픽주경기장")]
    empty = dict.fromkeys(("expected_end_at", "attendance", "kopis_hall_id"))
    guesses = fill([{**empty, "kind": "BASEBALL", "starts_at": AT, "capacity": n} for n in (23750, 18000, None)])
    assert [g["attendance"] for g in guesses] == [21734, 17542, None]
    assert guesses[1]["expected_end_at"] - AT == timedelta(minutes=185)


def test_collects_reschedules_and_cancels(conn, months):
    assert baseball.collect_baseball(conn, TODAY) and baseball.collect_baseball(conn, TODAY)
    assert conn.execute(ROWS).fetchall() == [
        ("KBO:2099-04-02:한화:LG:1", "한화 vs LG", AT, None, 18000, "올림픽주경기장", "SCHEDULED")
    ]
    months["04"] = body(game(day="04.02", note="우천취소"), game(day="04.03", clock="14:00"), game(clock="18:00"))
    assert baseball.collect_baseball(conn, TODAY)
    assert [(r[0][12:], r[6]) for r in conn.execute(ROWS)] == [
        ("02:한화:LG:1", "CANCELED"), ("03:한화:LG:1", "SCHEDULED"), ("03:한화:LG:2", "SCHEDULED")
    ]
    months["04"] = body(game(day="04.03", clock="14:00"))
    assert baseball.collect_baseball(conn, TODAY)
    assert [r[6] for r in conn.execute(ROWS)] == ["CANCELED", "SCHEDULED", "CANCELED"]


@pytest.mark.parametrize("broken", [None, b"<html>", body({"row": [{"Text": "x", "Class": None}] * 6}), body()])
def test_bad_or_empty_answers_keep_the_saved_games(conn, months, broken):
    assert baseball.collect_baseball(conn, TODAY)
    months["04"] = broken
    assert baseball.collect_baseball(conn, TODAY) is (broken == body())
    assert [r[6] for r in conn.execute(ROWS)] == ["SCHEDULED"]


def test_no_linked_ballpark_asks_nothing(conn, months):
    conn.execute("delete from event_venue_sources")
    months.clear()
    assert baseball.collect_baseball(conn, TODAY)
