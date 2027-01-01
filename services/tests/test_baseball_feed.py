"""경기 점수와 실측 투구 입력. 값은 모두 시험용으로 지어냈고 운영 DB에 넣지 않는다."""

import asyncio
import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from prediction import baseball_feed as feed

KEY = "secret-key"
NOW = datetime(2025, 5, 10, 12, 0, tzinfo=timezone.utc)  # 한국 21:00
GAME = {
    "id": 101,
    "date": "2025-05-10T08:00:00+00:00",
    "timestamp": 1746864000,
    "status": {"long": "Inning 3", "short": "IN3"},
    "league": {"id": 5, "name": "KBO", "season": 2025},
    "teams": {"home": {"id": 11}, "away": {"id": 12}},
    "scores": {
        "home": {"total": 2, "innings": {"1": 0, "2": 2, "3": None, "extra": None}},
        "away": {"total": 0, "innings": {"1": 0, "2": 0, "3": 0, "extra": None}},
    },
}
PITCH = {
    "source": "LICENSED",
    "source_event_id": "p-1",
    "game_id": "G1",
    "kind": "PITCH",
    "revision": 0,
    "op": "UPSERT",
    "observed_at": "2025-05-10T20:59:30+09:00",
    "payload": {
        "inning": 9,
        "bottom": 1,
        "outs": 2,
        "bases": 0,
        "home": 2,
        "away": 3,
        "balls": 1,
        "strikes": 2,
        "pitch_no": 250,
    },
}
END = {
    **PITCH,
    "source_event_id": "end-1",
    "kind": "END",
    "observed_at": "2025-05-10T11:59:50Z",
    "payload": {"confirmed_end_at": "2025-05-10T20:59:40+09:00"},
}


def make_game(**changes):
    return {**copy.deepcopy(GAME), **changes}


def make_answer(*games, errors=(), status=200, headers=None):
    body = {"errors": errors or [], "results": len(games), "response": list(games)}
    return httpx.Response(status, json=body, headers=headers)


