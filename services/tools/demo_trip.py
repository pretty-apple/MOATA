import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

sys.path.insert(0, str(Path(__file__).parents[1]))
from core.config import database_url  # noqa: E402
from core.pin import boarding_pin  # noqa: E402
from tools import demo  # noqa: E402

LAST = "SRID=4326;POINT(127.0276 37.4979)"


def create(conn: psycopg.Connection) -> dict:
    made = demo.create(conn)
    trip, first = made["trip_id"], made["call_id"]
    now = datetime.now(timezone.utc)

    def one(query: str, *values) -> tuple:
        return conn.execute(query, values).fetchone()

    with conn.transaction():
        proposal, joined, pickup, shared = one(
            "select t.final_proposal_id, y.trip_party_id, p.pickup_stop_id, p.dropoff_stop_id"
            " from trips t join trip_parties y using (trip_id) join trip_passengers p using (trip_party_id) where t.trip_id = %s limit 1", trip)
        conn.execute("update trips set boarding_deadline_at = null where trip_id = %s", (trip,))
        conn.execute("update trip_stops set arrived_at = null where trip_id = %s", (trip,))
        conn.execute("update proposals set pickup_at = %s where proposal_id = %s", (now + timedelta(minutes=10), proposal))
        conn.execute("update reservations set seat_count = 3 where proposal_id = %s", (proposal,))
        last, = one("insert into trip_stops (trip_id, sequence, kind, name, location, eta) values (%s, 3, 'DROPOFF', '강남역', %s, %s) returning stop_id",
                    trip, LAST, now + timedelta(minutes=40))
        conn.execute("update trip_passengers set dropoff_stop_id = %s where trip_party_id = %s and participant_id = %s", (last, joined, made["participant_ids"][1]))

        phone = f"{made['driver_phone'][:-2]}05"
        member, = one("insert into members (phone, name, gender, birth_date, phone_verified) values (%s, '지호', 'FEMALE', '2001-03-15', true) returning member_id", phone)
        for participant, name in zip(made["participant_ids"], ("민지", "윤서")):
            conn.execute("update members set name = %s where member_id = (select member_id from party_members where participant_id = %s)", (name, participant))
        party, = one("insert into parties (party_status, mode) values ('ACTIVE', 'PARTY_ONLY') returning party_id")
        participant, = one("insert into party_members (party_id, member_id, role, invite_status, invite_seq)"
                           " values (%s, %s, 'REPRESENTATIVE', 'ACCEPTED', 1) returning participant_id", party, member)
        call, = one("insert into calls (party_id, policy_id, origin, origin_name, mode, payment_type, request_key, status)"
                    " select %s, policy_id, origin, origin_name, mode, payment_type, %s, status from calls where call_id = %s returning call_id",
                    party, uuid.uuid4().hex, first)
        conn.execute("insert into offer_parties (proposal_id, call_id, solo_est, pooled_est, detour, wait) values (%s, %s, 15000, 9000, 3, 5)", (proposal, call))
        pin_ref = uuid.uuid4().hex
        second, = one("insert into trip_parties (trip_id, accepted_proposal_id, call_id, pin_ref, current_rep_id) values (%s, %s, %s, %s, %s) returning trip_party_id",
                      trip, proposal, call, pin_ref, participant)
        conn.execute("insert into trip_passengers (trip_party_id, participant_id, pickup_stop_id, dropoff_stop_id, status) values (%s, %s, %s, %s, 'WAITING')",
                     (second, participant, pickup, shared))
    return {"trip_id": trip, "driver_phone": made["driver_phone"], "login_ids": [made["login_id"], f"{made['login_id'][:-1]}2"], "parties": [
        {"call_id": first, "pin": made["pin"], "participant_ids": made["participant_ids"]},
        {"call_id": call, "pin": boarding_pin(pin_ref), "participant_ids": [participant]}]}


if __name__ == "__main__":
    target = conninfo_to_dict(database_url())
    is_local_db = target.get("host") in ("postgres", "localhost", "127.0.0.1") and not (target.get("hostaddr") or os.getenv("PGHOSTADDR"))
    if os.getenv("SMS_TO_LOG") != "1" or os.getenv("DOCUMENTS_BUCKET") or not is_local_db:
        sys.exit("로컬에서만 쓸 수 있어요: docker compose exec api python tools/demo_trip.py")
    with psycopg.connect(database_url()) as connection:
        trip = create(connection)
    print(f"""도착 전 운행을 만들었어요. 두 일행 3명이고, 민지와 지호는 같은 곳에서 내려요.

기사 앱 전화번호 {trip['driver_phone']}   비밀번호 {demo.PASSWORD}
  moata-driver://trip/{trip['trip_id']}
  PIN 일행 {trip['parties'][0]['call_id']}: {trip['parties'][0]['pin']}
  PIN 일행 {trip['parties'][1]['call_id']}: {trip['parties'][1]['pin']}
승객 앱 아이디 민지 {trip['login_ids'][0]}, 윤서 {trip['login_ids'][1]}   비밀번호 {demo.PASSWORD}
  moata-passenger://calls/{trip['parties'][0]['call_id']}""")
