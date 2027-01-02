import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import httpx
import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from core.config import database_url
from prediction.city import KOREA
from prediction.contract import format_utc

URL = "https://kopis.or.kr/openApi/restful/"
transport: httpx.BaseTransport | None = None
log = logging.getLogger(__name__)
DAY = timedelta(days=1)
WEEKDAYS = "월화수목금토일"
HOLIDAY = 7
HOLIDAYS = {
    2023: "0101 0121 0122 0123 0124 0301 0505 0527 0529 0606 0815 "
          "0928 0929 0930 1002 1003 1009 1225",
    2024: "0101 0209 0210 0211 0212 0301 0410 0505 0506 0515 0606 "
          "0815 0916 0917 0918 1001 1003 1009 1225",
    2025: "0101 0127 0128 0129 0130 0301 0303 0505 0506 0603 0606 "
          "0815 1003 1005 1006 1007 1008 1009 1225",
    2026: "0101 0216 0217 0218 0301 0302 0501 0505 0524 0525 0603 "
          "0606 0717 0815 0817 0924 0925 0926 1003 1005 1009 1225",
    2027: "0101 0206 0207 0208 0209 0301 0501 0503 0505 0513 0606 "
          "0717 0719 0815 0816 0914 0915 0916 1003 1004 1009 1011 1225 1227",
}


class ScheduleError(Exception):
    pass


def is_holiday(day: date) -> bool:
    if day.year not in HOLIDAYS:
        raise ScheduleError(f"{day.year}년 공휴일 목록이 없습니다")
    return day.strftime("%m%d") in HOLIDAYS[day.year].split()


def weekday_times(text: str) -> dict[int, list[str]]:
    found: dict[int, set[str]] = {}
    for group in re.split(r"(?<=\))\s*,\s*", text.strip()):
        match = re.fullmatch(r"([^()]+)\(([^()]+)\)", group)
        if not match:
            return {}
        clocks = set()
        for value in match[2].split(","):
            clock = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value.strip())
            if not clock:
                return {}
            clocks.add(f"{int(clock[1]):02}:{clock[2]}")
        for part in match[1].split(","):
            part = part.strip()
            if part == "HOL":
                found.setdefault(HOLIDAY, set()).update(clocks)
                continue
            days = re.fullmatch(
                rf"([{WEEKDAYS}])(?:요일)?(?:\s*~\s*([{WEEKDAYS}])(?:요일)?)?",
                part,
            )
            if not days:
                return {}
            first = WEEKDAYS.index(days[1])
            last = WEEKDAYS.index(days[2] or days[1])
            for offset in range((last - first) % 7 + 1):
                found.setdefault((first + offset) % 7, set()).update(clocks)
    return {day: sorted(clocks) for day, clocks in found.items()}


def parse_runtime(text: str) -> timedelta | None:
    match = re.fullmatch(r"(?:(\d+)시간)?\s*(?:(\d+)분)?", text.strip())
    if not match:
        return None
    minutes = 60 * int(match[1] or 0) + int(match[2] or 0)
    return timedelta(minutes=minutes) if minutes else None


def session_starts(
    times: dict[int, list[str]], first: date, last: date
) -> list[datetime]:
    starts = []
    day = first
    while day <= last:
        key = HOLIDAY if is_holiday(day) and HOLIDAY in times else day.weekday()
        for clock in times.get(key, []):
            local = datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=KOREA)
            starts.append(local.astimezone(timezone.utc))
        day += DAY
    return starts