@pytest.fixture
def sports(monkeypatch):
    """answers에 넣은 순서대로 답한다. 마지막 답은 되풀이한다."""
    state = SimpleNamespace(answers=[make_answer(GAME)], requests=[], waits=[])

    def answer(request):
        state.requests.append(request)
        number = min(len(state.requests), len(state.answers)) - 1
        found = state.answers[number]
        if isinstance(found, Exception):
            raise found
        return found() if callable(found) else found

    monkeypatch.setenv("API_SPORTS_KEY", KEY)
    monkeypatch.setattr(feed, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(feed, "_now", lambda: NOW)
    monkeypatch.setattr(feed.time, "sleep", state.waits.append)
    return state


@pytest.fixture
def games_map(tmp_path):
    path = tmp_path / "games.json"
    path.write_text(json.dumps({"101": "session-a", "G1": "session-b"}))
    return str(path)


@pytest.fixture
def observations(monkeypatch):
    """D의 append와 DB 연결을 흉내 낸다. sessions는 (회차, replay_id, kind)다."""
    state = SimpleNamespace(
        saved=[],
        events=[],
        error=None,
        sessions=[("session-a", None, "BASEBALL"), ("session-b", None, "BASEBALL")],
    )

    class Connection:
        def execute(self, query, params):
            assert query == feed.SESSIONS and state.saved == []
            rows = [row for row in state.sessions if row[0] in params[0]]
            return SimpleNamespace(fetchall=lambda: rows)

        def __enter__(self):
            state.events.append("open")
            return self

        def __exit__(self, kind, *_):
            state.events.append("rollback" if kind else "commit")

    def append(conn, record):
        if state.error and state.saved:
            raise state.error
        state.saved.append(record)
        return True

    monkeypatch.setitem(
        sys.modules, "prediction.observations", SimpleNamespace(append=append)
    )
    monkeypatch.setattr(feed.psycopg, "connect", lambda *_, **__: Connection())
    return state


def read_lines(text):
    return [json.loads(line) for line in text.splitlines()]


def write_pitches(tmp_path, *rows):
    path = tmp_path / "pitches.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return str(path)


def parse(*rows, games_map=None):
    content = "\n".join(json.dumps(row) for row in rows).encode()
    return feed.parse_pitches(content, games_map or {"G1": "session-b"}, NOW)


# 점수 ---------------------------------------------------------------------


def test_live_makes_a_score_without_an_observed_time(sports, games_map, capsys):
    other = make_game(id=102, scores=None)  # 매핑에 없는 경기는 모양이 달라도 된다
    sports.answers = [
        make_answer(GAME, other, headers={"x-ratelimit-requests-remaining": "97"})
    ]
    assert feed.main(["live", "--games-map", games_map]) == 0

    request = sports.requests[0]
    assert (request.url.scheme, request.url.host, request.url.path) == (
        "https",
        "v1.baseball.api-sports.io",
        "/games",
    )
    assert dict(request.url.params) == {
        "league": "5",
        "season": "2025",
        "date": "2025-05-10",
    }
    assert request.headers["x-apisports-key"] == KEY

    out, err = capsys.readouterr()
    (record,) = read_lines(out)
    assert record["event_session_id"] == "session-a"
    assert (record["kind"], record["revision"], record["op"]) == (
        "GAME_SCORE",
        0,
        "UPSERT",
    )
    assert record["observed_at"] is None
    assert record["received_at"] == "2025-05-10T12:00:00Z"
    payload = record["payload"]
    assert (payload["home"], payload["away"]) == (2, 0)
    assert payload["home_innings"]["3"] is None  # 모르는 점수는 0이 아니다
    assert "pitch_no" not in payload
    assert "97" in err and KEY not in out + err


def test_today_is_the_korean_date(sports, games_map, monkeypatch):
    late = datetime(2025, 5, 10, 15, 30, tzinfo=timezone.utc)  # 한국 11일 00:30
    monkeypatch.setattr(feed, "_now", lambda: late)
    assert feed.main(["live", "--games-map", games_map]) == 0
    assert sports.requests[0].url.params["date"] == "2025-05-11"


def test_finished_game_is_not_an_end(sports, games_map, capsys):
    sports.answers = [make_answer(make_game(status={"short": "FT"}))]
    assert feed.main(["live", "--game-id", "101", "--games-map", games_map]) == 0
    assert dict(sports.requests[0].url.params) == {"id": "101"}
    (record,) = read_lines(capsys.readouterr().out)
    assert (record["kind"], record["payload"]["status"]) == ("GAME_SCORE", "FT")
    assert "confirmed_end_at" not in record["payload"]


def test_score_that_changes_back_is_a_new_observation():
    game = feed.parse_game(GAME)
    first, same, later = (
        feed.make_score_record(game, "session-a", NOW + timedelta(minutes=m))
        for m in (0, 0, 2)
    )
    assert first == same
    assert first["source_event_id"] != later["source_event_id"]


def test_game_id_needs_a_mapping_before_the_call(sports, games_map, capsys):
    assert feed.main(["live", "--game-id", "999", "--games-map", games_map]) == 1
    assert sports.requests == [] and "매핑" in capsys.readouterr().err


def test_another_game_in_the_answer_is_refused(sports, games_map):
    sports.answers = [make_answer(make_game(id=102))]
    assert feed.main(["live", "--game-id", "101", "--games-map", games_map]) == 1
    sports.answers = [make_answer()]
    assert feed.main(["live", "--game-id", "101", "--games-map", games_map]) == 1


def test_list_games_needs_no_mapping(sports, capsys):
    assert feed.main(["live", "--list-games"]) == 0
    assert read_lines(capsys.readouterr().out) == [
        {
            "game_id": 101,
            "scheduled_at": "2025-05-10T08:00:00Z",
            "status": "IN3",
            "home_team_id": 11,
            "away_team_id": 12,
        }
    ]
    assert feed.main(["live", "--list-games", "--store"]) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"league": {"id": 1, "season": 2025}},
        {"league": {"id": 5, "season": 2024}},
        {"timestamp": GAME["timestamp"] + 60},
        {"date": "2025-05-10T08:00:00"},
        {"status": {"short": None}},
        {"teams": {"home": {"id": 11}}},
        {"scores": {**GAME["scores"], "home": {"total": "2", "innings": {}}}},
        {"scores": {**GAME["scores"], "home": {"total": -1, "innings": {}}}},
        {"scores": {**GAME["scores"], "home": {"total": 2, "innings": {"1": True}}}},
    ],
)
def test_wrong_game_is_refused(changes):
    with pytest.raises(feed.FeedError, match="경기 101"):
        feed.parse_game(make_game(**changes), 2025)


