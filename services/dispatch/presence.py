"""기사 GPS 보고: 검증 → DB 조건부 저장 → 커밋 뒤 캐시. 대기 우선권 해제.

위치 하나로 대기 순번이나 운행 도착을 만들지 않는다. 좌표는 로그에 남기지 않는다.
"""
import logging
import sys
from datetime import datetime, timedelta, timezone

from psycopg import AsyncConnection, Error

from dispatch import repository as repo
from dispatch import via
from dispatch.eta import _is_time

log = logging.getLogger("uvicorn.error")

SEQ_LIMIT = 2**63
CACHE_SECONDS = 60
UNBOUNDED = sys.float_info.max  # 무한대와 float에 담지 못하는 큰 정수를 거르는 상한
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# 순번과 시각은 자릿수를 맞춘 문자열로 비교한다. Lua 수는 큰 순번을 구분하지 못한다
_CACHE = """
local old = redis.call('HMGET', KEYS[1], 'seq', 'at')
if old[1] and not (ARGV[1] > old[1] and ARGV[2] >= old[2]) then return 0 end
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'seq', ARGV[1], 'at', ARGV[2], 'accuracy_meters', ARGV[3], 'heading_degrees', ARGV[4], 'speed_mps', ARGV[5])
redis.call('EXPIRE', KEYS[1], ARGV[6])
return 1
"""


def _is_number(value, low: float, high: float) -> bool:
    return type(value) in (int, float) and low <= value <= high  # NaN은 어느 비교도 통과하지 못한다


def parse_report(data) -> dict | None:
    """driver.location.report의 data. 아는 칸만 가져오고, 하나라도 잘못이면 None."""
    if not isinstance(data, dict):
        return None
    seq, heading, speed = data.get("seq"), data.get("heading_degrees"), data.get("speed_mps")
    if not (type(seq) is int and 0 <= seq < SEQ_LIMIT
            and _is_number(data.get("lat"), -90, 90) and _is_number(data.get("lng"), -180, 180)
            and _is_number(data.get("accuracy_meters"), 0, UNBOUNDED)
            and (speed is None or _is_number(speed, 0, UNBOUNDED))
            and (heading is None or (type(heading) is int and 0 <= heading <= 360))
            and isinstance(data.get("recorded_at"), str) and _is_time(data["recorded_at"])):
        return None
    try:
        recorded_at = datetime.fromisoformat(data["recorded_at"])
    except ValueError:
        return None
    return {"seq": seq, "recorded_at": recorded_at, "lat": data["lat"], "lng": data["lng"],
            "accuracy_meters": data["accuracy_meters"], "heading_degrees": heading, "speed_mps": speed}


async def open_shift_id(conn: AsyncConnection, driver_id: str) -> str | None:
    found = await repo.row(conn, "select shift_id from shifts where driver_id = %s and offline_at is null", driver_id)
    return found and found["shift_id"]


async def record_location(conn: AsyncConnection, shift_id: str, sample: dict, *, driver_id: str, session_id: str,
                          verified_zone_id: str | None = None) -> bool:
    """행을 잠근 뒤 세션·기사·근무·차량을 다시 본다. 순번이 늘고 측정 시각이 거꾸로 가지 않을 때만 저장한다.

    verified_zone_id는 서버가 그 지점의 대기·진입을 확인했을 때만 준다. 같은 지점의 기존 우선권만 유지한다.
    """
    async with conn.transaction():
        driver = await repo.row(conn, "select status, approval_status from drivers where driver_id = %s for update", driver_id)
        if not driver or (driver["status"], driver["approval_status"]) != ("ACTIVE", "APPROVED"):
            return False
        shift = await repo.row(
            conn, "select vehicle_id, registration_id, online_at from shifts where shift_id = %s and driver_id = %s"
            " and offline_at is null and duty_status in ('ONLINE', 'ASSIGNED', 'ON_TRIP') for update", shift_id, driver_id)
        if not shift:
            return False
        vehicle = await repo.row(conn, "select plate_number, taxi_type from vehicles where vehicle_id = %s"
                                       " and status = 'ACTIVE' for update", shift["vehicle_id"])
        registration = await repo.row(conn, "select plate, taxi_type, valid_from, valid_to from registrations r where registration_id = %s"
                                            " and exists (select 1 from applications a where a.application_id = r.application_id and a.driver_id = %s)"
                                            " for update", shift["registration_id"], driver_id)
        # 다른 잠금을 다 잡은 뒤에 읽는다. 기다리는 동안 철회된 세션은 여기서 걸리고, 읽은 뒤의 철회는 이 거래를 기다린다
        session = await repo.row(conn, "select expires_at from sessions where session_id = %s and driver_id = %s"
                                       " and revoked_at is null for share", session_id, driver_id)
        now = await repo.clock(conn)
        if not (session and session["expires_at"] > now and vehicle and registration and (vehicle["plate_number"], vehicle["taxi_type"]) == (registration["plate"], registration["taxi_type"])
                and registration["valid_from"] <= now and (registration["valid_to"] is None or now < registration["valid_to"])
                and shift["online_at"] <= sample["recorded_at"] <= now):
            return False
        keep = "dispatch_presence.zone_id = %(zone)s"
        return (await conn.execute(
            "insert into dispatch_presence (shift_id, recorded_at, seq, received_at, position, phase)"
            " values (%(shift)s, %(at)s, %(seq)s, %(now)s, st_setsrid(st_makepoint(%(lng)s, %(lat)s), 4326)::geography, 'NEARBY')"
            " on conflict (shift_id) do update set recorded_at = excluded.recorded_at, seq = excluded.seq,"
            " received_at = excluded.received_at, position = excluded.position,"
            f" phase = case when {keep} then dispatch_presence.phase else 'NEARBY' end,"
            f" zone_id = case when {keep} then dispatch_presence.zone_id end,"
            f" arrived_at = case when {keep} then dispatch_presence.arrived_at end"
            " where excluded.seq > dispatch_presence.seq and excluded.recorded_at >= dispatch_presence.recorded_at",
            {"shift": shift_id, "at": sample["recorded_at"], "seq": sample["seq"], "now": now,
             "lat": sample["lat"], "lng": sample["lng"], "zone": verified_zone_id})).rowcount == 1


