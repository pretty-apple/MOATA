import logging
import re
import time
from datetime import date, datetime, timedelta

import httpx
import psycopg

from prediction.city import KOREA
from prediction.event_schedule import UPSERT, ScheduleError, _lock_venue

URL = "https://mykbostats.com/schedule/week_of/"
WEEKS = 9
CRAWL_DELAY = 5  # 이 사이트의 robots.txt가 정한 간격
VENUE = "jamsil-baseball"
HOMES = {"LG", "Doosan"}
NAMES = {"Doosan": "두산", "Hanwha": "한화", "Kia": "KIA", "Kiwoom": "키움", "Lotte": "롯데", "Samsung": "삼성"}
SEATS = {"야구장": 23750, "올림픽주경기장": 18000}
MOVED = date(2027, 1, 1)
GAME = re.compile(r'<a id="game-line-(\d+)"(.*?)</a>', re.S)
transport: httpx.BaseTransport | None = None
log = logging.getLogger(__name__)


def parse(page: str) -> dict[str, tuple[datetime, str, str, bool]]:
    games = {}
    for game_id, block in GAME.findall(page):
        teams = re.findall(r"min-w-0 truncate[^>]*>\s*([^<\s][^<]*?)\s*<", block)
        at = re.search(r'data-game-datetime="([^"]+)"', block)
        if len(teams) < 2 or not at:
            raise ScheduleError("야구 일정 형식 오류")
        starts_at = datetime.fromisoformat(at[1])
        if starts_at.tzinfo is None:
            raise ScheduleError("야구 일정 시간대 없음")
        is_canceled = bool(re.search(r"Cancel|Postpone", re.sub(r"<[^>]+>", " ", block)))
        games[game_id] = (starts_at, teams[0], teams[1], is_canceled)
    return games


def _read(today: date) -> dict[str, tuple[datetime, str, str, bool]]:
    games = {}
    with httpx.Client(transport=transport, timeout=20, headers={"User-Agent": "moata"}) as http:
        for week in range(WEEKS + 1):
            if week:
                time.sleep(CRAWL_DELAY)
            try:
                response = http.get(f"{URL}{today + timedelta(weeks=week)}")
                response.raise_for_status()
            except httpx.HTTPError as error:
                raise ScheduleError(f"야구 일정 조회 실패 {type(error).__name__}") from None
            games.update(parse(response.text))
    return games


def _build_sessions(event_venue_id: str, games: dict[str, tuple]) -> dict[str, tuple]:
    sessions = {}
    for game_id, (starts_at, away, home, is_canceled) in games.items():
        if home not in HOMES:
            continue
        hall = "올림픽주경기장" if starts_at.astimezone(KOREA).date() >= MOVED else "야구장"
        key = f"KBO:{game_id}"
        sessions[key] = (
            event_venue_id, "FILE", key, f"{NAMES.get(away, away)} vs {NAMES.get(home, home)}", "BASEBALL",
            starts_at, None, SEATS[hall], "CANCELED" if is_canceled else "SCHEDULED", None, hall,
        )
    return sessions


def _save(conn: psycopg.Connection, event_venue_id: str, games: dict[str, tuple]) -> None:
    sessions = _build_sessions(event_venue_id, games)
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(UPSERT, sessions.values())
        if games:
            starts = [game[0] for game in games.values()]
            cur.execute(
                """
                update event_sessions set status = 'CANCELED', updated_at = clock_timestamp()
                where event_venue_id = %s and source = 'FILE' and source_key like 'KBO:%%'
                  and status = 'SCHEDULED' and starts_at > clock_timestamp()
                  and starts_at between %s and %s and source_key <> all(%s)
                """,
                (event_venue_id, min(starts), max(starts), list(sessions)),
            )


def collect_baseball(conn: psycopg.Connection, today: date) -> bool:
    try:
        with conn.transaction():
            venue = conn.execute(
                "select event_venue_id from event_venue_sources where source = 'FILE' and external_id = %s",
                (VENUE,),
            ).fetchone()
        if venue is None:
            return True
        games = _read(today)
        with _lock_venue(conn, venue[0]):
            _save(conn, venue[0], games)
        return True
    except (ScheduleError, psycopg.Error, ValueError) as error:
        reason = str(error) if isinstance(error, ScheduleError) else type(error).__name__
        log.error("야구 일정 수집 실패 %s", reason)
        return False
