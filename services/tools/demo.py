import asyncio
import os
import struct
import sys
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402
from core.passwords import hash_now  # noqa: E402
from core.pin import boarding_pin  # noqa: E402
from drivers import files  # noqa: E402

PASSWORD = "moata-demo-1234"
OPERATOR = "demo-admin"
POINT = "SRID=4326;POINT(127.07485 37.51547)"  # 도보 지도의 길 위. 길에서 멀면 걷는 시간이 부풀려진다
DROPOFF = "SRID=4326;POINT(127.0490 37.5045)"
KINDS = ("DRIVER_LICENSE", "DRIVER_PHOTO", "TAXI_LICENSE", "VEHICLE_REGISTRATION")


def color(x: int, y: int) -> bytes:
    is_person = (x - 120) ** 2 + (y - 95) ** 2 < 45 ** 2 or ((x - 120) / 85) ** 2 + ((y - 240) / 85) ** 2 < 1
    return b"\x1f\x5f\xa8" if is_person else b"\xcf\xe0\xf5"


def picture() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    size = struct.pack(">IIBBBBB", 240, 240, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", size) + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + b"".join(color(x, y) for x in range(240)) for y in range(240)))) + chunk(b"IEND", b"")


def create(conn: psycopg.Connection) -> dict:
    now, password = datetime.now(timezone.utc), hash_now(PASSWORD)

    def add(table: str, **columns) -> str:
        names, marks = ", ".join(columns), ", ".join(["%s"] * len(columns))
        return conn.execute(f"insert into {table} ({names}) values ({marks}) returning *", list(columns.values())).fetchone()[0]

    with conn.transaction():
        conn.execute("select pg_advisory_xact_lock(20261224)")
        n = conn.execute("select count(*) from drivers where name = '가짜 기사'").fetchone()[0] + 1
        conn.execute("insert into operators (auth_subject, password_hash, display_name, role) values (%s, %s, '가짜 운영자', 'ADMIN')"
                     " on conflict do nothing", (OPERATOR, password))
        policy = add("fare_policies", policy_name=f"demo-{uuid.uuid4().hex}", version=1, region="서울", valid_from=now, eligibility="{}", fare_rule="{}")

        def member(order: int) -> str:
            made = add("members", phone=f"0100{n:05}{order:02}", name=f"가짜 승객{order}", gender="FEMALE", birth_date="2001-03-15", phone_verified=True)
            add("local_accounts", member_id=made, login_id=f"demo{n}_{order}", password_hash=password)
            for code in ("SERVICE", "PRIVACY", "LOCATION"):
                add("consent_events", member_id=made, terms_code=code, terms_version="1.0", action="AGREED")
            return made

        def new_driver(name: str, order: int, **columns) -> str:
            return add("drivers", phone=f"0100{n:05}{order:02}", name=name, password_hash=password, **columns)

        members = [member(1), member(2)]
        phone = f"0100{n:05}03"
        driver = new_driver("가짜 기사", 3, status="ACTIVE", approval_status="APPROVED", approved_at=now, license_ref=f"서울-{n:02}-0001", affiliation="가짜운수")
        car = {"plate_number": f"서울 99바 {n:04}", "taxi_type": "MEDIUM", "capacity": 4}
        vehicle = add("vehicles", **car, driver_id=driver, status="ACTIVE", registration_ref="demo", model="쏘나타", color="파란색")
        application = add("applications", driver_id=driver, vehicle_id=vehicle, type="SIGNUP", status="APPROVED", version=2, reviewed_at=now,
                          submitted_at=now - timedelta(days=3), request_data=Jsonb({**car, "taxi_license_no": f"서울-{n:02}-0001"}))
        registration = add("registrations", vehicle_id=vehicle, application_id=application, plate=car["plate_number"], taxi_type="MEDIUM", capacity=4,
                           valid_from=now - timedelta(days=3))

        add("documents", driver_id=driver, application_id=application, kind="DRIVER_PHOTO", result="VERIFIED",
            storage_ref=asyncio.run(files.save(driver, picture())))

        def ride(at: datetime, status: str, rider: str, **shift_columns) -> dict:
            shift = add("shifts", driver_id=driver, vehicle_id=vehicle, registration_id=registration, online_at=at, **shift_columns)
            proposal = add("proposals", shift_id=shift, pickup_at=at, expires_at=at, status="CONFIRMED", route_plan="{}", entrance="동문")
            party = add("parties", party_status="ACTIVE", mode="PARTY_ONLY")
            participants = [
                add("party_members", party_id=party, member_id=who, role="MEMBER" if i else "REPRESENTATIVE", invite_status="ACCEPTED", invite_seq=i + 1,
                    **({"invite_channel": "LINK", "invite_expires_at": now + timedelta(days=1)} if i else {}))
                for i, who in enumerate(members)]
            active = status == "ASSIGNED"
            call = add("calls", party_id=party, policy_id=policy, origin=POINT, origin_name="잠실종합운동장", mode="PARTY_ONLY", payment_type="CARD",
                       request_key=uuid.uuid4().hex, status="CONFIRMED" if active else "COMPLETED")
            add("offer_parties", proposal_id=proposal, call_id=call, solo_est=15000, pooled_est=9000, detour=3, wait=5)
            add("driver_requests", proposal_id=proposal, attempt_no=1, shift_id=shift, requested_at=at, expires_at=at + timedelta(seconds=15),
                decision="ACCEPTED", replied_at=at + timedelta(seconds=5))
            trip = add("trips", shift_id=shift, final_proposal_id=proposal, status=status, plate_shown=car["plate_number"], assigned_at=at,
                       boarding_deadline_at=at, **({} if active else {"started_at": at, "ended_at": at + timedelta(minutes=30)}))
            stop = add("trip_stops", trip_id=trip, sequence=1, kind="PICKUP", name="동문", location=POINT, arrived_at=at)
            end_at = at + timedelta(minutes=30)
            dropoff = add("trip_stops", trip_id=trip, sequence=2, kind="DROPOFF", name="선릉역", location=DROPOFF, eta=end_at, arrived_at=None if active else end_at)
            pin_ref = uuid.uuid4().hex
            joined = add("trip_parties", trip_id=trip, accepted_proposal_id=proposal, call_id=call, pin_ref=pin_ref, current_rep_id=participants[0])
            for participant in participants:
                add("trip_passengers", trip_party_id=joined, participant_id=participant, pickup_stop_id=stop, dropoff_stop_id=dropoff, status=rider)
            return {"proposal": proposal, "call_id": call, "trip_id": trip, "joined": joined, "participant_ids": participants, "pin": boarding_pin(pin_ref)}

        yesterday = now - timedelta(days=1)
        past = ride(yesterday, "COMPLETED", "ALIGHTED", duty_status="OFFLINE", offline_at=yesterday + timedelta(hours=1))
        current = ride(now, "ASSIGNED", "WAITING", duty_status="ASSIGNED")
        zone = add("zones", event_venue_id=add("event_venues", name="잠실종합운동장"), name="동문 승차장", location=POINT, status="OPEN", sign_text="동문 파란 안내판")
        add("reservations", bay_id=add("bays", zone_id=zone, bay_no="3", status="OPEN"), proposal_id=current.pop("proposal"), start_at=now,
            end_at=now + timedelta(hours=1), expires_at=now + timedelta(hours=1), seat_count=2, status="RESERVED")
        add("zone_metrics", zone_id=zone, bucket_at=now - timedelta(minutes=1), waiting=12, inbound=4, occupied_bays=0, boarded=9)
        for minutes, waiting in ((5, 10), (10, 7)):
            add("forecasts", zone_id=zone, as_of=now, horizon_min=minutes, model_ver="demo", waiting_est=waiting, wait_min=waiting / 2, capacity_left_est=3)

        def passenger(joined: str) -> str:
            return conn.execute("select ride_id from trip_passengers where trip_party_id = %s and participant_id in"
                                " (select participant_id from party_members where member_id = %s)", (joined, members[0])).fetchone()[0]
        share_token = uuid.uuid4().hex
        add("share_links", ride_id=passenger(current.pop("joined")), expires_at=now + timedelta(hours=3), scope=["MY_LOCATION", "VEHICLE"], link_ref=share_token)
        order = add("orders", trip_party_id=past["joined"], policy_id=policy, base_fare=15000, final_fare=15000, status="BILLED", billed_at=yesterday)
        share = add("order_shares", order_id=order, ride_id=passenger(past["joined"]), amount=7500, effective_amount=7500, basis="{}")
        payment = add("payments", order_id=order, share_id=share, attempt_no=1, amount=7500, method="CARD", status="APPROVED", approved_at=yesterday,
                      payment_type="INITIAL", idempotency_key=uuid.uuid4().hex)
        add("transactions", payment_id=payment, kind="APPROVAL", amount=7500, status="SUCCEEDED", occurred_at=yesterday, provider_ref=uuid.uuid4().hex)
        add("payment_tasks", payment_id=payment, kind="REFUND", amount=7500, requested_by_type="CUSTOMER", reason="가짜 환불 요청", request_key=uuid.uuid4().hex)
        case = add("cases", member_id=members[0], kind="REPORT", category="DRIVING", original="가짜 신고예요. 급하게 출발했어요.")
        add("case_links", case_id=case, driver_id=driver, trip_id=past["trip_id"], relation="SUBJECT")

        for category, event, title, target, entity, at in (
                ("DISPATCH", "dispatch.assigned", "택시가 배정됐어요", "CALL", current["call_id"], now),
                ("TRIP", "trip.ended", "운행이 끝났어요", "TRIP", past["trip_id"], yesterday),
                ("CASE", "case.received", "문의를 접수했어요", "CASE", case, yesterday)):
            outbox = add("outbox", event_type=event, entity_kind=target, entity_key=entity, payload="{}", created_at=at, published_at=at,
                         dedupe_key=uuid.uuid4().hex)
            add("notices", outbox_id=outbox, member_id=members[0], category=category, title=title, target_type=target, target_id=entity,
                channel="APP", result="SENT", recipient_dedupe_key=uuid.uuid4().hex)

        applicant = new_driver("가짜 신청자", 4)
        waiting = add("applications", driver_id=applicant, type="SIGNUP",
                      request_data=Jsonb({**car, "plate_number": f"서울 98바 {n:04}", "taxi_license_no": f"서울-{n:02}-0002"}))
        for kind in KINDS:
            add("documents", driver_id=applicant, application_id=waiting, kind=kind, storage_ref=asyncio.run(files.save(applicant, picture())))
    return {"login_id": f"demo{n}_1", "driver_phone": phone, "driver_id": driver, "application_id": waiting, "zone_id": zone, "payment_id": payment,
            "share_token": share_token, **current}


if __name__ == "__main__":
    target = conninfo_to_dict(database_url())
    is_local_db = target.get("host") in ("postgres", "localhost", "127.0.0.1") and not (target.get("hostaddr") or os.getenv("PGHOSTADDR"))
    if os.getenv("SMS_TO_LOG") != "1" or os.getenv("DOCUMENTS_BUCKET") or not is_local_db:
        sys.exit("로컬에서만 쓸 수 있어요: docker compose exec api python tools/demo.py")
    with psycopg.connect(database_url()) as connection:
        made = create(connection)
    print(f"""가짜 데이터를 만들었어요. 비밀번호는 모두 {PASSWORD}

승객 앱   http://localhost:8081   아이디 {made['login_id']}
  내 정보 > 알림 > "택시가 배정됐어요"를 누르면 승차 안내가 열려요
기사 앱   http://localhost:8082   전화번호 {made['driver_phone']}
  로그인한 탭에서 이 주소를 열어요
  http://localhost:8082/calls/{made['call_id']}?tripId={made['trip_id']}&participantIds={','.join(made['participant_ids'])}
  PIN {made['pin']}
운영자 웹 http://localhost:8000/admin/   계정 {OPERATOR}
보호자 공유 http://localhost:8000/admin/share.html#{made['share_token']}""")