class Kopis:
    def __init__(self, api_key: str, http: httpx.BaseTransport) -> None:
        self.api_key = api_key
        self.http = http
        self.has_requested = False

    def fetch(self, path: str, **params: str | int) -> list[ET.Element]:
        sales = path == "prfstsPrfByFct"
        last_attempt = 0 if sales else 3
        for attempt in range(last_attempt + 1):
            if self.has_requested:
                time.sleep(0.2)
            self.has_requested = True
            try:
                request = httpx.Request(
                    "GET", URL + path, params={"service": self.api_key, **params},
                    extensions={"timeout": httpx.Timeout(30).as_dict()},
                )
                response = self.http.handle_request(request)
                try:
                    if response.is_server_error and attempt < last_attempt:
                        continue
                    if not response.is_success:
                        raise ScheduleError(f"KOPIS HTTP {response.status_code}")
                    body = response.read()
                    if sales and not body.strip():
                        return []
                    root = ET.fromstring(body)
                finally:
                    response.close()
                break
            except (
                httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError
            ) as error:
                if attempt == last_attempt:
                    reason = (
                        "시간 초과" if isinstance(error, httpx.TimeoutException)
                        else "연결 오류"
                    )
                    raise ScheduleError(f"KOPIS {reason}") from None
            except (
                httpx.HTTPError,
                httpx.InvalidURL,
                ET.ParseError,
                ValueError,
                LookupError,
            ):
                raise ScheduleError("KOPIS 응답을 받지 못했습니다") from None
        code = root.findtext(".//returncode")
        if code == "04":
            return []
        if sales and root.tag == "prfsts" and code in (None, "00"):
            return root.findall("prfst")
        if code not in (None, "00") or root.tag != "dbs":
            raise ScheduleError("KOPIS 응답 오류")
        rows = root.findall("db")
        if not rows and code is None and (len(root) or (root.text or "").strip()):
            raise ScheduleError("KOPIS 응답 형식 오류")
        return rows

    def sales(self, facility: str, day: date) -> dict[str, int]:
        stamp = day.strftime("%Y%m%d")
        rows = self.fetch(
            "prfstsPrfByFct", stdate=stamp, eddate=stamp, cpage=1, rows=100,
            sharea="11", shprfnmfct=facility,
        )
        found = {}
        seen = set()
        for row in rows:
            hall = row.findtext("prfnmplc", "").strip()
            if not hall or row.findtext("prfnmfct", "").strip() != facility:
                continue
            if hall in seen:
                found.pop(hall, None)
                continue
            seen.add(hall)
            if row.findtext("prfcnt", "").strip() != "1":
                continue
            sold = row.findtext("totnmrs", "").strip()
            times = row.findtext("prfdtcnt", "").strip()
            if not re.fullmatch(r"\d+|\d{1,3}(?:,\d{3})+", sold) or not times.isdecimal():
                continue
            count = int(times)
            if not count:
                continue
            people = round(int(sold.replace(",", "")) / count)
            if 0 < people <= 2_147_483_647:
                found[hall] = people
        return found

    def detail(self, path: str) -> ET.Element:
        rows = self.fetch(path)
        if len(rows) != 1:
            raise ScheduleError("KOPIS 상세 응답 누락")
        return rows[0]

    def list_shows(self, facility: str, first: date, last: date) -> set[str]:
        shows = set()
        while first <= last:
            end = min(first + 30 * DAY, last)
            seen = set()
            page = 1
            while True:
                rows = self.fetch(
                    "pblprfr", stdate=f"{first:%Y%m%d}", eddate=f"{end:%Y%m%d}",
                    cpage=page, rows=100, shprfnmfct=facility,
                )
                ids = {_required(row, "mt20id") for row in rows}
                if ids & seen:
                    raise ScheduleError("KOPIS 공연 목록 중복")
                seen.update(ids)
                shows.update(ids)
                if len(rows) < 100:
                    break
                page += 1
            first = end + DAY
        return shows


def _required(row: ET.Element, field: str) -> str:
    value = row.findtext(field, "").strip()
    if not value:
        raise ScheduleError(f"KOPIS {field} 누락")
    return value


def _get_halls(venue: ET.Element) -> dict[str, tuple[str | None, int | None]]:
    halls = {}
    for hall in venue.findall(".//mt13s//mt13id/.."):
        hall_id = hall.findtext("mt13id", "").strip()
        if not hall_id:
            continue
        name = hall.findtext("prfplcnm", "").strip() or None
        seats = hall.findtext("seatscale", "").strip().replace(",", "")
        capacity = int(seats) if seats.isdecimal() and int(seats) > 0 else None
        halls[hall_id] = (name, capacity)
    return halls


UPSERT = """
    insert into event_sessions
      (event_venue_id, source, source_key, name, kind, starts_at,
       expected_end_at, capacity, status, kopis_hall_id, hall)
    values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    on conflict (source, source_key) do update set
      event_venue_id = excluded.event_venue_id, name = excluded.name,
      kind = excluded.kind, starts_at = excluded.starts_at,
      expected_end_at = excluded.expected_end_at, capacity = excluded.capacity,
      kopis_hall_id = excluded.kopis_hall_id, hall = excluded.hall,
      status = excluded.status, updated_at = clock_timestamp()
"""