async def clear_presence(conn: AsyncConnection, shift_id: str, cutoff: datetime) -> bool:
    """운행 종료·취소 때 cutoff까지의 측정으로 얻은 우선권만 푼다. 순번·시각·위치는 남긴다."""
    return await repo.change(
        conn, "update dispatch_presence set phase = 'NEARBY', zone_id = null, arrived_at = null where shift_id = %s"
        " and recorded_at <= %s and (phase <> 'NEARBY' or zone_id is not null)", shift_id, cutoff) == 1


def cache_key(shift_id: str) -> str:
    return f"presence:{shift_id}"


def _ordered(seq: int, recorded_at: datetime) -> tuple[str, str]:
    return f"{seq:019d}", f"{(recorded_at - EPOCH) // timedelta(microseconds=1):020d}"


async def cache_location(client, shift_id: str, sample: dict) -> bool:
    extra = ["" if sample[k] is None else repr(sample[k]) for k in ("accuracy_meters", "heading_degrees", "speed_mps")]
    return await client.eval(_CACHE, 1, cache_key(shift_id), *_ordered(sample["seq"], sample["recorded_at"]), *extra, CACHE_SECONDS) == 1


def _cached(found: dict, key: str, kind: type, high: float):
    """캐시의 값 하나. 비었거나 형식·범위가 다르면 None."""
    try:
        value = kind(found[key])
    except (KeyError, ValueError):
        return None
    return value if 0 <= value <= high else None


async def read_cached(client, shift_id: str, seq: int, recorded_at: datetime) -> dict | None:
    """DB의 순번·시각과 같은 측정의 부가값만 준다. 없거나 다르거나 읽지 못하면 모르는 것이다."""
    try:
        found = await client.hgetall(cache_key(shift_id))
        if not found or (found["seq"], found["at"]) != _ordered(seq, recorded_at):
            return None
        return {"accuracy_meters": _cached(found, "accuracy_meters", float, UNBOUNDED),
                "heading_degrees": _cached(found, "heading_degrees", int, 360),
                "speed_mps": _cached(found, "speed_mps", float, UNBOUNDED)}
    except Exception as e:  # 캐시는 없어도 되는 값이다
        log.warning("위치 캐시를 읽지 못함: %s", type(e).__name__)
        return None


async def receive(pool, client, data, *, driver_id: str, session_id: str, shift_id: str) -> bool:
    """보고 한 건. 저장이 커밋된 뒤에만 캐시에 쓴다. 저장하지 않았으면 False."""
    sample = parse_report(data)
    if not sample:
        return False
    async with pool.connection() as conn:
        is_saved = await record_location(conn, shift_id, sample, driver_id=driver_id, session_id=session_id)
        if is_saved:
            # 근무 행을 쥔 채 운행을 참조하면 출발·종료 처리와 교착되므로 위치를 커밋한 뒤 따로 남긴다
            try:
                await via.note_passed(conn, shift_id, sample)
            except Error as e:  # 다음 위치나 기사의 확인으로 다시 남길 수 있다
                log.warning("경유지 통과를 남기지 못함: %s", type(e).__name__)
    if is_saved:
        try:
            await cache_location(client, shift_id, sample)
        except Exception as e:
            log.warning("위치를 캐시에 쓰지 못함: %s", type(e).__name__)
    return is_saved
