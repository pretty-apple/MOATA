"""J17을 실제 DB에 옮겨 놓는 시험용 도구. ID는 A↔B 예시(C-1042, P2, B-3, V1)를 그대로 쓴다.

시험 DB에서만 clock_timestamp()를 가려 시각을 고정한다. 운영 SQL은 그대로 두고 마감 정각을 재현할 수 있다.
"""
import copy
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

J17 = json.loads((Path(__file__).parent / "data/dispatch_j17.json").read_text())
POINT = "SRID=4326;POINT(127.0731 37.5154)"
ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
DROPOFFS = {"P1": ("문정역", "서울 송파구 문정동 100-1", 127.1144, 37.4952), "P2": ("세곡동 집", "서울 강남구 세곡동 20", 127.1325, 37.4859),
            "P3": ("서초 회사", "서울 서초구 서초동 300-7", 127.141, 37.482)}

FAKE_CLOCK = """
    create schema fake;
    create table fake.clock (at timestamptz);
    insert into fake.clock values (null);
    create function fake.clock_timestamp() returns timestamptz language sql volatile
      as $$ select coalesce((select at from fake.clock), pg_catalog.clock_timestamp()) $$;
"""


def install_clock(conn):
    conn.execute(FAKE_CLOCK)
    conn.execute(f"alter database {conn.info.dbname} set search_path = fake, pg_catalog, public")