# 지난 기간 ------------------------------------------------------------------


def test_history_calls_once_and_keeps_the_range(sports, tmp_path, capsys):
    days = {1: "2025-05-01", 2: "2025-05-02", 3: "2025-05-03"}
    games = [
        make_game(
            id=n,
            date=f"{day}T09:30:00+00:00",
            timestamp=int(
                datetime.fromisoformat(f"{day}T09:30:00+00:00").timestamp()
            ),
        )
        for n, day in days.items()
    ]
    sports.answers = [make_answer(*games)]
    path = tmp_path / "map.json"
    path.write_text(json.dumps({str(n): f"session-{n}" for n in days}))
    command = ["history", "--from", "2025-05-02", "--to", "2025-05-03"]
    assert feed.main([*command, "--games-map", str(path)]) == 0
    records = read_lines(capsys.readouterr().out)
    assert [r["payload"]["game_id"] for r in records] == [2, 3]
    assert {r["received_at"] for r in records} == {"2025-05-10T12:00:00Z"}
    assert len(sports.requests) == 1
    assert dict(sports.requests[0].url.params) == {"league": "5", "season": "2025"}


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("2025-05-03", "2025-05-02"),
        ("2024-12-31", "2025-01-01"),
        ("2025-05-01", "2025-05-10"),  # 오늘은 아직 지나지 않았다
    ],
)
def test_history_refuses_an_open_range(sports, games_map, first, last):
    command = ["history", "--from", first, "--to", last, "--games-map", games_map]
    assert feed.main(command) == 1 and sports.requests == []


def test_history_cannot_store(sports, games_map):
    command = ["history", "--from", "2025-05-01", "--to", "2025-05-02"]
    with pytest.raises(SystemExit):
        feed.main([*command, "--games-map", games_map, "--store"])
    assert sports.requests == []


# 호출 실패 ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (make_answer(errors={"plan": f"Free plans ... {KEY}"}), 3),
        (make_answer(errors={"requests": "limit for the day"}), 4),
        (make_answer(errors={"rateLimit": "Too many requests"}), 4),
        (make_answer(errors={"token": f"wrong {KEY}"}), 1),
        (make_answer(errors=["unknown"]), 1),
        (httpx.Response(429), 4),
        (httpx.Response(403), 1),
        (httpx.Response(302, headers={"location": "https://example.com/"}), 1),
        (httpx.Response(200, text="<html/>"), 1),
        (httpx.Response(200, json=[]), 1),
        (httpx.Response(200, json={"errors": [], "results": 2, "response": []}), 1),
        (make_answer(GAME, GAME), 1),
    ],
)
def test_refusal_is_not_retried(sports, games_map, capsys, caplog, answer, code):
    sports.answers = [answer]
    assert feed.main(["live", "--games-map", games_map]) == code
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("오류: ")
    assert len(sports.requests) == 1 and sports.waits == []
    for secret in (KEY, "api-sports.io"):
        assert secret not in err + caplog.text


@pytest.mark.parametrize(
    "failure", [httpx.ConnectTimeout(f"x {KEY}"), httpx.Response(500)]
)
def test_outage_is_retried_a_limited_number_of_times(
    sports, games_map, capsys, failure
):
    sports.answers = [failure, make_answer(GAME)]
    assert feed.main(["live", "--games-map", games_map]) == 0
    assert len(sports.requests) == 2

    sports.requests.clear()
    sports.answers = [failure]
    assert feed.main(["live", "--games-map", games_map]) == 1
    assert len(sports.requests) == feed.ATTEMPTS
    assert KEY not in capsys.readouterr().err


async def answer_with_slow_headers():
    await asyncio.sleep(5)
    return make_answer(GAME)


async def answer_with_slow_body():
    content = make_answer(GAME).content

    async def drip():
        for n in range(len(content)):
            yield content[n : n + 1]
            await asyncio.sleep(0.02)  # 조각은 계속 오지만 끝나지 않는다

    return httpx.Response(200, content=drip())


