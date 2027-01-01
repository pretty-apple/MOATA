"""GPS 보고의 검증·저장·캐시와 대기 우선권 해제. 저장은 Postgres, 캐시는 Redis가 있어야 돈다."""
import asyncio
import os
import time
from contextlib import contextmanager
from datetime import timedelta

import psycopg
import pytest
from dispatch_world import World, install_clock
from test_dispatch_store import EMPTY

from dispatch import presence
from dispatch import repository as repo

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
needs_redis = pytest.mark.skipif(not os.getenv("REDIS_URL"), reason="Redis 없음")
REPORT = {"seq": 5, "recorded_at": "2026-12-24T13:04:01Z", "lat": 37.5154, "lng": 127.0731, "accuracy_meters": 8}


def report(**changes):
    return {**REPORT, **changes}


def test_parse_keeps_only_known_values():
    out = presence.parse_report(report(driver_id="D-다른", shift_id="S-다른", phase="WAITING", arrived_at="x"))
    assert set(out) == {"seq", "recorded_at", "lat", "lng", "accuracy_meters", "heading_degrees", "speed_mps"}
    assert out["heading_degrees"] is None and out["speed_mps"] is None and out["recorded_at"].utcoffset() == timedelta(0)


@pytest.mark.parametrize("changes", [
    {"seq": 0}, {"seq": 2**63 - 1}, {"heading_degrees": 0}, {"heading_degrees": 360}, {"speed_mps": 0},
    {"recorded_at": "2026-12-24T22:04:01.5+09:00"}])
def test_parse_accepts(changes):
    assert presence.parse_report(report(**changes))


@pytest.mark.parametrize("data", [
    None, [], {}, *[{k: v for k, v in REPORT.items() if k != missing} for missing in REPORT],
    *[report(**bad) for bad in (
        {"seq": -1}, {"seq": 2**63}, {"seq": True}, {"seq": 5.0}, {"seq": "5"}, {"recorded_at": 0},
        {"recorded_at": "2026-12-24T13:04:01"}, {"recorded_at": "2026-12-24X13:04:01Z"}, {"recorded_at": "2026-13-24T13:04:01Z"},
        {"lat": 90.1}, {"lat": float("nan")}, {"lng": False}, {"lng": "127"}, {"accuracy_meters": -1},
        {"accuracy_meters": float("inf")}, {"speed_mps": -0.1}, {"heading_degrees": 361}, {"heading_degrees": 1.5},
        {"heading_degrees": True}, {"lat": 10**400}, {"accuracy_meters": 10**400}, {"speed_mps": 10**400})]])
def test_parse_refuses(data):
    assert presence.parse_report(data) is None


@pytest.fixture(scope="module")
def dsn():
    from conftest import temp_db
    with temp_db() as url:
        with psycopg.connect(url, autocommit=True) as conn:
            install_clock(conn)
        yield url