def _build_sessions(
    event_venue_id: str,
    show_id: str,
    show: ET.Element,
    halls: dict[str, tuple[str | None, int | None]],
    first: date,
    last: date,
) -> dict[str, tuple] | None:
    name = _required(show, "prfnm")
    kind = "OTHER"
    if "팬미팅" in name:
        kind = "FAN_MEETING"
    elif show.findtext("genrenm") == "대중음악":
        kind = "CONCERT"
    start = datetime.strptime(_required(show, "prfpdfrom"), "%Y.%m.%d").date()
    end = datetime.strptime(_required(show, "prfpdto"), "%Y.%m.%d").date()
    if end < start:
        raise ScheduleError("KOPIS 공연 기간 오류")
    times = weekday_times(show.findtext("dtguidance", ""))
    starts = session_starts(times, max(start, first), min(end, last))
    if not times or (not starts and first <= start <= end <= last):
        log.warning("요일 시각을 읽지 못한 공연 %s", show_id)
        return None
    runtime = parse_runtime(show.findtext("prfruntime", ""))
    hall_id = show.findtext("mt13id", "").strip()
    hall, capacity = halls.get(hall_id, (None, None))
    sessions = {}
    for at in starts:
        key = f"{show_id}:{format_utc(at)}"
        sessions[key] = (
            event_venue_id, "KOPIS", key, name, kind, at,
            at + runtime if runtime else None, capacity, "SCHEDULED",
            hall_id or None, hall,
        )
    return sessions


@contextmanager
def _lock_venue(conn: psycopg.Connection, event_venue_id: str) -> Iterator[None]:
    is_locked = False
    try:
        with conn.transaction():
            is_locked = conn.execute(
                "select pg_try_advisory_lock(hashtextextended(%s, 0))",
                (event_venue_id,),
            ).fetchone()[0]
        if not is_locked:
            raise ScheduleError("이미 수집 중인 행사장입니다")
        yield
    finally:
        if is_locked:
            with conn.transaction():
                conn.execute(
                    "select pg_advisory_unlock(hashtextextended(%s, 0))",
                    (event_venue_id,),
                )


MISSING_SALES = """
    with sessions as (
      select event_session_id, kopis_hall_id, split_part(source_key, ':', 1) as show_id,
        (starts_at at time zone 'Asia/Seoul')::date as day, attendance,
        coalesce(expected_end_at, starts_at + interval '3 hours') as ends_at
      from event_sessions
      where event_venue_id = %(venue)s and source = 'KOPIS' and status = 'SCHEDULED'
        and kopis_hall_id is not null
        and (starts_at at time zone 'Asia/Seoul')::date between %(today)s - 7 and %(today)s + 7
    ), past as (
      select day, kopis_hall_id, min(show_id) as show_id,
        array_agg(event_session_id) filter (where attendance is null) as ids
      from sessions where day < %(today)s
      group by day, kopis_hall_id
      having count(distinct show_id) = 1 and bool_or(attendance is null)
        and max(ends_at) <= greatest(now(), %(today)s::timestamp at time zone 'Asia/Seoul')
    )
    select day, kopis_hall_id, ids from past p
    where exists (
      select 1 from sessions s
      where s.day between %(today)s and p.day + 7 and s.ends_at > now()
        and s.show_id = p.show_id and s.kopis_hall_id = p.kopis_hall_id
        and s.attendance is null
    )"""


def _collect_sales(
    conn: psycopg.Connection, kopis: Kopis, venue: str, today: date,
    names: dict[str, tuple[str, str]],
) -> None:
    with conn.transaction():
        missing = conn.execute(MISSING_SALES, {"venue": venue, "today": today}).fetchall()
    requests = defaultdict(list)
    for day, hall_id, ids in missing:
        if hall_id not in names:
            log.warning("행사장 %s %s 판매 수 조회할 홀 미확인", venue, day)
            continue
        facility, hall = names[hall_id]
        requests[facility, day].append((hall, ids))
    for (facility, day), targets in requests.items():
        try:
            sales = kopis.sales(facility, day)
        except (ScheduleError, ValueError, OverflowError):
            log.warning("행사장 %s %s 판매 수 조회 실패", venue, day)
            continue
        with conn.transaction():
            for hall, ids in targets:
                if hall not in sales:
                    log.warning("행사장 %s %s 판매 수 미확인", venue, day)
                    continue
                conn.execute(
                    "update event_sessions set attendance = %s, updated_at = clock_timestamp()"
                    " where event_session_id = any(%s) and attendance is null and status = 'SCHEDULED'",
                    (sales[hall], ids),
                )