@pytest.mark.parametrize("slow", [answer_with_slow_headers, answer_with_slow_body])
def test_time_limit_covers_headers_and_body(
    sports, games_map, monkeypatch, capsys, slow
):
    monkeypatch.setattr(feed, "TOTAL_SECONDS", 0.2)
    sports.answers = [slow]
    assert feed.main(["live", "--games-map", games_map]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "TimeoutError" in err and KEY not in err
    assert len(sports.requests) == feed.ATTEMPTS


def test_each_attempt_has_its_own_time_limit(sports, games_map, monkeypatch, capsys):
    monkeypatch.setattr(feed, "TOTAL_SECONDS", 0.2)
    sports.answers = [answer_with_slow_headers, make_answer(GAME)]
    assert feed.main(["live", "--games-map", games_map]) == 0
    assert len(sports.requests) == 2 and sports.waits == [feed.RETRY_WAIT]
    assert len(read_lines(capsys.readouterr().out)) == 1


def test_client_ignores_redirects_and_environment(sports, games_map, monkeypatch):
    made, real = [], httpx.AsyncClient

    def make_client(**options):
        made.append(options)
        return real(**options)

    monkeypatch.setattr(feed.httpx, "AsyncClient", make_client)
    assert feed.main(["live", "--games-map", games_map]) == 0
    (options,) = made
    assert (options["follow_redirects"], options["trust_env"]) == (False, False)


def test_too_large_answer_is_refused(sports, games_map, monkeypatch):
    monkeypatch.setattr(feed, "MAX_BYTES", 10)
    assert feed.main(["live", "--games-map", games_map]) == 1


@pytest.mark.parametrize("key", ["", "키", "a\nb"])
def test_unusable_key_does_not_call(sports, games_map, monkeypatch, key):
    monkeypatch.setenv("API_SPORTS_KEY", key)
    assert feed.main(["live", "--games-map", games_map]) == 1
    assert sports.requests == []


@pytest.mark.parametrize(
    "text",
    [
        "{}",
        "[]",
        '{"101": ""}',
        '{"101": 7}',
        '{"101": "a", "101": "b"}',
        '{"101": "a", "102": "a"}',
    ],
)
def test_unclear_mapping_is_refused(sports, tmp_path, text):
    path = tmp_path / "map.json"
    path.write_text(text)
    assert feed.main(["live", "--games-map", str(path)]) == 1
    assert sports.requests == []


# 실측 투구 ------------------------------------------------------------------


def test_reads_pitches_and_the_confirmed_end():
    pitch, end = parse(PITCH, END)
    assert pitch == {
        "schema_version": 1,
        "source": "LICENSED",
        "source_event_id": "G1:p-1",
        "event_session_id": "session-b",
        "kind": "PITCH",
        "revision": 0,
        "op": "UPSERT",
        "observed_at": "2025-05-10T11:59:30Z",
        "received_at": "2025-05-10T12:00:00Z",
        "payload": PITCH["payload"],
    }
    assert end["kind"] == "END"
    assert end["payload"] == {"confirmed_end_at": "2025-05-10T11:59:40Z"}


def test_unknown_pitch_time_stays_empty():
    (record,) = parse({**PITCH, "observed_at": None})
    assert record["observed_at"] is None


def test_corrections_keep_every_revision():
    fixed = {**PITCH, "revision": 1, "payload": {**PITCH["payload"], "balls": 2}}
    gone = {**PITCH, "revision": 2, "op": "CANCEL", "payload": {}}
    records = parse(PITCH, fixed, PITCH, gone)
    assert [(r["revision"], r["op"]) for r in records] == [
        (0, "UPSERT"),
        (1, "UPSERT"),
        (2, "CANCEL"),
    ]
    assert {r["source_event_id"] for r in records} == {"G1:p-1"}


@pytest.mark.parametrize("row", [PITCH, END])
def test_same_provided_id_in_two_games_stays_apart(row):
    other = {**row, "game_id": "G2"}
    gone = {**other, "revision": 1, "op": "CANCEL", "payload": {}}
    records = parse(row, other, gone, games_map={"G1": "session-b", "G2": "session-c"})
    name = row["source_event_id"]
    # 철회는 같은 경기의 관측만 가리킨다
    assert [(r["source_event_id"], r["event_session_id"], r["op"]) for r in records] == [
        (f"G1:{name}", "session-b", "UPSERT"),
        (f"G2:{name}", "session-c", "UPSERT"),
        (f"G2:{name}", "session-c", "CANCEL"),
    ]


def test_colon_in_an_id_does_not_make_two_games_meet():
    first = {**PITCH, "game_id": "a:b", "source_event_id": "c"}
    second = {**PITCH, "game_id": "a", "source_event_id": "b:c"}
    games = {"a:b": "session-b", "a": "session-c"}
    assert [r["source_event_id"] for r in parse(first, second, games_map=games)] == [
        "a%3Ab:c",
        "a:b:c",
    ]


@pytest.mark.parametrize(
    "second",
    [
        {**PITCH, "payload": {**PITCH["payload"], "balls": 2}},  # 같은 revision
        {**END, "revision": 1, "source_event_id": "p-1"},
    ],
)
def test_conflicting_correction_is_refused(second):
    with pytest.raises(feed.FeedError, match="2번째 줄"):
        parse(PITCH, second)


def test_largest_count_is_accepted():
    payload = {**PITCH["payload"], "outs": 2, "balls": 3, "strikes": 2, "bases": 7}
    (record,) = parse({**PITCH, "payload": payload})
    assert record["payload"] == payload


@pytest.mark.parametrize(
    "row",
    [
        {**PITCH, "source": "REPLAY"},
        {**PITCH, "kind": "GAME_SCORE"},
        {**PITCH, "op": "DELETE"},
        {**PITCH, "game_id": "G9"},
        {**PITCH, "revision": True},
        {**PITCH, "revision": -1},
        {**PITCH, "observed_at": "2025-05-10T20:59:30"},
        {**PITCH, "observed_at": "2025-05-10T12:00:01Z"},
        {**PITCH, "received_at": "2025-05-10T11:59:31Z"},
        {k: v for k, v in PITCH.items() if k != "observed_at"},
        {**PITCH, "payload": {}},
        {**PITCH, "payload": {**PITCH["payload"], "bottom": True}},
        {**PITCH, "source_event_id": "p\x00"},
        {**PITCH, "source_event_id": "p\ud800"},
        {**PITCH, "payload": {**PITCH["payload"], "outs": 3}},
        {**PITCH, "payload": {**PITCH["payload"], "balls": 4}},
        {**PITCH, "payload": {**PITCH["payload"], "strikes": 3}},
        {**PITCH, "payload": {**PITCH["payload"], "bases": 8}},
        {**PITCH, "payload": {**PITCH["payload"], "speed": 150}},
        {**END, "payload": {"confirmed_end_at": None}},
        {**END, "payload": {"confirmed_end_at": "2025-05-10T11:59:51Z"}},
        {
            **END,
            "observed_at": None,
            "payload": {"confirmed_end_at": "2025-05-10T12:30:00Z"},
        },
    ],
)
def test_wrong_line_is_refused(row):
    with pytest.raises(feed.FeedError, match="1번째 줄"):
        parse(row)


def test_one_wrong_line_stops_the_whole_file(tmp_path, games_map, capsys, monkeypatch):
    monkeypatch.setattr(feed, "_now", lambda: NOW)
    path = write_pitches(tmp_path, PITCH, {**END, "op": "private-text"})
    assert feed.main(["pitches", "--input", path, "--games-map", games_map]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "2번째 줄" in err and "private-text" not in err


def test_output_never_overwrites_the_original(tmp_path, games_map, monkeypatch):
    monkeypatch.setattr(feed, "_now", lambda: NOW)
    path = write_pitches(tmp_path, PITCH)
    command = ["pitches", "--input", path, "--games-map", games_map, "--output"]
    assert feed.main([*command, path]) == 1
    with open(path, encoding="utf-8") as source:
        assert read_lines(source.read()) == [PITCH]
    made = tmp_path / "records.jsonl"
    assert feed.main([*command, str(made)]) == 0
    assert read_lines(made.read_text(encoding="utf-8")) == parse(PITCH)


# 저장 ---------------------------------------------------------------------


def test_store_saves_without_printing(sports, games_map, observations, capsys):
    assert feed.main(["live", "--games-map", games_map, "--store"]) == 0
    assert [r["payload"]["game_id"] for r in observations.saved] == [101]
    assert observations.events == ["open", "commit"]
    out, err = capsys.readouterr()
    assert out == "" and "새로 저장 1건" in err


def test_without_the_flag_nothing_is_stored(sports, games_map, observations):
    assert feed.main(["live", "--games-map", games_map]) == 0
    assert observations.saved == [] and observations.events == []


def test_store_without_observations_stops_before_the_call(
    sports, games_map, monkeypatch, capsys
):
    monkeypatch.setitem(sys.modules, "prediction.observations", None)
    assert feed.main(["live", "--games-map", games_map, "--store"]) == 1
    assert sports.requests == []
    assert "prediction.observations" in capsys.readouterr().err


def test_failed_store_rolls_everything_back(
    sports, games_map, observations, tmp_path, capsys
):
    observations.error = ValueError("private-text")
    path = write_pitches(tmp_path, PITCH, END)
    command = ["pitches", "--input", path, "--games-map", games_map, "--store"]
    assert feed.main(command) == 1
    assert observations.events == ["open", "rollback"]
    err = capsys.readouterr().err
    assert "ValueError" in err and "private-text" not in err


def test_store_writes_in_one_order(games_map, observations, tmp_path, monkeypatch):
    monkeypatch.setattr(feed, "_now", lambda: NOW)
    fixed = {**PITCH, "revision": 1}
    first = {**PITCH, "source_event_id": "p-0"}
    path = write_pitches(tmp_path, fixed, PITCH, first, END)
    command = ["pitches", "--input", path, "--games-map", games_map, "--store"]
    assert feed.main(command) == 0
    assert [(r["source_event_id"], r["revision"]) for r in observations.saved] == [
        ("G1:end-1", 0),
        ("G1:p-0", 0),
        ("G1:p-1", 0),
        ("G1:p-1", 1),
    ]


@pytest.mark.parametrize(
    ("sessions", "reason"),
    [
        ([], "event_sessions에 없음"),
        ([("session-b", "replay-1", "BASEBALL")], "재생한 행사"),
        ([("session-b", None, "CONCERT")], "야구 경기가 아님"),
    ],
)
def test_wrong_session_is_refused_before_any_write(
    games_map, observations, tmp_path, monkeypatch, capsys, sessions, reason
):
    monkeypatch.setattr(feed, "_now", lambda: NOW)
    observations.sessions = sessions
    path = write_pitches(tmp_path, PITCH, END)
    command = ["pitches", "--input", path, "--games-map", games_map, "--store"]
    assert feed.main(command) == 1
    assert observations.saved == [] and observations.events == ["open", "rollback"]
    assert reason in capsys.readouterr().err


def test_replayed_session_in_the_real_table_is_refused(api):
    """Postgres가 있을 때만 돈다. 칸 이름이 실제 표와 맞는지 본다."""
    venue = "venue_baseball_feed"
    api.sql("insert into event_venues (event_venue_id, name) values (%s, '시험')", venue)
    try:
        ((replay,),) = api.sql(
            "insert into event_replays (scenario_id, event_venue_id, story_started_at,"
            " started_at) values ('jamsil-2024-08-03', %s, %s, %s) returning replay_id",
            venue, NOW, NOW,
        )  # fmt: skip
        ((session,),) = api.sql(
            "insert into event_sessions (event_venue_id, replay_id, name, kind,"
            " starts_at, expected_end_at, attendance, inning, score_gap) values"
            " (%s, %s, '야구', 'BASEBALL', %s, %s, 100, 9, 1) returning"
            " event_session_id",
            venue, replay, NOW - timedelta(hours=3), NOW,
        )  # fmt: skip
        with pytest.raises(feed.FeedError, match="재생한 행사"):
            feed.check_sessions(api.conn, [{"event_session_id": session}])
        with pytest.raises(feed.FeedError, match="event_sessions에 없음"):
            feed.check_sessions(api.conn, [{"event_session_id": "none"}])
    finally:
        for table in ("event_sessions", "event_replays", "event_venues"):
            api.sql(f"delete from {table} where event_venue_id = %s", venue)


def test_past_game_is_not_stored(sports, games_map, observations, monkeypatch):
    monkeypatch.setattr(feed, "_now", lambda: NOW + timedelta(days=3))
    command = ["live", "--game-id", "101", "--games-map", games_map, "--store"]
    assert feed.main(command) == 1
    assert observations.saved == [] and observations.events == []
