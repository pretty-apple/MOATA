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


def game(game_id, at=AT, away="Hanwha", home="LG", note=""):
    names = "".join(f'<span class="min-w-0 truncate x"> {n}<span class="y"> Name</span></span><span>3</span>' for n in (away, home))
    return f'<a id="game-line-{game_id}" href="/" data-game-datetime="{at:%Y-%m-%dT%H:%M:%SZ}">{names}<b>{note}</b></a>'


@pytest.fixture
def pages(monkeypatch):
    pages = {"2099-04-01": game(1) + game(2, home="KT")}
    waits = []

    def answer(request):
        page = pages.get(request.url.path.rsplit("/", 1)[1], "")
        return httpx.Response(500) if page is None else httpx.Response(200, text=page)

    monkeypatch.setattr(baseball, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(baseball.time, "sleep", waits.append)
    yield pages
    assert set(waits) <= {5}


@pytest.fixture
def conn():
    with temp_db() as url, psycopg.connect(url, autocommit=True) as conn:
        conn.execute("insert into event_venues (event_venue_id, name) values ('v', '장소')")
        conn.execute("insert into event_venue_sources values ('FILE', 'jamsil-baseball', 'v')")
        yield conn


def test_reads_teams_time_and_cancellation():
    page = game(1) + game(2, AT + timedelta(days=1), "Kia", "Doosan", "Canceled")
    assert baseball.parse(page) == {
        "1": (AT, "Hanwha", "LG", False), "2": (AT + timedelta(days=1), "Kia", "Doosan", True)
    }


def test_both_ballparks_have_their_own_seats_and_audience():
    games = {
        "1": (datetime(2026, 10, 1, 9, 30, tzinfo=timezone.utc), "Hanwha", "LG", False),
        "2": (datetime(2027, 3, 20, 5, tzinfo=timezone.utc), "Hanwha", "LG", False),
    }
    found = [(s[3], s[7], s[10]) for s in baseball._build_sessions("v", games).values()]
    assert found == [("한화 vs LG", 23750, "야구장"), ("한화 vs LG", 18000, "올림픽주경기장")]
    empty = dict.fromkeys(("expected_end_at", "attendance", "kopis_hall_id"))
    guesses = fill([{**empty, "kind": "BASEBALL", "starts_at": AT, "capacity": n} for n in (23750, 18000, None)])
    assert [g["attendance"] for g in guesses] == [21734, 17542, None]
    assert guesses[1]["expected_end_at"] - AT == timedelta(minutes=185)


def test_collects_reschedules_and_cancels(conn, pages):
    assert baseball.collect_baseball(conn, TODAY) and baseball.collect_baseball(conn, TODAY)
    assert conn.execute(ROWS).fetchall() == [
        ("KBO:1", "한화 vs LG", AT, None, 18000, "올림픽주경기장", "SCHEDULED")
    ]
    pages["2099-04-01"] = game(1, note="Canceled") + game(3, AT + timedelta(days=1))
    assert baseball.collect_baseball(conn, TODAY)
    assert [(r[0], r[6]) for r in conn.execute(ROWS)] == [("KBO:1", "CANCELED"), ("KBO:3", "SCHEDULED")]
    pages["2099-04-01"] = game(1) + game(4, AT + timedelta(days=2))
    assert baseball.collect_baseball(conn, TODAY)
    assert [(r[0], r[6]) for r in conn.execute(ROWS)] == [
        ("KBO:1", "SCHEDULED"), ("KBO:3", "CANCELED"), ("KBO:4", "SCHEDULED")
    ]


@pytest.mark.parametrize("broken", [None, '<a id="game-line-9">x</a>', ""])
def test_bad_or_empty_pages_keep_the_saved_games(conn, pages, broken):
    assert baseball.collect_baseball(conn, TODAY)
    pages["2099-04-01"] = broken
    assert baseball.collect_baseball(conn, TODAY) is (broken == "")
    assert [r[6] for r in conn.execute(ROWS)] == ["SCHEDULED"]


def test_no_linked_ballpark_asks_nothing(conn, pages):
    conn.execute("delete from event_venue_sources")
    pages["2099-04-01"] = None
    assert baseball.collect_baseball(conn, TODAY)
