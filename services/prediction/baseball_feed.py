"""KBO 경기 점수(API-SPORTS)와 실측 투구 파일을 관측 계약 v1의 기록으로 바꾼다.

services 폴더에서 실행한다: python -m prediction.baseball_feed <명령> --help

    live     오늘(또는 하루, 한 경기)의 점수를 한 번 받는다
    history  지난 기간의 점수를 JSONL로 받는다. 운영 DB에는 넣지 않는다
    pitches  제공자가 준 실측 투구·종료 JSONL을 읽는다

API-SPORTS는 이닝 점수만 주고 투구나 관측 시각은 주지 않는다. 그래서 점수는 GAME_SCORE로만
만들고 observed_at을 비운다. 경기가 끝난 상태(FT)여도 끝난 시각을 모르므로 END를 만들지
않는다. PITCH와 END는 pitches 명령으로만 들어온다.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
import psycopg

from core.config import database_url

# httpx는 부른 주소를 INFO로 남긴다
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

URL = "https://v1.baseball.api-sports.io/games"
LEAGUE = 5  # KBO
KOREA = timezone(timedelta(hours=9))
TIMEOUT = 10  # 연결, 읽기 한 조각마다
TOTAL_SECONDS = 30  # 한 번 부를 때 연결부터 본문 끝까지
MAX_BYTES = 16 * 1024 * 1024  # 한 시즌 840경기가 한 번에 온다
ATTEMPTS = 2  # 다시 부를 때마다 하루 한도를 쓴다
RETRY_WAIT = 2
STORE_WITHIN = timedelta(hours=36)  # 이보다 먼저 시작한 경기는 운영 DB에 넣지 않는다
transport: httpx.AsyncBaseTransport | None = None  # 시험에서 바꾼다

LINE_FIELDS = {
    "source", "source_event_id", "game_id", "kind",
    "revision", "op", "observed_at", "payload",
}  # fmt: skip
# 3아웃, 4볼, 3스트라이크는 이어지는 경기 상태가 아니라 거절한다. 짐작해 고치지 않는다
PITCH_RANGES = {
    "inning": (1, None),
    "bottom": (0, 1),
    "outs": (0, 2),
    "bases": (0, 7),
    "home": (0, None),
    "away": (0, None),
    "balls": (0, 3),
    "strikes": (0, 2),
    "pitch_no": (1, None),
}
SESSIONS = """select event_session_id, replay_id, kind from event_sessions
    where event_session_id = any(%s)"""


class FeedError(Exception):
    """사용자에게 보여도 되는 글만 담는다. 키, 주소, 입력 원문은 넣지 않는다."""

    code = 1


class PlanError(FeedError):
    code = 3


class QuotaError(FeedError):
    code = 4


def _now():
    return datetime.now(timezone.utc)


def parse_time(value, name):
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            raise ValueError
        return at.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise FeedError(f"{name}: 시간대가 있는 ISO 8601 시각이 아님") from None


def format_time(at):
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _check_count(value, name, least=0, most=None):
    if type(value) is not int or value < least or (most is not None and value > most):
        raise FeedError(f"{name}: 정수가 아니거나 범위를 벗어남")
    return value


def _check_text(value, name):
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or not value.isprintable()  # DB나 UTF-8 파일에 쓸 수 없는 글자
    ):
        raise FeedError(f"{name}: 비었거나 쓸 수 없는 글자가 있음")
    return value


def _reject_repeated(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError
    return found


def _reject_constant(_):
    raise ValueError


def load_json(text, name):
    try:
        return json.loads(
            text, object_pairs_hook=_reject_repeated, parse_constant=_reject_constant
        )
    except (ValueError, RecursionError):
        raise FeedError(f"{name}: 읽을 수 없는 JSON이거나 이름이 겹침") from None


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


# API-SPORTS ---------------------------------------------------------------


def get_api_key():
    key = (os.getenv("API_SPORTS_KEY") or "").strip()
    if not key:
        raise FeedError("API_SPORTS_KEY가 없음")
    if not key.isascii() or not key.isprintable():
        raise FeedError("API_SPORTS_KEY에 쓸 수 없는 글자가 있음")
    return key


async def _read_content(answer):
    content = bytearray()
    async for part in answer.aiter_bytes():
        content += part
        if len(content) > MAX_BYTES:
            raise FeedError("API-SPORTS 응답이 너무 큼")
    return bytes(content)


async def _request(key, params):
    """한 번 부른다. (상태, 헤더, 본문)

    httpx의 timeout은 조각마다 새로 세어, 조금씩 오는 응답을 끊지 못한다. 그래서 연결부터
    헤더와 본문까지 한 번에 TOTAL_SECONDS로 묶는다.
    """
    async with (
        asyncio.timeout(TOTAL_SECONDS),
        httpx.AsyncClient(
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,  # 환경 변수의 프록시로 키를 보내지 않는다
            transport=transport,
        ) as client,
        client.stream(
            "GET", URL, params=params, headers={"x-apisports-key": key}
        ) as answer,
    ):
        content = await _read_content(answer) if answer.status_code == 200 else b""
        return answer.status_code, answer.headers, content


def fetch_games(key, params):
    """(경기 목록, 오늘 남은 요청 수). 남은 수를 알 수 없으면 None."""
    problem = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_WAIT)
        try:
            status, headers, content = asyncio.run(_request(key, params))
        except (httpx.HTTPError, TimeoutError) as e:
            problem = type(e).__name__
            continue
        if status == 499 or status >= 500:  # 499는 API-SPORTS 쪽 시간 초과
            problem = f"HTTP {status}"
            continue
        if status == 429:
            raise QuotaError("API-SPORTS 요청 한도를 넘음 (HTTP 429)")
        if status != 200:
            raise FeedError(f"API-SPORTS가 거절함 (HTTP {status})")
        left = headers.get("x-ratelimit-requests-remaining", "")
        return read_games(content), int(left) if left.isdecimal() else None
    raise FeedError(f"API-SPORTS에서 받지 못함 ({problem})")


def read_games(content):
    """응답의 겉모양을 확인하고 경기 목록을 꺼낸다. 오류도 HTTP 200으로 온다."""
    body = load_json(content, "API-SPORTS 응답")
    if not isinstance(body, dict) or not isinstance(body.get("errors"), (list, dict)):
        raise FeedError("API-SPORTS 응답의 모양이 다름")
    if errors := body["errors"]:
        # 오류 글에는 계정 정보가 있을 수 있어 이름만 쓴다
        names = set(errors) if isinstance(errors, dict) else set()
        if "plan" in names:
            raise PlanError("지금 요금제로 볼 수 없는 시즌이나 날짜 (errors.plan)")
        if names & {"requests", "rateLimit"}:
            raise QuotaError("API-SPORTS 요청 한도를 넘음 (errors)")
        shown = sorted(n for n in names if re.fullmatch(r"[A-Za-z_]{1,30}", n))
        raise FeedError(f"API-SPORTS 오류 ({', '.join(shown) or '이름 없음'})")
    games, paging = body.get("response"), body.get("paging")
    if not isinstance(games, list) or body.get("results") != len(games):
        raise FeedError("API-SPORTS 응답의 경기 수가 맞지 않음")
    if isinstance(paging, dict) and paging.get("total") not in (None, 0, 1):
        raise FeedError("API-SPORTS 응답이 여러 쪽으로 나뉨")
    ids = [get_game_id(game) for game in games]
    if len(set(ids)) != len(ids):
        raise FeedError("API-SPORTS 응답에 같은 경기가 두 번 있음")
    return games


def get_game_id(raw):
    return _check_count(raw.get("id") if isinstance(raw, dict) else None, "경기 ID", 1)


def _read_score(side, name):
    """모르는 점수는 0이 아니라 null로 둔다."""
    total, innings = side["total"], side["innings"]
    if total is not None:
        _check_count(total, f"{name} 점수")
    for inning, runs in innings.items():
        if inning != "extra" and not inning.isdecimal():
            raise FeedError(f"{name} 이닝 이름이 다름")
        if runs is not None:
            _check_count(runs, f"{name} 이닝 점수")
    return total, dict(innings)


def parse_game(raw, season=None):
    """GAME_SCORE의 payload."""
    game_id = get_game_id(raw)
    try:
        league, status = raw["league"], raw["status"]["short"]
        if league["id"] != LEAGUE:
            raise FeedError("KBO 경기가 아님")
        if season is not None and league["season"] != season:
            raise FeedError("요청한 시즌이 아님")
        if not re.fullmatch(r"[A-Z0-9]{1,8}", status):
            raise FeedError("경기 상태를 읽을 수 없음")
        scheduled_at = parse_time(raw["date"], "경기 날짜")
        if scheduled_at.timestamp() != _check_count(raw["timestamp"], "timestamp"):
            raise FeedError("date와 timestamp가 다름")
        home, home_innings = _read_score(raw["scores"]["home"], "홈")
        away, away_innings = _read_score(raw["scores"]["away"], "원정")
        return {
            "game_id": game_id,
            "league_id": LEAGUE,
            "season": _check_count(league["season"], "시즌", 1),
            "scheduled_at": format_time(scheduled_at),
            "status": status,
            "home_team_id": _check_count(raw["teams"]["home"]["id"], "홈 팀", 1),
            "away_team_id": _check_count(raw["teams"]["away"]["id"], "원정 팀", 1),
            "home": home,
            "away": away,
            "home_innings": home_innings,
            "away_innings": away_innings,
        }
    except FeedError as e:
        raise FeedError(f"경기 {game_id}: {e}") from None
    except (KeyError, TypeError, AttributeError):
        raise FeedError(f"경기 {game_id}: 응답의 모양이 다름") from None


def make_score_record(game, event_session_id, received_at):
    """API가 개정 번호도 관측 시각도 주지 않아, 받을 때마다 다른 관측으로 남긴다.

    내용만으로 ID를 만들면 점수가 고쳐졌다가 되돌아온 것을 중복으로 버리게 된다.
    """
    digest = hashlib.sha256(dumps(game).encode()).hexdigest()[:16]
    return {
        "schema_version": 1,
        "source": "API-SPORTS",
        "source_event_id": (
            f"game:{game['game_id']}:{received_at:%Y%m%dT%H%M%S%fZ}:{digest}"
        ),
        "event_session_id": event_session_id,
        "kind": "GAME_SCORE",
        "revision": 0,
        "op": "UPSERT",
        "observed_at": None,
        "received_at": format_time(received_at),
        "payload": game,
    }


# 파일 ---------------------------------------------------------------------


def read_games_map(path):
    """{"공급자의 경기 ID": "event_session_id"}. 날짜나 팀으로 짐작해 잇지 않는다."""
    found = load_json(path.read_bytes(), "경기 매핑")
    if not isinstance(found, dict) or not found:
        raise FeedError("경기 매핑: 비었거나 모양이 다름")
    for game_id, session in found.items():
        _check_text(game_id, "경기 매핑의 경기 ID")
        _check_text(session, "경기 매핑의 event_session_id")
    if len(set(found.values())) != len(found):
        raise FeedError("경기 매핑: 한 회차에 경기가 둘 이상 이어짐")
    return found


def _check_payload(kind, op, payload, observed_at, received_at):
    if not isinstance(payload, dict):
        raise FeedError("payload: 객체가 아님")
    if op == "CANCEL" and not payload:
        return payload
    if kind == "PITCH":
        if set(payload) != set(PITCH_RANGES):
            raise FeedError("payload: PITCH의 칸이 다름")
        for name, (least, most) in PITCH_RANGES.items():
            _check_count(payload[name], f"payload.{name}", least, most)
        return payload
    if set(payload) != {"confirmed_end_at"}:
        raise FeedError("payload: END의 칸이 다름")
    ended_at = parse_time(payload["confirmed_end_at"], "payload.confirmed_end_at")
    if ended_at > (observed_at or received_at):
        raise FeedError("payload.confirmed_end_at: 아직 끝나지 않은 때라 실제 종료가 아님")
    return {"confirmed_end_at": format_time(ended_at)}


def make_event_id(game_id, provided_id):
    """제공자의 ID는 경기 안에서만 다를 수 있어 경기 ID를 앞에 붙인다.

    경기 ID의 콜론을 바꿔 두어야 "a:b"의 "c"와 "a"의 "b:c"가 같아지지 않는다.
    """
    return f"{quote(game_id, safe='')}:{provided_id}"


def parse_line(text, games_map, received_at):
    row = load_json(text, "줄")
    if not isinstance(row, dict) or set(row) != LINE_FIELDS:
        raise FeedError("칸이 빠졌거나 모르는 칸이 있음")
    if row["source"] != "LICENSED":
        raise FeedError("source: 실측 파일은 LICENSED만 받음")
    if row["kind"] not in ("PITCH", "END"):
        raise FeedError("kind: PITCH나 END가 아님")
    if row["op"] not in ("UPSERT", "CANCEL"):
        raise FeedError("op: UPSERT나 CANCEL이 아님")
    session = games_map.get(_check_text(row["game_id"], "game_id"))
    if session is None:
        raise FeedError("game_id: 경기 매핑에 없음")
    observed_at = row["observed_at"]
    if observed_at is not None:  # 제공자가 모르는 시각은 채우지 않고 null로 둔다
        observed_at = parse_time(observed_at, "observed_at")
        if observed_at > received_at:
            raise FeedError("observed_at: 받은 때보다 뒤라 실측이 아님")
    return {
        "schema_version": 1,
        "source": "LICENSED",
        "source_event_id": make_event_id(
            row["game_id"], _check_text(row["source_event_id"], "source_event_id")
        ),
        "event_session_id": session,
        "kind": row["kind"],
        "revision": _check_count(row["revision"], "revision"),
        "op": row["op"],
        "observed_at": observed_at and format_time(observed_at),
        "received_at": format_time(received_at),
        "payload": _check_payload(
            row["kind"], row["op"], row["payload"], observed_at, received_at
        ),
    }


def parse_pitches(content, games_map, received_at):
    """실측 JSONL을 읽는다. 한 줄이라도 틀리면 파일 전체를 받지 않는다.

    정정과 철회는 같은 경기, 같은 source_event_id의 더 큰 revision이다. 앞 개정도 지우지
    않고 모두 넘긴다.
    """
    try:
        lines = content.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise FeedError("실측 파일: UTF-8이 아님") from None
    records, kinds = {}, {}
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = parse_line(line, games_map, received_at)
            event_id = record["source_event_id"]
            if kinds.setdefault(event_id, record["kind"]) != record["kind"]:
                raise FeedError("정정이 kind를 바꿈")
            key = event_id, record["revision"]
            if records.setdefault(key, record) != record:
                raise FeedError("같은 revision인데 내용이 다름")
        except FeedError as e:
            raise FeedError(f"실측 파일 {number}번째 줄: {e}") from None
    return list(records.values())


# 내보내기 -----------------------------------------------------------------


def load_append():
    try:
        from prediction.observations import append
    except ImportError:
        raise FeedError(
            "--store를 쓸 수 없음: prediction.observations.append가 아직 없음"
        ) from None
    return append


def check_sessions(conn, records):
    """매핑이 가리키는 회차가 실제 야구 경기인지 본다. 재생한 지난 행사에는 쓰지 않는다."""
    wanted = sorted({record["event_session_id"] for record in records})
    found = {row[0]: row[1:] for row in conn.execute(SESSIONS, (wanted,)).fetchall()}
    for session in wanted:
        if session not in found:
            raise FeedError(f"회차 {session}: event_sessions에 없음")
        replay_id, kind = found[session]
        if replay_id is not None:
            raise FeedError(f"회차 {session}: 재생한 행사라 관측을 저장하지 않음")
        if kind != "BASEBALL":
            raise FeedError(f"회차 {session}: 야구 경기가 아님")


def store_records(append, records):
    """모두 저장하거나 하나도 저장하지 않는다. 새로 저장한 수를 돌려준다."""
    if not records:
        return 0
    # 동시에 도는 수집기가 서로 기다리다 멈추지 않게 늘 같은 순서로 쓴다
    ordered = sorted(
        records, key=lambda r: (r["source"], r["source_event_id"], r["revision"])
    )
    try:
        with psycopg.connect(database_url(), connect_timeout=5) as conn:
            check_sessions(conn, ordered)
            return sum(bool(append(conn, record)) for record in ordered)
    except FeedError:
        raise
    except Exception as e:  # 오류 글에 저장하려던 원문이나 DB 주소가 있을 수 있다
        raise FeedError(f"DB에 저장하지 못해 모두 되돌림 ({type(e).__name__})") from None


def write_lines(rows, path):
    text = "".join(dumps(row) + "\n" for row in rows)
    if path is None:
        sys.stdout.write(text)
        return
    with path.open("x", encoding="utf-8") as target:  # 받은 원본을 덮어쓰지 않게
        target.write(text)


def deliver(records, append, output):
    if append:
        saved = store_records(append, records)
        return f"새로 저장 {saved}건, 이미 있음 {len(records) - saved}건"
    write_lines(records, output)
    return f"기록 {len(records)}건"


# 명령 ---------------------------------------------------------------------


def _note(text):
    print(text, file=sys.stderr)


def _get_korean_date(game):
    return parse_time(game["scheduled_at"], "경기 날짜").astimezone(KOREA).date()


def collect_games(args, params, pick=lambda game: True):
    if args.list_games and args.store:
        raise FeedError("--list-games는 --store와 같이 쓸 수 없음")
    games_map = None if args.list_games else read_games_map(args.games_map)
    wanted = params.get("id")
    if games_map and wanted and str(wanted) not in games_map:
        raise FeedError("--game-id가 경기 매핑에 없음")
    # 저장할 수 없으면 한도를 쓰기 전에 멈춘다
    append = load_append() if args.store else None
    raws, left = fetch_games(get_api_key(), params)
    received_at = _now()
    if wanted and [get_game_id(raw) for raw in raws] != [wanted]:
        raise FeedError("요청한 경기가 응답에 없음")

    # 매핑에 없는 경기는 모양이 달라도 우리 경기를 막지 않게 읽지 않는다
    games = [
        parse_game(raw, params.get("season"))
        for raw in raws
        if games_map is None or str(get_game_id(raw)) in games_map
    ]
    games = [game for game in games if pick(game)]
    if games_map is None:
        names = "game_id", "scheduled_at", "status", "home_team_id", "away_team_id"
        write_lines([{n: game[n] for n in names} for game in games], args.output)
        done = f"경기 {len(games)}건"
    else:
        if append and any(
            parse_time(game["scheduled_at"], "경기 날짜") < received_at - STORE_WITHIN
            for game in games
        ):
            raise FeedError("지난 경기는 운영 DB에 넣지 않음. history로 파일에 받기")
        records = [
            make_score_record(game, games_map[str(game["game_id"])], received_at)
            for game in games
        ]
        done = deliver(records, append, args.output)
    _note(
        f"{done} (응답 {len(raws)}건, 매핑이 없거나 기간 밖 {len(raws) - len(games)}건,"
        f" 오늘 남은 요청 {'알 수 없음' if left is None else left})"
    )


def live(args):
    if args.game_id:
        return collect_games(args, {"id": args.game_id})
    day = args.date or _now().astimezone(KOREA).date()
    collect_games(
        args, {"league": LEAGUE, "season": day.year, "date": day.isoformat()}
    )


def history(args):
    """시즌을 한 번에 받아 기간만 고른다. 날마다 부르면 한도를 날 수만큼 쓴다."""
    first, last = args.first, args.last
    if first > last or first.year != last.year:
        raise FeedError("기간은 한 시즌(같은 해) 안에서 앞뒤가 맞아야 함")
    if last >= _now().astimezone(KOREA).date():
        raise FeedError("history는 어제까지만 받음. 오늘은 live를 쓰기")
    collect_games(
        args,
        {"league": LEAGUE, "season": first.year},
        lambda game: first <= _get_korean_date(game) <= last,
    )


def pitches(args):
    games_map = read_games_map(args.games_map)
    append = load_append() if args.store else None
    content = args.input.read_bytes()
    records = parse_pitches(content, games_map, _now())
    unknown = sum(record["observed_at"] is None for record in records)
    ends = sum(record["kind"] == "END" for record in records)
    done = deliver(records, append, args.output)
    _note(f"{done} (종료 {ends}건, 관측 시각을 몰라 예측에 못 쓰는 것 {unknown}건)")


def _parse_game_id(text):
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("경기 ID는 1 이상의 정수")
    return int(text)


def make_parser():
    parser = argparse.ArgumentParser(
        prog="prediction.baseball_feed",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def add(work, text, can_store=True):
        command = commands.add_parser(work.__name__, help=text)
        command.set_defaults(work=work, store=False)
        target = command.add_mutually_exclusive_group()
        target.add_argument(
            "--output", type=Path, help="새 JSONL 파일. 비우면 화면에 쓴다"
        )
        if can_store:
            target.add_argument("--store", action="store_true", help="DB에 저장한다")
        return command

    def add_games(command):
        choice = command.add_mutually_exclusive_group(required=True)
        choice.add_argument("--games-map", type=Path, help="경기 ID와 회차의 매핑 JSON")
        choice.add_argument(
            "--list-games",
            action="store_true",
            help="매핑을 만들 때 볼 경기 ID, 일정, 팀만 낸다",
        )

    command = add(live, "점수를 한 번 받는다")
    add_games(command)
    when = command.add_mutually_exclusive_group()
    when.add_argument("--date", type=date.fromisoformat, help="비우면 한국의 오늘")
    when.add_argument("--game-id", type=_parse_game_id)

    command = add(history, "지난 기간의 점수를 파일로 받는다", can_store=False)
    add_games(command)
    command.add_argument(
        "--from", dest="first", type=date.fromisoformat, required=True
    )
    command.add_argument("--to", dest="last", type=date.fromisoformat, required=True)

    command = add(pitches, "실측 투구·종료 JSONL을 읽는다")
    command.add_argument("--games-map", type=Path, required=True)
    command.add_argument("--input", type=Path, required=True)
    return parser


def main(argv=None):
    """0 성공, 1 오류, 2 명령을 잘못 씀, 3 요금제, 4 한도."""
    args = make_parser().parse_args(argv)
    try:
        args.work(args)
    except FeedError as e:
        _note(f"오류: {e}")
        return e.code
    except OSError as e:
        _note(f"오류: 파일을 읽거나 쓰지 못함 ({type(e).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
