"""#283 운영자 호출 상세의 내부 조회·결과 조립 단위 테스트. DB 대신 조회 결과를 넣는다."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import auth, http, permissions
from core.auth import create_token
from dispatch import admin, admin_api

T0 = datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc)
PUBLIC_KEYS = {"call_id", "call_no", "call_status", "mode", "requested_at", "wait_limit_at", "headcount", "passenger_count",
               "version", "state_version", "agreed_cap_krw", "active_proposal_id", "trip_id", "proposals", "proposal",
               "attempts", "trip"}
RESTORED_KEYS = {"requested_zone_name", "condition", "final_pickup", "is_reassigned", "end_reason"}
PICKUP = {"pickup_zone_id": "Z-1", "name": "서문 승차장", "bay_id": "B-3", "bay_name": "3번 칸", "lat": 37.5, "lng": 127.0}


def call(status="CONFIRMED", **changes):
    return {"call_id": "C-1", "call_no": 1, "status": status, "mode": "SOLO", "requested_at": T0, "wait_limit_at": None,
            "call_version": 1, "state_version": 3, "agreed_cap": None, "active_proposal_id": None,
            "condition_call_id": "C-1", "headcount": 2, "taxi_type": "MEDIUM", "walk_limit": 5, "wait_limit": 10,
            "zone_name": "동문 승차장", "scheduled_at": None, "gender_rule": "ANY", "detour_limit": 7, "max_size": 3} | changes


def ride(trip_id="T-1", no=1, status="ASSIGNED", left=None, minutes=1, **changes):
    return {"trip_id": trip_id, "trip_no": no, "status": status, "left_at": left, "final_proposal_id": f"P-{trip_id}",
            "assigned_at": T0 + timedelta(minutes=minutes), "pickup_zone_id": "Z-1", "pickup_name": "서문 승차장",
            "bay_id": "B-3", "bay_no": "3", "lat": 37.5, "lng": 127.0} | changes


def offer(proposal_id, attempt_no=None, call_id="C-1", **changes):
    return {"call_id": call_id, "proposal_id": proposal_id, "status": "CONFIRMED", "version": 1, "expires_at": T0,
            "attempt_no": attempt_no, "driver_id": "D-1", "requested_at": T0, "answer_by": T0, "decision": None,
            "closed_at": None, "close_reason": None} | changes


def event(after, before, reason=None):
    return {"before_status": before, "after_status": after, "reason": reason}


class Conn:
    def __init__(self):
        self.executed = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query, values=None):
        self.executed.append(query)


@pytest.fixture
def db(monkeypatch):
    data = {"call": [call()], "rides": [], "events": [], "offers": [], "audits": []}

    async def rows(conn, query, *values):
        if query == admin.CALL_ROW:
            return [c for c in data["call"] if c["call_id"] == values[0]]
        if query == admin.CALL_RIDES:
            return data["rides"]
        if query == admin.CALL_ENDS:
            return data["events"]
        if query == admin.CURRENT_PROPOSAL:
            return [o for o in data["offers"] if (o["call_id"], o["proposal_id"]) == values]
        return []  # 제안 비교 이력

    async def audit(conn, *args):
        data["audits"].append(args)

    monkeypatch.setattr(admin.repo, "rows", rows)
    monkeypatch.setattr(admin, "audit", audit)
    return data


def read(db, status=None, **changes):
    if status:
        db["call"] = [call(status, **changes)]
    return asyncio.run(admin.read_call(Conn(), "C-1"))


def test_new_call_has_conditions_and_no_assignment(db):
    out = read(db, "REQUESTED")
    assert out["requested_zone_name"] == "동문 승차장"
    assert out["condition"] == {"taxi_type": "MEDIUM", "gender_rule": "ANY", "walk_limit_minutes": 5, "wait_limit_minutes": 10,
                                "detour_limit_minutes": 7, "max_size": 3}
    assert (out["trip"], out["trip_id"], out["final_pickup"], out["proposal"], out["attempts"]) == (None, None, None, None, [])
    assert (out["is_reassigned"], out["end_reason"]) == (False, None)


@pytest.mark.parametrize("value", [None, 0])
def test_null_and_zero_limits_stay_different(db, value):
    out = read(db, "REQUESTED", walk_limit=value, wait_limit=value)
    assert out["condition"]["walk_limit_minutes"] is value and out["condition"]["wait_limit_minutes"] is value


def test_unset_zone_is_not_guessed_from_the_final_pickup(db):
    db["rides"] = [ride()]
    out = read(db, "CONFIRMED", zone_name=None)
    assert out["requested_zone_name"] is None and out["final_pickup"]["name"] == "서문 승차장"


def test_missing_condition_row_keeps_the_call(db):
    out = read(db, "REQUESTED", condition_call_id=None, headcount=None, taxi_type=None, walk_limit=None, wait_limit=None,
               zone_name=None)
    assert (out["call_id"], out["condition"], out["headcount"], out["requested_zone_name"]) == ("C-1", None, None, None)


def test_waiting_again_hides_the_canceled_trip(db):
    db["rides"] = [ride(status="CANCELED", left=T0)]
    db["offers"] = [offer("P-T-1", 1)]
    out = read(db, "REQUESTED")
    assert (out["trip"], out["final_pickup"], out["proposal"], out["attempts"]) == (None, None, None, [])


def test_provisional_shows_only_its_own_active_proposal(db):
    db["rides"] = [ride(status="CANCELED", left=T0)]
    db["offers"] = [offer("P-T-1", 1), offer("P-NEW", 1, status="DRIVER_PENDING"), offer("P-NEW", 2, status="DRIVER_PENDING"),
                    offer("P-NEW", 9, call_id="C-OTHER")]
    out = read(db, "PROVISIONAL", active_proposal_id="P-NEW")
    assert out["proposal"]["proposal_id"] == "P-NEW"
    assert [a["attempt_no"] for a in out["attempts"]] == [1, 2]
    assert (out["trip"], out["final_pickup"]) == (None, None)


def test_proposal_without_a_link_to_this_call_is_not_shown(db):
    db["offers"] = [offer("P-X", 1, call_id="C-OTHER")]
    out = read(db, "PROVISIONAL", active_proposal_id="P-X")
    assert (out["proposal"], out["attempts"]) == (None, [])


@pytest.mark.parametrize("status", ["CONFIRMED", "BOARDED"])
def test_assigned_call_takes_the_live_trip_it_has_not_left(db, status):
    db["rides"] = [ride("T-OLD", 1, status="CANCELED", left=T0, minutes=9), ride("T-LEFT", 2, left=T0, minutes=8),
                   ride("T-DONE", 3, status="COMPLETED", minutes=7), ride("T-NOW", 4, status="IN_PROGRESS")]
    db["offers"] = [offer("P-T-NOW", 1)]
    out = read(db, status)
    assert out["trip"] == {"trip_id": "T-NOW", "status": "IN_PROGRESS"} and out["trip_id"] == "T-NOW"
    assert out["final_pickup"] == PICKUP
    assert out["proposal"]["proposal_id"] == "P-T-NOW" and out["is_reassigned"] is True


@pytest.mark.parametrize("trip_status", ["IN_PROGRESS", "COMPLETED", "INTERRUPTED"])
def test_completed_call_keeps_its_trip_whatever_the_trip_does_next(db, trip_status):
    db["rides"] = [ride(status=trip_status)]
    db["events"] = [event("COMPLETED", "BOARDED")]
    out = read(db, "COMPLETED")
    assert out["trip"] == {"trip_id": "T-1", "status": trip_status} and out["final_pickup"]["bay_name"] == "3번 칸"
    assert out["end_reason"] is None


def test_same_assignment_time_takes_the_later_trip_number(db):
    db["rides"] = [ride("T-B", 7), ride("T-A", 8)]
    assert read(db, "CONFIRMED")["trip_id"] == "T-A"


def test_cancel_while_assigned_keeps_the_left_trip_and_its_reason(db):
    db["rides"] = [ride(status="CANCELED", left=T0)]
    db["events"] = [event("REQUESTED", "CONFIRMED", "DRIVER_CANCELED"), event("CANCELED", "CONFIRMED", "LONG_WAIT")]
    out = read(db, "CANCELED")
    assert (out["trip_id"], out["end_reason"]) == ("T-1", "LONG_WAIT")


@pytest.mark.parametrize("status, before", [("CANCELED", "REQUESTED"), ("CANCELED", "PROVISIONAL"), ("UNMATCHED", "REQUESTED")])
def test_call_ended_while_waiting_has_no_final_assignment(db, status, before):
    db["rides"] = [ride(status="CANCELED", left=T0)]
    db["events"] = [event("REQUESTED", "CONFIRMED", "DRIVER_CANCELED"), event(status, before)]
    out = read(db, status)
    assert (out["trip"], out["final_pickup"], out["proposal"]) == (None, None, None)
    assert out["end_reason"] is None and out["is_reassigned"] is False


def test_missing_end_event_keeps_the_trip_without_borrowing_a_reason(db):
    db["rides"] = [ride(status="CANCELED", left=T0)]
    db["events"] = [event("REQUESTED", "CONFIRMED", "DRIVER_CANCELED")]
    out = read(db, "CANCELED")
    assert (out["trip_id"], out["end_reason"]) == ("T-1", None)
    assert out["final_pickup"] is None  # 남긴 참여는 최종 배정의 근거가 아니다


def test_missing_reservation_leaves_only_the_pickup_empty(db):
    db["rides"] = [ride(pickup_zone_id=None, pickup_name=None, bay_id=None, bay_no=None, lat=None, lng=None)]
    out = read(db, "CONFIRMED")
    assert out["trip_id"] == "T-1" and out["final_pickup"] is None


def detail(db, status="CONFIRMED", **changes):
    db["call"] = [call(status, **changes)]
    return asyncio.run(admin.call_detail(Conn(), "OP-1", "C-1"))


def test_detail_restores_the_approved_fields_and_audits_once(db):
    db["rides"] = [ride()]
    conn = Conn()
    out = asyncio.run(admin.call_detail(conn, "OP-1", "C-1"))
    assert set(out) == PUBLIC_KEYS | RESTORED_KEYS
    assert db["audits"] == [("OP-1", "CALL_READ", None, "CALL", "C-1")]
    assert conn.executed == ["set transaction isolation level repeatable read"]


def test_values_without_evidence_are_left_out_of_the_response(db):
    out = detail(db, "REQUESTED", zone_name=None, condition_call_id=None)
    assert not set(out) & {"requested_zone_name", "final_pickup", "condition"}
    assert out["is_reassigned"] is False and out["end_reason"] is None


def test_unset_limits_are_left_out_but_zero_stays(db):
    out = detail(db, "REQUESTED", gender_rule=None, walk_limit=0, wait_limit=None, detour_limit=None, max_size=None)
    assert out["condition"] == {"taxi_type": "MEDIUM", "walk_limit_minutes": 0}


@pytest.mark.parametrize("scheduled_at, version, expected", [(None, 2, "동문 승차장"), (T0, 1, "동문 승차장"), (T0, 2, None)])
def test_edited_reservation_does_not_claim_an_initial_zone(db, scheduled_at, version, expected):
    out = read(db, "REQUESTED", scheduled_at=scheduled_at, call_version=version)
    assert out["requested_zone_name"] == expected


def test_missing_call_is_not_audited(db):
    with pytest.raises(admin.NotFound):
        asyncio.run(admin.call_detail(Conn(), "OP-1", "none"))
    assert db["audits"] == []


def test_queries_do_not_read_private_columns():
    text = " ".join((admin.CALL_ROW, admin.CALL_RIDES, admin.CALL_ENDS, admin.CURRENT_PROPOSAL)).lower()
    assert not [word for word in ("pin", "origin", "address", "dropoff", "payment", "insert", "update ") if word in text]
    assert text.count("location") == text.count("z.location")  # 좌표는 승차장 것만


def test_same_time_end_events_follow_the_stored_order():
    # 한 트랜잭션의 사건은 시각이 같고 event_id는 무작위다
    assert admin.CALL_ENDS.endswith("order by occurred_at, event_no")


class Pool:
    """인증과 권한 확인의 조회에만 답한다."""
    def __init__(self):
        self.role = "ADMIN"

    @asynccontextmanager
    async def connection(self):
        yield Session(self.role)


class Session(Conn):
    def __init__(self, role):
        super().__init__()
        self.role = role

    async def execute(self, query, values=None):
        class Cursor:
            async def fetchone(_):
                return (self.role,)
        return Cursor()


@pytest.fixture
def api(db, monkeypatch):
    pool = Pool()
    for module in (auth, permissions, admin_api):
        monkeypatch.setattr(module, "db", pool)

    async def denied(conn, *args):
        db["audits"].append(args)

    monkeypatch.setattr(permissions, "audit", denied)
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    app = FastAPI()
    http.install(app)
    app.include_router(admin_api.router)
    token = create_token("admin", "OP-1", "S-1", timedelta(hours=1))[0]

    def get(call_id="C-1", signed=True):
        headers = {"Authorization": f"Bearer {token}"} if signed else {}
        res = client.get(f"/api/v1/admin/calls/{call_id}", headers=headers)
        return res.status_code, res.json()

    get.pool = pool
    with TestClient(app) as client:
        yield get


def test_route_answers_with_the_restored_data(db, api):
    db["rides"] = [ride()]
    status, body = api()
    assert status == 200 and body["data"]["final_pickup"] == PICKUP
    assert body["data"]["requested_zone_name"] == "동문 승차장" and body["data"]["condition"]["max_size"] == 3
    assert [a[1] for a in db["audits"]] == ["CALL_READ"]


def test_route_keeps_401_403_404(db, api, monkeypatch):
    status, body = api(signed=False)
    assert (status, body["error"]) == (401, "UNAUTHORIZED")
    status, body = api("none")
    assert (status, body["error"]) == (404, "CALL_NOT_FOUND") and db["audits"] == []
    monkeypatch.setitem(permissions.PERMISSIONS, "ADMIN", [])
    status, body = api()
    assert (status, body["error"]) == (403, "PERMISSION_DENIED")
    assert [a[1:3] for a in db["audits"]] == [("TRIP_READ", "DENIED")]
