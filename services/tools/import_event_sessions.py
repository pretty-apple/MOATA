import csv
import sys
from datetime import datetime
from pathlib import Path

import psycopg

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parents[1]))

from core.config import database_url
from prediction.event_schedule import UPSERT

HEADER = [
    "key", "venue_external_id", "hall", "name", "kind", "starts_at",
    "expected_end_at", "status",
]
BALLPARK_SEATS = {"야구장": 23750, "올림픽주경기장": 18000}


def _parse_time(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("시간대가 필요합니다")
    return at


def import_sessions(conn: psycopg.Connection, path: Path) -> None:
    with path.open(encoding="utf-8-sig", newline="") as file, conn.transaction():
        reader = csv.reader(file, strict=True)
        venues = dict(
            conn.execute(
                "select external_id, event_venue_id from event_venue_sources"
                " where source = 'FILE'"
            ).fetchall()
        )
        seen = set()
        try:
            if next(reader, None) != HEADER:
                raise ValueError("열 이름이 잘못됐습니다")
            for row in reader:
                if len(row) != len(HEADER):
                    raise ValueError("열 개수가 다릅니다")
                key, external_id, hall, name, kind, start, end, status = map(
                    str.strip, row
                )
                if not key or not name or key in seen:
                    raise ValueError("키나 이름이 비었거나 키가 중복됐습니다")
                seen.add(key)
                if external_id not in venues:
                    raise ValueError(f"연결되지 않은 시설 {external_id}")
                starts_at = _parse_time(start)
                ends_at = _parse_time(end) if end else None
                if ends_at and ends_at <= starts_at:
                    raise ValueError("종료 시각이 시작 시각보다 늦어야 합니다")
                conn.execute(
                    UPSERT,
                    (venues[external_id], "FILE", key, name, kind, starts_at,
                     ends_at, BALLPARK_SEATS.get(hall) if kind == "BASEBALL" else None,
                     status, None, hall or None),
                )
        except psycopg.IntegrityError:
            raise ValueError(f"{reader.line_num}줄 종류나 상태가 잘못됐습니다") from None
        except (ValueError, csv.Error) as error:
            raise ValueError(f"{reader.line_num or 1}줄 {error}") from None


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("사용법: python tools/import_event_sessions.py <파일>")
    try:
        with psycopg.connect(database_url()) as connection:
            import_sessions(connection, Path(sys.argv[1]))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
