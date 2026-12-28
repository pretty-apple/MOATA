"""즐겨찾는 장소와 최근 이용 장소.

호출은 장소를 복사해 저장하므로, 여기서 고치거나 지워도 이미 한 호출과 이용 내역은
바뀌지 않는다.
"""

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from core.db import db
from core.http import ApiError, utc_z
from saved_places.schemas import FavoriteEdit, FavoriteIn

MAX_RECENT = 6
WHERE = "st_y(location::geometry) as lat, st_x(location::geometry) as lng"
FAVORITE = f"favorite_id as favorite_place_id, label, name, address, {WHERE}"


def _invalid_place() -> ApiError:
    return ApiError(400, "INVALID_PLACE", "장소를 선택해 주세요.")


def _not_found() -> ApiError:
    """없는 장소와 남의 장소는 답이 같다. 나누면 남의 장소가 있는지 드러난다."""
    return ApiError(404, "PLACE_NOT_FOUND", "장소를 찾을 수 없습니다.")


async def _fetch(conn: AsyncConnection, query: str, *values) -> list[dict]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query, values)
        return await cur.fetchall()


async def list_favorites(member_id: str) -> dict:
    """집, 회사, 학교, 기타 순서. 같은 종류는 먼저 등록한 것부터."""
    async with db.connection() as conn:
        items = await _fetch(
            conn,
            f"select {FAVORITE} from favorites where member_id = %s order by"
            " array_position(array['HOME', 'WORK', 'SCHOOL', 'ETC'], label),"
            " created_at, favorite_id",
            member_id,
        )
    return {"items": items}


async def create_favorite(member_id: str, body: FavoriteIn) -> dict:
    if not body.name or not body.address or body.lat is None or body.lng is None:
        raise _invalid_place()
    async with db.connection() as conn:
        created = await _fetch(
            conn,
            "insert into favorites (member_id, label, name, address, location) values"
            " (%s, %s, %s, %s, st_setsrid(st_makepoint(%s, %s), 4326)::geography)"
            f" returning {FAVORITE}",
            member_id,
            body.label,
            body.name,
            body.address,
            body.lng,
            body.lat,
        )
    return created[0]


async def update_favorite(member_id: str, place_id: str, body: FavoriteEdit) -> dict:
    changes = body.model_dump(exclude_unset=True)
    if any(value is None or value == "" for value in changes.values()):
        raise _invalid_place()
    if ("lat" in changes) != ("lng" in changes):  # 하나만 바꾸면 엉뚱한 곳이 된다
        raise _invalid_place()
    async with db.connection() as conn:
        updated = await _fetch(
            conn,
            "update favorites set label = coalesce(%s, label), name = coalesce(%s,"
            " name), address = coalesce(%s, address), location ="
            " coalesce(st_setsrid(st_makepoint(%s, %s), 4326)::geography, location),"
            " updated_at = now() where favorite_id = %s and member_id = %s returning"
            f" {FAVORITE}",
            body.label,
            body.name,
            body.address,
            body.lng,
            body.lat,
            place_id,
            member_id,
        )
    if not updated:
        raise _not_found()
    return updated[0]


async def delete_favorite(member_id: str, place_id: str) -> dict:
    async with db.connection() as conn:
        deleted = await _fetch(
            conn,
            "delete from favorites where favorite_id = %s and member_id = %s returning"
            " favorite_id as favorite_place_id",
            place_id,
            member_id,
        )
    if not deleted:
        raise _not_found()
    return deleted[0]


async def list_recent(member_id: str) -> dict:
    async with db.connection() as conn:
        items = await _fetch(
            conn,
            f"select recent_place_id, name, address, {WHERE}, last_used_at from"
            " recent_places where member_id = %s order by last_used_at desc,"
            " recent_place_id limit %s",
            member_id,
            MAX_RECENT,
        )
    return {
        "items": [{**i, "last_used_at": utc_z(i["last_used_at"])} for i in items]
    }


async def delete_recent(member_id: str, place_id: str) -> dict:
    async with db.connection() as conn:
        deleted = await _fetch(
            conn,
            "delete from recent_places where recent_place_id = %s and member_id = %s"
            " returning recent_place_id",
            place_id,
            member_id,
        )
    if not deleted:
        raise _not_found()
    return deleted[0]


async def remember_trip(conn: AsyncConnection, trip_id: str) -> None:
    """끝난 운행의 출발지와 목적지를 탄 사람마다 최근 장소로 남긴다.

    운행을 끝내는 트랜잭션 안에서 부른다. 이미 있는 장소는 이용한 때만 새로 적으므로
    중복이 생기지 않고, 지웠던 장소는 다시 나타난다. 승객마다 자기 목적지만 남긴다.
    """
    await conn.execute(
        """insert into recent_places (member_id, name, address, location, last_used_at)
        select distinct on (m.member_id, p.name, p.address)
               m.member_id, p.name, p.address, p.location, p.used_at
        from trips t join trip_parties y using (trip_id)
        join trip_passengers r using (trip_party_id)
        join party_members m using (participant_id)
        join calls c on c.call_id = y.call_id
        cross join lateral (values
          (c.origin_name, c.origin_address, c.origin, t.started_at),
          (m.dropoff_name, m.dropoff_address, m.dropoff, t.ended_at)
        ) p (name, address, location, used_at)
        where t.trip_id = %s and r.status = 'ALIGHTED' and m.member_id is not null
          and num_nulls(p.name, p.location, p.used_at) = 0
        order by m.member_id, p.name, p.address, p.used_at desc
        on conflict (member_id, name, address) do update
          set location = excluded.location,
              last_used_at = greatest(recent_places.last_used_at,
                                      excluded.last_used_at)""",
        (trip_id,),
    )