@pytest.fixture
def w(dsn):
    """D-V1은 S-V1 근무 중이고 seq 1, 13:04:00 위치로 B구역에서 대기한다."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(EMPTY)
        world = World(conn).build()
        world.dsn = dsn
        world.set("13:04:02")
        world.add("sessions", session_id="SES-1", driver_id="D-V1", refresh_token_hash="h", expires_at="2099-01-01T00:00:00Z")
        yield world


def run(w, *steps):
    async def one(step):
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            async with conn.transaction():
                return await step(conn)

    async def main():
        return await asyncio.gather(*[one(s) for s in steps])
    results = asyncio.run(main())
    return results[0] if len(steps) == 1 else results


def record(seq=5, clock="13:04:01", driver="D-V1", session="SES-1", shift="S-V1", zone=None, **changes):
    async def step(conn):
        sample = presence.parse_report(report(seq=seq, recorded_at=f"2026-12-24T{clock}Z", **changes))
        return await presence.record_location(conn, shift, sample, driver_id=driver, session_id=session, verified_zone_id=zone)
    return step


def saved(w):
    return w.sql("select seq, recorded_at, received_at, st_y(position::geometry), st_x(position::geometry), zone_id, phase, arrived_at"
                 " from dispatch_presence where shift_id = 'S-V1'")[0]


@needs_db
def test_order_of_reports(w):
    assert run(w, record(5)) is True
    assert run(w, record(6)) is True  # 같은 측정 시각, 새 순번
    before = saved(w)
    w.set("13:04:05")
    for seq, clock in ((5, "13:04:03"), (6, "13:04:03"), (7, "13:04:00")):
        assert run(w, record(seq, clock)) is False
    assert saved(w) == before
    run(w, record(7), record(8))
    assert saved(w)[0] == 8


@needs_db
def test_stored_value(w):
    run(w, record(lat=37.5, lng=127.1))
    assert saved(w) == (5, w.at("13:04:01"), w.at("13:04:02"), pytest.approx(37.5), pytest.approx(127.1), None, "NEARBY", None)


@needs_db
def test_priority_stays_only_with_evidence_for_the_same_zone(w):
    run(w, record(5, zone="B"))
    assert saved(w)[5:] == ("B", "WAITING", w.at("13:00:00"))
    run(w, record(6, zone="A"))
    assert saved(w)[5:] == (None, "NEARBY", None)
    run(w, record(7, zone="A"))  # 근거만으로 새 대기 순번을 만들지 않는다
    assert saved(w)[5:] == (None, "NEARBY", None)


@needs_db
@pytest.mark.parametrize("clock, is_saved", [("11:59:59", False), ("13:04:02", True), ("13:04:03", False)])
def test_measured_within_the_shift_and_not_in_the_future(w, clock, is_saved):
    w.sql("delete from dispatch_presence")
    assert run(w, record(clock=clock)) is is_saved
    assert w.count("dispatch_presence") == int(is_saved)


@needs_db
@pytest.mark.parametrize("change", [
    "update sessions set revoked_at = now()", "update sessions set expires_at = '2026-12-24T13:04:02Z'",
    "update drivers set status = 'SUSPENDED'", "update drivers set approval_status = 'PENDING'",
    "update vehicles set status = 'INACTIVE'", "update vehicles set plate_number = '다른 번호'",
    "update registrations set valid_to = '2026-12-24T13:04:02Z'",
    "update shifts set duty_status = 'OFFLINE', offline_at = '2026-12-24T13:04:00Z'"])
def test_not_allowed(w, change):
    w.sql(change)
    before = saved(w)
    assert run(w, record()) is False and saved(w) == before


@needs_db
@pytest.mark.parametrize("duty", ["ONLINE", "ASSIGNED", "ON_TRIP"])
def test_on_duty_states(w, duty):
    w.sql("update shifts set duty_status = %s", duty)
    assert run(w, record()) is True


@needs_db
def test_other_driver_and_session(w):
    w.driver("V2")
    w.add("sessions", session_id="SES-2", driver_id="D-V2", refresh_token_hash="h2", expires_at="2099-01-01T00:00:00Z")
    before = saved(w)
    for step in (record(driver="D-V2", session="SES-2"), record(session="SES-2"), record(shift="S-V2")):
        assert run(w, step) is False
    assert saved(w) == before


@needs_db
@pytest.mark.parametrize("offset, is_cleared", [(-1, False), (0, True), (1, True)])
def test_clear_priority(w, offset, is_cleared):
    before = saved(w)
    cutoff = w.at("13:04:00") + timedelta(microseconds=offset)
    step = lambda conn: presence.clear_presence(conn, "S-V1", cutoff)  # noqa: E731
    assert run(w, step) is is_cleared
    assert saved(w) == (*before[:5], None, "NEARBY", None) if is_cleared else saved(w) == before
    assert run(w, step) is False


def sample(seq, clock="13:04:01", heading=90):
    return presence.parse_report(report(seq=seq, recorded_at=f"2026-12-24T{clock}Z", heading_degrees=heading, speed_mps=3.5))


def with_cache(work):
    import redis.asyncio as redis

    async def main():
        async with redis.from_url(os.environ["REDIS_URL"], decode_responses=True) as client:
            await client.delete(presence.cache_key("S-test"))
            try:
                return await work(client)
            finally:
                await client.delete(presence.cache_key("S-test"))
    return asyncio.run(main())


@needs_redis
def test_cache_keeps_the_latest_up_to_bigint():
    top = 2**63 - 1

    async def work(client):
        assert await presence.cache_location(client, "S-test", sample(top - 1))
        assert await presence.cache_location(client, "S-test", sample(top, heading=180))
        for old in (sample(top - 1), sample(top), sample(top, "13:04:02")):
            assert not await presence.cache_location(client, "S-test", old)
        at = sample(top)["recorded_at"]
        assert await presence.read_cached(client, "S-test", top, at) == {"accuracy_meters": 8, "heading_degrees": 180, "speed_mps": 3.5}
        assert await presence.read_cached(client, "S-test", top - 1, at) is None
        assert await presence.read_cached(client, "S-test", top, at + timedelta(seconds=1)) is None
        assert 0 < await client.ttl(presence.cache_key("S-test")) <= 60
    with_cache(work)


def test_cached_values_keep_their_type_and_bad_ones_are_unknown():
    at = sample(1)["recorded_at"]
    seq, stamp = presence._ordered(1, at)

    def read(**values):
        class Stored:
            async def hgetall(self, key):
                return {"seq": seq, "at": stamp, "accuracy_meters": "8", "heading_degrees": "90", "speed_mps": "3.5", **values}
        return asyncio.run(presence.read_cached(Stored(), "S-test", 1, at))

    for heading in (0, 90, 360):
        got = read(heading_degrees=str(heading))["heading_degrees"]
        assert got == heading and type(got) is int
    for bad in ("", "nan", "inf", "1.5", "361", "-1", "x"):
        assert read(heading_degrees=bad) == {"accuracy_meters": 8, "heading_degrees": None, "speed_mps": 3.5}
    for bad in ("nan", "inf", "-1", "x"):
        assert read(speed_mps=bad, accuracy_meters=bad) == {"accuracy_meters": None, "heading_degrees": 90, "speed_mps": None}


def test_broken_cache_is_unknown():
    class Broken:
        async def hgetall(self, key):
            raise ConnectionError("down")
    assert asyncio.run(presence.read_cached(Broken(), "S-test", 1, sample(1)["recorded_at"])) is None


@needs_db
@pytest.mark.parametrize("change", [
    "update sessions set revoked_at = clock_timestamp()", "update sessions set expires_at = '2026-12-24T13:04:02Z'"])
def test_session_closed_while_waiting_for_a_lock(w, change):
    """보고가 근무 잠금을 기다리는 동안 세션이 끝나면 저장하지 않는다."""
    async def main():
        async with await psycopg.AsyncConnection.connect(w.dsn) as holder, await psycopg.AsyncConnection.connect(w.dsn) as other:
            async with holder.transaction():
                await holder.execute("select 1 from shifts where shift_id = 'S-V1' for update")

                async def reporting():
                    async with other.transaction():
                        return await record()(other)
                task = asyncio.create_task(reporting())
                await asyncio.sleep(0.3)
                assert not task.done()
                await holder.execute(change)
            assert await task is False
    before = saved(w)
    asyncio.run(main())
    assert saved(w) == before


@needs_db
@needs_redis
def test_stream_saves_to_the_shift_bound_at_auth(w, monkeypatch):
    """인증 스트림에서 실제 DB·Redis까지. 근무 교체 뒤의 옛 연결과 철회된 세션은 저장하지 않는다."""
    import redis
    import redis.asyncio
    from fastapi.testclient import TestClient

    import realtime
    from core import auth
    from dispatch import shifts

    class Cache:
        async def eval(self, *args):
            async with redis.asyncio.from_url(os.environ["REDIS_URL"], decode_responses=True) as client:
                return await client.eval(*args)
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    monkeypatch.setattr(realtime, "db", Pool(w))
    monkeypatch.setattr(auth, "db", Pool(w))
    monkeypatch.setattr(realtime, "r", Cache())
    monkeypatch.setattr(realtime, "subscribed", True)
    store = redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    client = TestClient(realtime.app)
    hello = {"type": "auth", "data": {"access_token": auth.create_access_token("driver", "D-V1", "SES-1")[0]}}

    def send(ws, *seqs):
        for seq in seqs:
            ws.send_json({"type": "driver.location.report", "data": report(seq=seq)})
        ws.close()
        deadline = time.monotonic() + 5
        while realtime.streams and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not realtime.streams

    @contextmanager
    def connect():
        with client.websocket_connect("/api/v1/driver/stream") as ws:
            ws.send_json(hello)
            assert ws.receive_json()["type"] == "auth.ok"
            yield ws

    store.delete(presence.cache_key("S-V1"))
    with connect() as ws:
        send(ws, 5)
    assert saved(w)[0] == 5 and store.hget(presence.cache_key("S-V1"), "seq") == f"{5:019d}"

    with connect() as ws:
        run(w, lambda conn: shifts.end(conn, "D-V1", "S-V1"))
        new = run(w, lambda conn: shifts.start(conn, "D-V1"))["shift_id"]
        w.set("13:04:03")
        ws.send_json({"type": "driver.location.report", "data": report(seq=6, recorded_at="2026-12-24T13:04:03Z")})
        send(ws)
    assert w.count("dispatch_presence", "shift_id = %s", new) == 0 and saved(w)[0] == 5

    with connect() as ws:
        w.sql("update sessions set revoked_at = now()")
        ws.send_json({"type": "driver.location.report", "data": report(seq=7, recorded_at="2026-12-24T13:04:03Z")})
        send(ws)
    assert w.count("dispatch_presence", "shift_id = %s", new) == 0
    store.delete(presence.cache_key("S-V1"), presence.cache_key(new))


class Pool:
    def __init__(self, w):
        self.w = w

    def connection(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def go():
            async with await psycopg.AsyncConnection.connect(self.w.dsn) as conn:
                yield conn
        return go()


class Cache:
    def __init__(self, w, fails=False):
        self.w, self.fails, self.seen = w, fails, []

    async def eval(self, script, numkeys, key, *args):
        self.seen.append(saved(self.w)[0])  # 다른 연결에서 이미 보여야 한다
        if self.fails:
            raise ConnectionError("down")
        return 1


@needs_db
@pytest.mark.parametrize("fails", [False, True])
def test_receive_caches_only_after_commit(w, fails):
    cache = Cache(w, fails)
    context = {"driver_id": "D-V1", "session_id": "SES-1", "shift_id": "S-V1"}

    async def go(data):
        return await presence.receive(Pool(w), cache, data, **context)
    assert asyncio.run(go(report())) is True
    assert asyncio.run(go(report())) is False and asyncio.run(go({"seq": 9})) is False
    assert cache.seen == [5]


@needs_db
def test_only_a_saved_location_can_pass_a_waypoint(w, monkeypatch):
    seen = []

    async def note_passed(conn, shift_id, sample):
        seen.append((saved(w)[0], shift_id, sample["seq"]))  # 위치가 먼저 커밋돼 있어야 한다
    monkeypatch.setattr(presence.via, "note_passed", note_passed)

    async def go(data):
        return await presence.receive(Pool(w), Cache(w), data, driver_id="D-V1", session_id="SES-1", shift_id="S-V1")
    assert asyncio.run(go(report())) is True and asyncio.run(go(report())) is False
    assert seen == [(5, "S-V1", 5)]


@needs_db
def test_a_failed_waypoint_note_keeps_the_location(w, monkeypatch):
    async def note_passed(conn, shift_id, sample):
        raise psycopg.OperationalError("down")
    monkeypatch.setattr(presence.via, "note_passed", note_passed)
    cache = Cache(w)
    assert asyncio.run(presence.receive(Pool(w), cache, report(), driver_id="D-V1", session_id="SES-1", shift_id="S-V1")) is True
    assert cache.seen == [5]


@needs_db
def test_location_from_a_revoked_login_is_not_used(w):  # noqa: F811
    def recorded():
        return run(w, lambda conn: repo.load_driver(conn, "S-V1"))["recorded_at"]
    w.sql("update dispatch_presence set received_at = clock_timestamp() where shift_id = 'S-V1'")
    assert recorded() is not None
    w.sql("update sessions set revoked_at = clock_timestamp() where driver_id = 'D-V1'")
    assert recorded() is None
    w.set("13:04:10")  # 다시 로그인해 보낸 위치는 철회 뒤에 받은 것이다
    w.sql("update dispatch_presence set received_at = clock_timestamp() where shift_id = 'S-V1'")
    assert recorded() is not None


@needs_db
def test_shared_corporate_car(w):
    """법인차는 차량 줄의 기사가 교대 상대여도, 등록이 있는 기사의 위치를 받고 배차 후보로 본다."""
    w.driver("V2")
    w.sql("update vehicles set driver_id = 'D-V2' where vehicle_id = 'V1'")
    assert run(w, record()) is True
    same = {d["shift_id"]: d["is_same_driver"] for d in run(w, repo.load_drivers)}
    assert same["S-V1"] is True
    w.sql("update applications set driver_id = 'D-V2' where vehicle_id = 'V1'")
    assert run(w, record(6)) is False
    assert {d["shift_id"]: d["is_same_driver"] for d in run(w, repo.load_drivers)}["S-V1"] is False
