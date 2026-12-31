"""SUMO is the taxi GPS source. Only the normal MOATA transactions advance a ride."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import math
import os
import time

from psycopg.errors import DeadlockDetected, SerializationFailure

from core.db import db
from core.http import utc_z
from core.redis import LOCATIONS, r
from dispatch import presence, repository as repo
from sumo_link.settlement import settle
from sumo_link.plan import forecast, read_traffic
from sumo_link.seed import DRIVER, TEAM, SOLO, BAY, PICKUP, ORIGINS, check_local
from sumo_link.simulation import ROOT, World

log = logging.getLogger("uvicorn.error")
room = None


class Link:
    def __init__(self, world):
        self.world = world
        self.plan = forecast()
        self.seen = {}
        self.session = self.last_fix = None
        self.fix_conflicts = 0
        self.published = 0
        self.shift = None
        self.started = self.arrived = self.finished = None
        self.trip = None
        self.calls = []
        self.offer = False
        self.fares = None
        self.payload = world.snapshot()
        self.traffic_at = self.error = None
        self.last_post = self.credit = 0
        self.rate = max(1, min(120, int(os.getenv("SUMO_RATE", "32"))))
        self.size = int(os.getenv("SUMO_PARTY_SIZE", "2"))

    def online(self, who):
        return time.monotonic() - self.seen.get(who, -100) < 6

    def fix_id(self):
        return self.session, self.shift, self.payload["lat"], self.payload["lng"]

    def driver(self):
        # 마지막 위치 저장이 끝난 뒤에야 앱의 도착·하차 버튼을 활성화한다.
        return {**{k: self.payload[k] for k in ("lat", "lng", "heading", "meters", "leg")},
                "stopped": self.payload["stopped"] and self.last_fix == self.fix_id(),
                "eta": round(self.world.routes["lake", "east"].seconds * 1.6 * self.world.left / max(1, self.world.routes["lake", "east"].meters)),
                "traffic": self.traffic_at, "error": self.error, "ready": self.near(),
                "guided": self.world.leg >= 0, "time": self.world.time}

    def walking(self, who):
        # 동문 300 m 전 호출 시점에 두 일행이 걷기 시작한다. 정차 뒤에도 걸어오는 시간을 둔다.
        if self.world.leg > 0:
            return 1.0
        if self.arrived:
            return min(1.0, (0.8 + (time.monotonic() - self.arrived) / 12) if who == TEAM else 1.0)
        if self.near():
            return min(1.0, (1 - self.world.left / 300) * (0.8 if who == TEAM else 2))
        return 0.0

    def walker(self, who):
        walked = self.walking(who)
        return {k: round(ORIGINS[who][k] * (1-walked) + PICKUP[k] * walked, 7) for k in ("lat", "lng")}

    def nearby(self, who):
        point = self.walker(who)
        return math.hypot((self.payload["lat"]-point["lat"])*111000,
                          (self.payload["lng"]-point["lng"])*88500) <= 35

    def near(self):
        return self.world.leg == 0 and self.world.left <= 300

    def guide(self):
        if self.world.leg < 0:
            self.world.distribute(self.plan["order"])
            self.world.guide()
            self.started = time.monotonic()
            self.payload = self.world.snapshot()

    async def observe(self):
        async with db.connection() as conn:
            self.shift = await presence.open_shift_id(conn, DRIVER)
            if not self.shift:
                return
            self.calls = await repo.rows(conn, """
                select distinct c.call_id, m.member_id, c.status, c.active_proposal_id
                from calls c join party_members m using (party_id)
                join shifts s on s.shift_id=%s
                where m.member_id in (%s,%s) and c.requested_at >= s.online_at
                order by c.call_id""", self.shift, SOLO, TEAM)
            self.offer = bool(await repo.row(conn, """
                select 1 from driver_requests where shift_id=%s and closed_at is null and decision is null
                and expires_at > clock_timestamp() limit 1""", self.shift))
            self.trip = await repo.row(conn, """
                select t.trip_id, t.status, t.boarding_deadline_at, t.started_at,
                    (select count(*) from trip_stops s where s.trip_id=t.trip_id and s.kind='DROPOFF' and s.meter_total is not null) as dropoffs,
                    (select count(*) from trip_passengers p join trip_parties a using (trip_party_id)
                        where a.trip_id=t.trip_id and p.status='BOARDED') as boarded
                from trips t join reservations b on b.proposal_id=t.final_proposal_id
                where t.shift_id=%s and b.bay_id=%s and t.status in ('ASSIGNED','IN_PROGRESS','COMPLETED')
                order by t.assigned_at desc limit 1""", self.shift, BAY)

        if self.trip and self.trip["status"] == "COMPLETED" and self.fares is None:
            try:
                self.fares = await settle(self.trip["trip_id"])
            except Exception:
                self.fares = {"error": "테스트 카드 승인 내역을 확인하세요."}
                log.exception("연습 카드 승인 실패")

    async def publish(self):
        # 정지 중 순번을 계속 바꾸면 경로 계산 후 재검증할 때 배차 후보가 사라진다.
        fix = self.fix_id()
        # 하차·운행 종료 트랜잭션과 같은 근무 행을 다시 잠그지 않는다.
        parked = self.payload["stopped"] and self.payload["leg"] > 0
        if self.last_fix == fix and (parked or time.monotonic() - self.published < 10):
            return
        # 기존 위치 검증(세션·근무·차량·순번), 저장, Redis 구독 경로를 그대로 거친다.
        now = datetime.now(timezone.utc)
        data = dict(lat=self.payload["lat"], lng=self.payload["lng"], heading_degrees=self.payload["heading"] % 360,
                    accuracy_meters=3, seq=int(now.timestamp()*1000), recorded_at=utc_z(now))
        try:
            saved = await presence.receive(db, r, data, driver_id=DRIVER, session_id=self.session, shift_id=self.shift)
        except (DeadlockDetected, SerializationFailure):
            # 롤백된 위치만 다음 틱에 다시 보낸다. 운행이나 정산 요청을 재실행하지 않는다.
            self.fix_conflicts += 1
            if self.fix_conflicts >= 3:
                raise
            log.warning("근무 상태 갱신과 겹친 차량 위치를 다음 회차에 다시 전송합니다.")
            return
        self.fix_conflicts = 0
        if saved:
            self.published = time.monotonic()
            self.last_fix = fix
            await r.publish(LOCATIONS, json.dumps(dict(shift_id=self.shift, seq=data["seq"], recorded_at=data["recorded_at"])))

    def advance(self, dt):
        w, trip = self.world, self.trip
        if w.leg < 0 or not self.shift:
            return
        if trip and trip["status"] == "COMPLETED":
            self.finished = self.finished or time.monotonic()
            # 주행 결과는 배경 택시가 출발할 때까지 관찰한다.
            if len(w.picked) < 30 and w.time < 4800:
                w.step(12)
            return
        if not self.online(DRIVER):
            return
        if w.stopped:
            if w.leg == 0:
                self.arrived = self.arrived or time.monotonic()
            if not trip or trip["status"] != "IN_PROGRESS" or w.leg == 2:
                return
            if w.leg == 1 and not trip["dropoffs"]:
                return
            w.resume()
        self.credit += min(dt, 0.5) * self.rate
        steps = int(self.credit)
        self.credit -= steps
        while steps > 0 and not w.stopped:
            if self.near() and not trip:
                break
            amount = min(steps, 1 if w.leg == 0 and w.left < 600 else 6)
            w.step(amount)
            steps -= amount

    async def run(self):
        previous = 0
        while True:
            await asyncio.sleep(0.22)
            now = time.monotonic()
            try:
                if self.session:
                    if now - self.last_post > 0.75:
                        await self.observe()
                        if self.shift and self.online(DRIVER) and not (self.trip and self.trip["status"] == "COMPLETED"):
                            await self.publish()
                        self.last_post = now
                    self.advance(now-previous)
                    self.payload = self.world.snapshot()
            except Exception:
                self.error = "SUMO 연결을 확인하세요."
                log.exception("SUMO 위치 갱신 실패")
                return
            previous = now

    async def traffic(self):
        key = os.getenv("ITS_API_KEY")
        while key:
            speeds, received = await read_traffic(key)
            if not self.started:
                self.world.plan(speeds)
            else:
                # 안내 중에는 경로와 정차 순서를 보존하고 도로의 제한 속도만 갱신한다.
                self.world.update_speeds(speeds)
            self.traffic_at = received if self.world.base else None
            await asyncio.sleep(300)


@asynccontextmanager
async def connect():
    global room
    check_local()
    world = World(ROOT / ".cache/jamsil-map/seoul.net.xml.gz")
    room = Link(world)
    tasks = [asyncio.create_task(room.run()), asyncio.create_task(room.traffic())]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        world.close()
        room = None