class World:
    """conn은 결과를 세는 별도 연결이다. shift만큼 J17의 모든 시각을 옮긴다."""

    def __init__(self, conn, shift=timedelta(0)):
        self.conn, self.shift, self.suffix = conn, shift, ""
        self.j = self.move(J17)

    def move(self, value):
        text = ISO.sub(lambda m: (datetime.fromisoformat(m[0]) + self.shift).strftime("%Y-%m-%dT%H:%M:%SZ"), json.dumps(value, ensure_ascii=False))
        return json.loads(text)

    def at(self, clock):
        return datetime.fromisoformat(f"2026-12-24T{clock}+00:00") + self.shift

    def z(self, clock):
        return self.at(clock).strftime("%Y-%m-%dT%H:%M:%SZ")

    def set(self, clock):
        self.sql("update fake.clock set at = %s", self.at(clock))

    def sql(self, query, *args):
        cur = self.conn.execute(query, args)
        return cur.fetchall() if cur.description else None

    def one(self, query, *args):
        return self.sql(query, *args)[0][0]

    def add(self, table, **columns):
        names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
        return self.one(f"insert into {table} ({names}) values ({marks}) returning *", *columns.values())

    def build(self):
        self.add("event_venues", event_venue_id="VENUE-1", name="잠실종합운동장")
        self.add("fare_policies", policy_id="FARE-12", policy_name="서울", version=12, region="서울", valid_from=self.at("00:00:00"),
                 eligibility="{}", fare_rule="{}")
        self.zone("B", "POINT-01", "B-3")
        self.zone("A", "POINT-02", "A-2")
        for call, party in zip(self.j["request"]["calls"], self.j["request"]["party_snapshots"]):
            self.call(call["call_id"], party["party_id"], call["requested_at"], call["wait_limit_at"],
                      [(p["participant_id"], p["invite_seq"]) for p in party["participants"]])
        self.driver("V1", zone="B", phase="WAITING", arrived="13:00:00")
        return self

    def another(self, suffix, bay="B-3", pickup=None, members=None, calls=None):
        """같은 내용의 다른 작업. ID 끝에 suffix를 붙인다. members로 같은 회원을, calls로 앞 작업의 같은 호출을 쓸 수 있다."""
        w = copy.copy(self)
        w.suffix = suffix
        text = re.sub(r'"(J17|K7|K8|R7|R8|Q7|P\d|C-\d+|PA-\d)"', lambda m: f'"{m[1]}{suffix}"', json.dumps(self.move(J17), ensure_ascii=False))
        if calls:
            text = re.sub(rf'"((?:P\d|C-\d+|PA-\d)){suffix}"', r'"\1"', text)
        w.j = json.loads(text.replace('"B-3"', f'"{bay}"'))
        w.call_suffix = "" if calls else suffix
        if not self.count("bays", "bay_id = %s", bay):
            self.add("bays", bay_id=bay, zone_id="B", bay_no=bay.split("-", 1)[1], status="OPEN")
        if not calls:
            for call, party in zip(w.j["request"]["calls"], w.j["request"]["party_snapshots"]):
                w.call(call["call_id"], party["party_id"], call["requested_at"], call["wait_limit_at"],
                       [(p["participant_id"], p["invite_seq"]) for p in party["participants"]], members=members)
        return w

    def pid(self):
        return self.one("select proposal_id from dispatch_context where job_id = %s", self.j["request"]["job_id"])

    def zone(self, zone, point, bay, stop_seconds=60, lead=0):
        self.add("zones", zone_id=zone, event_venue_id="VENUE-1", name=f"{zone}구역", location=POINT, status="OPEN")
        self.add("entrances", entrance_id=f"ENT-{zone}", zone_id=zone, name="동문")
        self.add("bays", bay_id=bay, zone_id=zone, bay_no=bay.split("-", 1)[1], status="OPEN")
        self.add("dispatch_pickup_policy", zone_id=zone, pickup_point_id=point, stop_seconds=stop_seconds, cutoff_lead_seconds=lead, revision=1)

    def member(self, participant):
        return f"M-{participant}"

    def person(self, participant, party, seq, member=None):
        n = self.one("select count(*) from members where phone like '0106%%'") + 1
        if not member:
            member = self.add("members", member_id=self.member(participant), phone=f"0106{n:07}", name="김윤서", gender="FEMALE",
                              birth_date="2001-03-15", phone_verified=True)
        invited = {"invite_channel": "LINK", "invite_expires_at": self.at("23:00:00")} if seq else {}
        name, address, lng, lat = DROPOFFS[participant[:2]]
        self.add("party_members", participant_id=participant, party_id=party, member_id=member, role="MEMBER" if seq else "REPRESENTATIVE",
                 invite_status="ACCEPTED", invite_seq=seq, pool_consent_at=self.at("13:03:00"), dropoff=f"SRID=4326;POINT({lng} {lat})",
                 dropoff_name=name, dropoff_address=address, **invited)

    def call(self, call, party, requested, wait_limit, people, mode="EXTERNAL_POOL", members=None):
        self.add("parties", party_id=party, party_status="ACTIVE", mode=mode)
        for participant, seq in people:
            self.person(participant, party, seq, (members or {}).get(participant))
        self.add("calls", call_id=call, party_id=party, policy_id="FARE-12", origin=POINT, origin_name="잠실종합운동장", mode=mode,
                 requested_at=requested, wait_limit_at=wait_limit, payment_type="CARD", request_key=call)
        self.add("call_conditions", call_id=call, ready_at=requested, headcount=len(people), taxi_type="MEDIUM", gender_rule="SAME_GENDER",
                 max_size=3, walk_limit=8, wait_limit=15, detour_limit=10)

    def driver(self, vehicle, zone=None, phase="NEARBY", arrived=None, seats=3, seen="13:04:00"):
        n = self.one("select count(*) from drivers where phone like '0105%%'") + 1
        driver, shift, plate = f"D-{vehicle}", f"S-{vehicle}", f"서울 배차 {vehicle}"  # 다른 시험의 번호판과 겹치지 않는 모양
        self.add("drivers", driver_id=driver, phone=f"0105{n:07}", name="김도현", password_hash="x", status="ACTIVE", approval_status="APPROVED")
        self.add("vehicles", vehicle_id=vehicle, driver_id=driver, plate_number=plate, taxi_type="MEDIUM", capacity=seats,
                 status="ACTIVE", registration_ref="r", model="쏘나타", color="파란색")
        application = self.add("applications", driver_id=driver, vehicle_id=vehicle, type="SIGNUP", status="APPROVED", request_data="{}")
        self.add("registrations", registration_id=f"REG-{vehicle}", vehicle_id=vehicle, application_id=application, plate=plate,
                 taxi_type="MEDIUM", capacity=seats, valid_from=self.at("00:00:00"))
        self.add("shifts", shift_id=shift, driver_id=driver, vehicle_id=vehicle, registration_id=f"REG-{vehicle}", online_at=self.at("12:00:00"))
        self.add("dispatch_presence", shift_id=shift, recorded_at=self.at(seen), seq=1, received_at=self.at(seen), position=POINT,
                 zone_id=zone, phase=phase, arrived_at=arrived and self.at(arrived))
        return driver

    def seen(self, vehicle, clock):
        self.sql("update dispatch_presence set recorded_at = %s, received_at = %s, seq = seq + 1 where shift_id = %s",
                 self.at(clock), self.at(clock), f"S-{vehicle}")

    def supply(self, etas=None, cost="MAP-2"):
        """C의 응답. etas = {(차량, 구역): 도착 시각 또는 'TIMEOUT'·'NO_ROUTE'}"""
        rows = {}
        for (vehicle, zone), eta in (etas or {}).items():
            recorded, seq = self.sql("select recorded_at, seq from dispatch_presence where shift_id = %s", f"S-{vehicle}")[0]
            ok = eta[0].isdigit()
            rows[f"S-{vehicle}", zone] = {"status": "OK" if ok else eta, "eta": self.at(eta) if ok else None, "recorded_at": recorded, "seq": seq,
                                          "computed_at": recorded}
        return {"route_cost_version": cost, "etas": rows}

    def quote(self, **changes):
        return {**copy.deepcopy(self.j["quote"]), **changes}

    def count(self, table, where="true", *args):
        return self.one(f"select count(*) from {table} where {where}", *args)

    def events(self, type=None):
        return self.sql("select event_type, entity_kind, entity_key, state_version, payload from outbox"
                        " where %s::text is null or event_type = %s order by outbox_id", type, type)

    def statuses(self):
        return dict(self.sql("select call_id, status from calls order by call_id"))
