import re
from collections.abc import Callable

from psycopg import AsyncConnection


CASE_PREFIX = {"INQUIRY": "Q", "REPORT": "S", "LOST": "L", "FOUND": "F"}


def case_no(kind: str, number: int) -> str:
    return f"{CASE_PREFIX[kind]}-{number:03d}"


def driver_no(keyword: str) -> str | None:
    found = re.fullmatch(r"(?:[Dd]-?)?0*([0-9]+)", keyword)
    return found and found[1]


def trip_no(keyword: str) -> str | None:
    found = re.fullmatch(r"(?:[Tt]-?)?0*([0-9]+)", keyword)
    return found and found[1]


async def read_page(conn: AsyncConnection, page: int, size: int, columns: str, source: str, values: list, order: str, view: Callable[[tuple], dict]) -> dict:
    total = (await (await conn.execute(f"select count(*) {source}", values)).fetchone())[0]
    cur = await conn.execute(f"select {columns} {source} order by {order} limit %s offset %s", [*values, size, (page - 1) * size])
    return {"items": [view(row) for row in await cur.fetchall()], "page": page, "size": size, "total_count": total}