def _collect_venue(
    conn: psycopg.Connection,
    kopis: Kopis,
    event_venue_id: str,
    facility_ids: list[str],
    first: date,
    last: date,
) -> bool:
    halls = {}
    names = {}
    show_ids = set()
    for facility_id in facility_ids:
        venue = kopis.detail(f"prfplc/{facility_id}")
        if venue.findtext("mt10id", facility_id) != facility_id:
            raise ScheduleError("KOPIS 시설 ID 불일치")
        halls[facility_id] = _get_halls(venue)
        facility = _required(venue, "fcltynm")
        names.update({key: (facility, hall) for key, (hall, _) in halls[facility_id].items() if hall})
        show_ids.update(kopis.list_shows(facility, first, last))

    sessions = {}
    unread = []
    for show_id in sorted(show_ids):
        show = kopis.detail(f"pblprfr/{show_id}")
        if show.findtext("mt20id", show_id) != show_id:
            raise ScheduleError("KOPIS 공연 ID 불일치")
        facility_id = _required(show, "mt10id")
        if facility_id not in facility_ids:
            log.warning("연결되지 않은 시설 %s", show.findtext("fcltynm") or facility_id)
            continue
        rows = _build_sessions(
            event_venue_id, show_id, show, halls[facility_id], first, last
        )
        if rows is None:
            unread.append(show_id)
        else:
            sessions.update(rows)

    since = datetime.combine(first, datetime.min.time(), KOREA)
    until = datetime.combine(last + DAY, datetime.min.time(), KOREA)
    keys = list(sessions)
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(UPSERT, sessions.values())
        cur.execute(
            """
            update event_sessions
            set status = 'CANCELED', updated_at = clock_timestamp()
            where event_venue_id = %s and source = 'KOPIS' and status = 'SCHEDULED'
              and starts_at > clock_timestamp() and starts_at >= %s and starts_at < %s
              and source_key <> all(%s) and split_part(source_key, ':', 1) <> all(%s)
            """,
            (event_venue_id, since, until, keys, unread),
        )
        if unread:
            return False
        cur.execute(
            """
            insert into event_schedule_receipts
              (event_venue_id, source, covers_from, covers_until, received_at)
            values (%s, 'KOPIS', %s, %s, clock_timestamp())
            on conflict (event_venue_id, source) do update set
              covers_from = excluded.covers_from, covers_until = excluded.covers_until,
              received_at = excluded.received_at
            """,
            (event_venue_id, first, last),
        )
    try:
        _collect_sales(conn, kopis, event_venue_id, first, names)
    except psycopg.Error:
        log.warning("행사장 %s 판매 수 저장 실패", event_venue_id)
    return True


def collect_schedule(conn: psycopg.Connection, api_key: str, today: date) -> bool:
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise ScheduleError("열린 트랜잭션이 있어 수집할 수 없습니다")
    last = today + 59 * DAY
    is_holiday(today)
    is_holiday(last)
    with conn.transaction():
        venues = conn.execute(
            "select event_venue_id, array_agg(external_id order by external_id)"
            " from event_venue_sources where source = 'KOPIS' group by event_venue_id"
        ).fetchall()
    is_complete = True
    with transport or httpx.HTTPTransport() as http:
        kopis = Kopis(api_key, http)
        for event_venue_id, facility_ids in venues:
            try:
                with _lock_venue(conn, event_venue_id):
                    if not _collect_venue(
                        conn, kopis, event_venue_id, facility_ids, today, last
                    ):
                        is_complete = False
            except (ScheduleError, psycopg.Error, ValueError, OverflowError) as error:
                reason = type(error).__name__
                if isinstance(error, ScheduleError):
                    reason = str(error)
                log.error("행사장 %s 수집 실패 %s", event_venue_id, reason)
                is_complete = False
    return is_complete


async def list_actual_sessions(
    conn: psycopg.AsyncConnection, event_venue_id: str, since: datetime, until: datetime
) -> list[dict]:
    """시작이 [since, until)인 취소되지 않은 실제 회차. 모르는 종료 시각과 관객 수는 None이다."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            select * from event_sessions
            where event_venue_id = %s and starts_at >= %s and starts_at < %s
              and replay_id is null and source is not null and status = 'SCHEDULED'
            order by starts_at, event_session_id
            """,
            (event_venue_id, since, until),
        )
        return await cur.fetchall()


def main() -> int:
    from prediction.baseball_schedule import collect_baseball

    api_key = os.getenv("KOPIS_API_KEY", "").strip()
    if not api_key:
        log.error("KOPIS_API_KEY가 없어 공연 일정을 수집하지 않습니다")
    try:
        with psycopg.connect(database_url(), autocommit=True) as conn:
            today = datetime.now(KOREA).date()
            is_complete = collect_baseball(conn, today)
            return 0 if api_key and collect_schedule(conn, api_key, today) and is_complete else 1
    except ScheduleError as error:
        log.error("%s", error)
    except (psycopg.Error, ValueError) as error:
        log.error("일정 수집 실패 %s", type(error).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
