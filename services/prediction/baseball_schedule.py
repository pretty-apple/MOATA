import html
import json
import logging
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta

import httpx
import psycopg

from prediction.city import KOREA
from prediction.event_schedule import UPSERT, ScheduleError, _lock_venue

SITE = "https://www.koreabaseball.com"
URL = f"{SITE}/ws/Schedule.asmx/GetScheduleList"
HEADERS = {"User-Agent": "moata", "Referer": f"{SITE}/Schedule/Schedule.aspx"}
SERIES = "0,9,6,3,4,5,7"  # 정규시즌과 포스트시즌
AHEAD = 60
VENUE = "jamsil-baseball"
STADIUM = "잠실"
SEATS = {"야구장": 23750, "올림픽주경기장": 18000}
MOVED = date(2027, 1, 1)
transport: httpx.BaseTransport | None = None
log = logging.getLogger(__name__)
Game = tuple[date, str, str, str, str, bool]


def parse(body: bytes, year: int) -> list[Game]:
    games, day = [], None
    for row in json.loads(body)["rows"]:
        cells = row["row"]
        texts = [html.unescape(re.sub(r"<[^>]+>", " ", c["Text"] or "")).strip() for c in cells]
        if cells[0]["Class"] == "day":
            day = date(year, *map(int, re.match(r"(\d\d)\.(\d\d)", texts[0]).groups()))
            cells, texts = cells[1:], texts[1:]
        if len(cells) < 4:
            continue
        teams = re.findall(r"<span[^>]*>([^<]+)</span>", cells[1]["Text"])
        if day is None or len(teams) < 2 or not re.fullmatch(r"\d\d:\d\d", texts[0]):
            raise ScheduleError("KBO 일정 형식 오류")
        games.append((day, texts[0], teams[0], teams[-1], texts[-2], "취소" in texts[-1]))
    return games


def _read(today: date) -> list[Game]:
    months = sorted({(d.year, d.month) for d in (today + timedelta(n) for n in range(AHEAD))})
    games = []
    with httpx.Client(transport=transport, timeout=20, headers=HEADERS) as http:
        for year, month in months:
            form = {"leId": 1, "srIdList": SERIES, "seasonId": year, "gameMonth": f"{month:02d}", "teamId": ""}
            try:
                response = http.post(URL, data=form)
                response.raise_for_status()
                games += parse(response.content, year)
            except (httpx.HTTPError, ValueError, LookupError, TypeError, AttributeError) as error:
                raise ScheduleError(f"KBO {year}-{month:02d} 조회 실패 {type(error).__name__}") from None
            time.sleep(1)
    return games


def _build_sessions(event_venue_id: str, games: list[Game]) -> dict[str, tuple]:
    sessions, seen = {}, Counter()
    for day, clock, away, home, stadium, is_canceled in games:
        if stadium != STADIUM:
            continue
        name = f"KBO:{day}:{away}:{home}"
        seen[name] += 1
        hall = "올림픽주경기장" if day >= MOVED else "야구장"
        key = f"{name}:{seen[name]}"
        sessions[key] = (
            event_venue_id, "FILE", key, f"{away} vs {home}", "BASEBALL",
            datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=KOREA), None,
            SEATS[hall], "CANCELED" if is_canceled else "SCHEDULED", None, hall,
        )
    return sessions


def _save(conn: psycopg.Connection, event_venue_id: str, games: list[Game]) -> None:
    sessions = _build_sessions(event_venue_id, games)
    months = sorted({f"{day:%Y-%m}" for day, *_ in games})
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(UPSERT, sessions.values())
        cur.execute(
            """
            update event_sessions set status = 'CANCELED', updated_at = clock_timestamp()
            where event_venue_id = %s and source = 'FILE' and source_key like 'KBO:%%'
              and status = 'SCHEDULED' and starts_at > clock_timestamp()
              and to_char(starts_at at time zone 'Asia/Seoul', 'YYYY-MM') = any(%s)
              and source_key <> all(%s)
            """,
            (event_venue_id, months, list(sessions)),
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
        log.error("KBO 일정 수집 실패 %s", reason)
        return False
