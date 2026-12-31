"""전용 로컬 DB에 시연 전 준비만 한다. 호출, 제안, 배차, 운행과 결제는 MOATA가 처리한다."""
import os
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from core.config import database_url
from core.passwords import hash_now

VENUE = "73fdf391-4245-4f6c-9204-e8fbb34ad6a2"
PHONE = "01000000803"


def ident(label):
    return str(uuid5(NAMESPACE_URL, "moata.local/sumo/" + label))


DRIVER, SOLO, TEAM, FRIEND = map(ident, ("driver", "solo", "team", "friend"))
EAST = ident("east")
BAY = ident("C2")
LAKE = dict(lat=37.510456, lng=127.100142)
PICKUP = dict(lat=37.515424, lng=127.077372)
ORIGINS = {
    SOLO: dict(name="실내체육관", address="잠실종합운동장 동문 앞", lat=37.515686, lng=127.076852),
    TEAM: dict(name="잠실야구장", address="동문으로 가는 길", lat=37.514753, lng=127.075461),
}
GOALS = {
    SOLO: dict(name="강남역", address="서울 강남구 강남대로", lat=37.497497, lng=127.02656),
    TEAM: dict(name="사당역", address="서울 동작구 동작대로", lat=37.476593, lng=126.982543),
}


def point(place):
    return f"SRID=4326;POINT({place['lng']} {place['lat']})"


def check_local():
    conf = conninfo_to_dict(database_url())
    if not (os.getenv("MOATA_SUMO") == "1" and conf.get("host") == "127.0.0.1"
            and conf.get("port") == "15541" and conf.get("dbname") == "moata_sumo"
            and os.getenv("REDIS_URL") == "redis://127.0.0.1:16541/0"
            and os.getenv("FAKE_PG") == "1" and os.getenv("DISPATCH_POOL_VENUE_ID") == VENUE):
        raise RuntimeError("SUMO 연동은 격리된 로컬 PostGIS와 Redis, 테스트 결제에서만 가능합니다.")


def seed():
    check_local()
    password = hash_now(os.environ["SUMO_LOGIN_PASSWORD"])
    now = datetime.now(timezone.utc)
    with psycopg.connect(database_url()) as conn:
        def add(table, **values):
            from psycopg import sql
            conn.execute(sql.SQL("insert into {} ({}) values ({}) on conflict do nothing").format(
                sql.Identifier(table), sql.SQL(",").join(map(sql.Identifier, values)),
                sql.SQL(",").join(sql.Placeholder() for _ in values)), list(values.values()))

        for i, (member, login, name) in enumerate([(SOLO, "gangnam", "지민"), (TEAM, "sadang", "수현"), (FRIEND, "friend", "예린")]):
            add("members", member_id=member, phone=f"0100000081{i}", name=name, gender="FEMALE",
                birth_date="2000-01-01", phone_verified=True, identity_verified=True)
            if member != FRIEND:
                add("local_accounts", member_id=member, login_id=login, password_hash=password)
            for code in ("SERVICE", "PRIVACY", "LOCATION"):
                if not conn.execute("select 1 from consent_events where member_id=%s and terms_code=%s", (member, code)).fetchone():
                    add("consent_events", member_id=member, terms_code=code, terms_version="1.0", action="AGREED")
            add("payment_methods", method_id=ident(member), member_id=member, token_ref="fake-ok-" + login,
                card_company="연습용 카드", last_four=f"000{i}", is_default=True)
        add("drivers", driver_id=DRIVER, name="김모아", phone=PHONE, password_hash=password, status="ACTIVE",
            approval_status="APPROVED", approved_at=now, license_ref="서울-모아타-0803", affiliation="모아타", is_pool_dispatch_enabled=True)
        car = dict(plate_number="서울 99바 1234", taxi_type="MEDIUM", capacity=4)
        add("vehicles", vehicle_id=ident("car"), driver_id=DRIVER, **car, status="ACTIVE", registration_ref="sumo", model="쏘나타", color="흰색")
        add("applications", application_id=ident("license"), driver_id=DRIVER, vehicle_id=ident("car"),
            type="SIGNUP", status="APPROVED", reviewed_at=now, submitted_at=now-timedelta(days=1), request_data=Jsonb(car))
        add("registrations", registration_id=ident("reg"), application_id=ident("license"), vehicle_id=ident("car"),
            plate=car["plate_number"], taxi_type="MEDIUM", capacity=4, valid_from=now-timedelta(days=1))
        add("event_venues", event_venue_id=VENUE, name="잠실종합운동장")
        add("zones", zone_id=EAST, event_venue_id=VENUE, name="동문 승차장", location=point(PICKUP), status="OPEN",
            sign_text="동문 2번 칸", access_note="동문 요금소 부근")
        add("bays", bay_id=BAY, zone_id=EAST, bay_no="2", status="OPEN")
        add("dispatch_pickup_policy", zone_id=EAST, pickup_point_id=ident("pickup"), stop_seconds=60, cutoff_lead_seconds=0, revision=1)
        for lead in (SOLO, TEAM):
            party = (TEAM, FRIEND) if lead == TEAM and os.getenv("SUMO_PARTY_SIZE", "2") == "2" else (lead,)
            if conn.execute("select 1 from calls c join party_members m using(party_id) where m.member_id=%s "
                            "and c.status not in ('COMPLETED', 'CANCELED', 'EXPIRED','FAILED')", (lead,)).fetchone():
                continue
            previous = conn.execute("select count(*) from calls c join party_members m using(party_id) where m.member_id=%s", (lead,)).fetchone()[0]
            group = ident(f"group-{previous}" if lead == TEAM else f"solo-{previous}")
            origin, destination = ORIGINS[lead], GOALS[lead]
            add("parties", party_id=group, party_status="ACTIVE", mode="EXTERNAL_POOL", route_version=1,
                origin=point(origin), origin_name=origin["name"], origin_address=origin["address"], ready_at=now)
            ids = []
            for i, member in enumerate(party):
                ids.append(ident(group + member))
                add("party_members", participant_id=ids[-1], member_id=member, party_id=group, role="MEMBER" if i else "REPRESENTATIVE",
                    invite_seq=i+1, invite_status="ACCEPTED", replied_at=now, method_id=ident(member), pool_consent_at=now,
                    confirmed_route_version=1, dropoff=point(destination), dropoff_name=destination["name"], dropoff_address=destination["address"],
                    **({"invite_channel": "LINK", "invite_expires_at": now+timedelta(hours=24)} if i else {}))
            add("route_plans", route_plan_id=ident(group), party_id=group, status="CONFIRMED", route_version=1, taxi_type="MEDIUM",
                detour_limit=10, duration_seconds=1680, total_fare_est=13300,
                stops=Jsonb([{**destination, "sequence": 1, "participant_ids": ids}]))


if __name__ == "__main__":
    seed()
