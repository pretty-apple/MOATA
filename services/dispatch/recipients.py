from psycopg import AsyncConnection

from dispatch import repository as repo


async def location_messages(conn: AsyncConnection, shift_id: str, seq: int, eta_seconds: int | None = None) -> list[tuple[str, dict]]:
    """보낼 때마다 다시 부른다. (member_id, driver.location.updated의 data) 목록."""
    async with conn.transaction():
        await conn.execute("set transaction isolation level repeatable read, read only")
        found = await repo.rows(
            conn, "select distinct m.member_id, t.trip_id, l.seq, l.recorded_at, st_y(l.position::geometry) as lat,"
            " st_x(l.position::geometry) as lng"
            " from dispatch_presence l join shifts s using (shift_id) join trips t on t.shift_id = s.shift_id"
            " join trip_parties y on y.trip_id = t.trip_id join calls c on c.call_id = y.call_id"
            " join trip_passengers x on x.trip_party_id = y.trip_party_id"
            " join party_members m on m.participant_id = x.participant_id and m.party_id = c.party_id"
            " where l.shift_id = %s and l.seq = %s and s.offline_at is null and s.duty_status in ('ASSIGNED', 'ON_TRIP')"
            " and t.status in ('ASSIGNED', 'IN_PROGRESS') and y.left_at is null and c.status in ('CONFIRMED', 'BOARDED')"
            " and x.status not in ('ALIGHTED', 'NO_SHOW') and m.invite_status = 'ACCEPTED' and m.member_id is not null"
            " order by m.member_id", shift_id, seq)
    return [(f["member_id"], {"trip_id": f["trip_id"], "seq": f["seq"], "recorded_at": f["recorded_at"], "lat": f["lat"],
                              "lng": f["lng"], "heading_degrees": None, "eta_seconds": eta_seconds}) for f in found]


def next_step(versions: dict, seen: set, event: dict) -> str:
    """재접속 뒤 이벤트 하나를 apply, drop, refetch 중 무엇으로 다룰지 정하고 versions·seen을 갱신한다."""
    if event["event_id"] in seen:
        return "drop"
    key = event["scope"], event["scope_id"]
    last = versions.get(key)
    if last is None:
        return "refetch"
    if event["state_version"] <= last:
        return "drop"
    if event["state_version"] != last + 1:
        return "refetch"
    seen.add(event["event_id"])
    versions[key] = event["state_version"]
    return "apply"
