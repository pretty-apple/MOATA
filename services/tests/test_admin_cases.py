"""운영자 문의 처리. 대부분 따로 만든 앱과 연결 풀로 시험하고, 실제 서버(api.py) 연결은 server로 확인한다."""
import asyncio
import os
import time
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import timedelta
from itertools import count
from threading import Event

import psycopg
import pytest
from conftest import SECRET, Api
from test_accounts import new_phone

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")

ITEM = {"case_id", "case_no", "kind", "category", "summary", "reporter_type", "reporter_id", "assignee_id", "priority", "status", "version", "created_at"}
EVENT = {"entry_id", "type", "operator_id", "note", "previous_entry_id", "occurred_at"}
numbers = count(1)


@pytest.fixture(scope="module")
def desk(url):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from psycopg_pool import AsyncConnectionPool

    from core import auth, http, permissions
    from support import admin_cases
    pool = AsyncConnectionPool(url, min_size=2, max_size=10, open=False)

    @asynccontextmanager
    async def lifespan(app):
        await pool.open()
        yield
        await pool.close()
    app = FastAPI(lifespan=lifespan)
    http.install(app)
    app.include_router(admin_cases.router)
    with pytest.MonkeyPatch.context() as patch, psycopg.connect(url, autocommit=True) as conn:
        patch.setenv("JWT_SECRET", SECRET)
        for module in (auth, permissions, admin_cases):
            patch.setattr(module, "db", pool)
        with TestClient(app, raise_server_exceptions=False) as client:
            yield Api(client, conn)


@pytest.fixture
def server(api, monkeypatch):
    """실제 서버. desk가 모듈이 끝날 때까지 바꿔 두는 연결 풀을 이 시험 동안만 서버의 것으로 되돌린다."""
    from core import auth, permissions
    from core.db import db
    from support import admin_cases
    for module in (auth, permissions, admin_cases):
        monkeypatch.setattr(module, "db", db)
    return api


def key():
    return {"Idempotency-Key": str(uuid.uuid4())}


def operator(desk, role="CUSTOMER_SUPPORT", seconds=3600):
    from core.auth import create_token
    op, = desk.sql("insert into operators (auth_subject, password_hash, display_name, role) values (%s, 'x', '이하늘', %s) returning operator_id",
                   f"desk-{next(numbers)}", role)[0]
    session, = desk.sql("insert into admin_sessions (operator_id, role, expires_at) values (%s, %s, clock_timestamp() + make_interval(secs => %s))"
                        " returning admin_session_id", op, role, seconds)[0]
    return {"id": op, "session": session, "token": create_token("admin", op, session, timedelta(hours=1))[0]}


def member(desk):
    return desk.sql("insert into members (phone, name, gender, birth_date) values (%s, '김윤서', 'FEMALE', '2001-03-15') returning member_id, member_no",
                    f"0106666{next(numbers):04d}")[0]


def driver(desk):
    return desk.sql("insert into drivers (phone, password_hash, name) values (%s, 'x', '김도현') returning driver_id, driver_no",
                    f"0105555{next(numbers):04d}")[0]


def case_body(reporter_id, **kw):
    return {"reporter_type": "CUSTOMER", "reporter_id": reporter_id, "kind": "INQUIRY", "category": "FARE", "original": "요금이 이상해요.", **kw}


def receive(desk, op, expected=201, error=None, headers=None, **kw):
    body = kw if "reporter_id" in kw else {"reporter_id": member(desk)[0], **kw}
    return desk("POST", "/admin/cases", op["token"], expected, error, json=case_body(**body), headers=headers or key())


def get(desk, op, path="", expected=200, error=None, **params):
    return desk("GET", f"/admin/cases{path}", op["token"], expected, error, params=params)


def post(desk, op, case, action, status=200, error=None, headers=None, **body):
    return desk("POST", f"/admin/cases/{case['case_id']}/{action}", op["token"], status, error, json=body, headers=headers or {})


def assign(desk, op, case, to, version=1, status=200, error=None, headers=None, reason="담당 배정"):
    return post(desk, op, case, "assignments", status, error, headers, assignee_id=to["id"], reason=reason, version=version)


def started(desk, op, **kw):
    case = receive(desk, op, **kw)
    return {**case, **assign(desk, op, case, op)}


def events(desk, op, case):
    return get(desk, op, f"/{case['case_id']}/events")["items"]


def audits(desk, case):
    return desk.sql("select action, operator_id, before, after from audit_logs where target_type = 'CASE' and target_key = %s"
                    " and action_group = 'CHANGE' and result = 'SUCCEEDED' order by created_at", case["case_id"])


def while_locked(desk, url, lock, values, send, meanwhile):
    """다른 연결이 줄을 잡은 동안 요청을 기다리게 하고, 그 사이에 meanwhile을 한 뒤 놓아 준다."""
    with ThreadPoolExecutor(1) as pool, psycopg.connect(url) as other:
        other.execute(lock, values)
        running = pool.submit(send)
        for _ in range(200):
            if desk.sql("select 1 from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'"):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("요청이 잠금을 기다리지 않았어요")
        meanwhile()
        other.rollback()
        return running.result(timeout=20)


# server를 쓰는 시험은 desk보다 앞에 둔다. api가 desk보다 먼저 만들어져야 desk가 끝날 때 JWT_SECRET이 지워지지 않는다


def test_server_registers_case_routes_once(server):
    """app.routes에는 include한 라우터가 묶여 있어 직접 훑지 않고 OpenAPI로 펼친다. 두 번 등록하면 중복 경고가 오류가 된다."""
    from fastapi.openapi.utils import get_openapi
    prefix = "/api/v1/admin/cases"
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message="Duplicate Operation ID .*admin_cases")
        paths = get_openapi(title="test", version="1", routes=server.client.app.routes)["paths"]
    found = sorted((method.upper(), path.removeprefix(prefix)) for path, methods in paths.items() if path.startswith(prefix) for method in methods)
    assert found == sorted([
        ("GET", ""), ("GET", "/{case_id}"), ("GET", "/{case_id}/events"), ("POST", ""), ("POST", "/{case_id}/assignments"), ("POST", "/{case_id}/notes"),
        ("POST", "/{case_id}/notes/{entry_id}/corrections"), ("POST", "/{case_id}/resolution"), ("POST", "/{case_id}/reopen"),
        ("PATCH", "/{case_id}/links"), ("POST", "/{case_id}/replies"), ("GET", "/{case_id}/replies/{reply_id}")])
    server("GET", "/admin/cases", None, 401, "UNAUTHORIZED")
    get(server, operator(server, "DRIVER_REVIEWER"), "", 403, "PERMISSION_DENIED")


def test_role_change_is_seen_only_by_auth_me(server):
    """C-D1 재현: 로그인을 유지한 채 관리자가 되면 읽기와 이전 키의 쓰기가 모두 성공해, 화면은 /auth/me로만 바뀐 것을 안다."""
    op, h = operator(server), key()
    reporter, = server.sql("insert into members (phone, name, gender, birth_date) values (%s, '김윤서', 'FEMALE', '2001-03-15') returning member_id",
                           new_phone())[0]
    case = started(server, op, reporter_id=reporter)
    note = post(server, op, case, "notes", 201, headers=h, note="확인")
    before = server("GET", "/admin/auth/me", op["token"])
    assert server("GET", "/admin/auth/me", op["token"]) == before

    server.sql("update operators set role = 'ADMIN' where operator_id = %s", op["id"])
    assert get(server, op, f"/{case['case_id']}")["original"] == "요금이 이상해요."
    assert post(server, op, case, "notes", 201, headers=h, note="확인") == note
    after = server("GET", "/admin/auth/me", op["token"])
    assert (before["role"], after["role"]) == ("CUSTOMER_SUPPORT", "ADMIN")
    assert (after["operator_id"], after["expires_at"]) == (before["operator_id"], before["expires_at"])
    assert {"CASE_READ", "CASE_WRITE"} <= set(before["permissions"]) < set(after["permissions"])


def test_receive(desk):
    op, (reporter, _), h = operator(desk), member(desk), key()
    case = receive(desk, op, headers=h, reporter_id=reporter, original="  요금이 이상해요. " + "가" * 200, priority="HIGH")
    assert set(case) == ITEM
    assert (case["status"], case["version"], case["assignee_id"], case["priority"]) == ("RECEIVED", 1, None, "HIGH")
    assert (case["reporter_type"], case["reporter_id"]) == ("CUSTOMER", reporter)
    assert case["case_no"].startswith("Q-") and case["summary"].startswith("요금이") and len(case["summary"]) == 100
    same = {"reporter_id": reporter, "original": "  요금이 이상해요. " + "가" * 200, "priority": "HIGH"}
    assert receive(desk, op, headers=h, **same) == case
    receive(desk, op, 409, "IDEMPOTENCY_KEY_REUSED", headers=h, **{**same, "priority": "URGENT"})
    assert desk.sql("select count(*) from cases where member_id = %s", reporter) == [(1,)]
    [(action, who, before, after)] = audits(desk, case)
    assert (action, who, before) == ("CASE_RECEIVE", op["id"], None)
    assert after == {"kind": "INQUIRY", "category": "FARE", "priority": "HIGH", "status": "RECEIVED", "version": 1}
    mine = driver(desk)[0]
    assert receive(desk, op, reporter_type="DRIVER", reporter_id=mine, call_id=None)["reporter_id"] == mine
    plain = receive(desk, op, call_id=None, trip_id=None, order_id=None, reported_plate_number=None)
    assert get(desk, op, f"/{plain['case_id']}")["reported_plate_number"] is None


def test_receive_errors(desk):
    op, (reporter, _) = operator(desk), member(desk)
    for bad in ({"original": "  "}, {"original": "가\x00"}, {"original": "가" * 2001}, {"kind": "REPORT"}, {"category": "DRIVING"}, {"priority": "LOW"},
                {"call_id": "call_1"}, {"trip_id": "trip_1"}, {"order_id": "ord_1"}, {"status": "RESOLVED"}, {"reporter_type": "OPERATOR"},
                {"reported_plate_number": "12가3456"}, {"reported_plate_number": ""}):
        receive(desk, op, 400, "INVALID_REQUEST", **{"reporter_id": reporter, **bad})
    for name in ("reporter_type", "reporter_id", "kind", "category", "original"):
        body = {k: v for k, v in case_body(reporter).items() if k != name}
        desk("POST", "/admin/cases", op["token"], 400, "INVALID_REQUEST", json=body, headers=key())
    desk("POST", "/admin/cases", op["token"], 400, "INVALID_REQUEST", json=case_body(reporter))
    h = key()
    receive(desk, op, 404, "REPORTER_NOT_FOUND", headers=h, reporter_id=driver(desk)[0])
    receive(desk, op, headers=h, reporter_id=reporter)
    assert desk.sql("select count(*) from cases where member_id = %s", reporter) == [(1,)]


def test_failure_rolls_everything_back(desk, monkeypatch):
    from support import admin_cases
    op, (reporter, _), h = operator(desk), member(desk), key()
    case, real = started(desk, op), admin_cases.audit

    async def broken(*args, **kw):
        raise RuntimeError("감사 저장 실패")
    monkeypatch.setattr(admin_cases, "audit", broken)
    receive(desk, op, 500, "INTERNAL_SERVER_ERROR", headers=h, reporter_id=reporter)
    post(desk, op, case, "resolution", 500, "INTERNAL_SERVER_ERROR", evidence="영수증", result="환불 안내", version=2)
    post(desk, op, case, "notes", 500, "INTERNAL_SERVER_ERROR", note="메모")
    monkeypatch.setattr(admin_cases, "audit", real)
    assert desk.sql("select count(*) from cases where member_id = %s", reporter) == [(0,)]
    assert desk.sql("select count(*) from idempotency_keys where key = %s", uuid.UUID(h["Idempotency-Key"])) == [(0,)]
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN"]
    assert desk.sql("select status, version from cases where case_id = %s", case["case_id"]) == [("IN_PROGRESS", 2)]
    receive(desk, op, headers=h, reporter_id=reporter)


def test_list(desk):
    op, other, (reporter, no) = operator(desk), operator(desk), member(desk)
    normal, urgent, high = (receive(desk, op, reporter_id=reporter, priority=p) for p in ("NORMAL", "URGENT", "HIGH"))
    later = receive(desk, op, reporter_id=reporter, category="CALL")

    def ids(**params):
        found = get(desk, op, keyword=reporter, **params)
        assert found["total_count"] == len(found["items"])
        return [i["case_id"] for i in found["items"]]
    a, b, c, d = (x["case_id"] for x in (normal, urgent, high, later))
    assert ids() == ids(box="UNASSIGNED") == ids(box="ALL") == [b, c, a, d]
    assert ids(box="MINE") == ids(box="RESOLVED") == []
    assign(desk, op, urgent, op)
    assign(desk, op, high, other)
    assert (ids(box="MINE"), ids(box="UNASSIGNED"), ids()) == ([b], [a, d], [b, c, a, d])
    post(desk, op, urgent, "resolution", evidence="영수증", result="안내", version=2)
    assert (ids(box="MINE"), ids(box="RESOLVED"), ids(), ids(box="ALL")) == ([], [b], [c, a, d], [b, c, a, d])
    assert (ids(assignee_id=other["id"]), ids(priority="HIGH"), ids(category="CALL"), ids(kind="FOUND")) == ([c], [c], [d], [])
    desk.sql("update cases set created_at = '2026-01-02T00:00:00Z' where case_id = %s", a)
    assert ids(to="2026-01-03T00:00:00Z", **{"from": "2026-01-02T00:00:00Z"}) == [a] and ids(to="2026-01-02T00:00:00Z") == []

    def found(keyword):
        return [i["case_id"] for i in get(desk, op, keyword=keyword, size=100)["items"]]
    number = later["case_no"].removeprefix("Q-")
    assert found(later["case_no"]) == found(f"q{int(number)}") == [d] and d in found(number)
    assert found(f"S-{number}") == [] == found("%")
    assert found(f"M-{no:04d}") == [c, a, d] and set(found(str(no))) >= {a, c, d}
    linked, driver_no = driver(desk)
    link, = desk.sql("insert into case_links (case_id, driver_id, relation) values (%s, %s, 'SUBJECT') returning link_id", d, linked)[0]
    assert found(linked) == [d] and found(f"D-{driver_no}") == []
    assert get(desk, op, f"/{d}")["links"] == [{"link_id": link, "type": "DRIVER", "target_id": linked}]
    page = get(desk, op, keyword=reporter, size=1, page=2)
    assert ([i["case_id"] for i in page["items"]], page["page"], page["size"], page["total_count"]) == ([a], 2, 1, 3)
    assert set(page["items"][0]) == ITEM
    assert get(desk, op)["size"] == 20
    for bad in ({"size": 101}, {"page": 0}, {"box": "X"}, {"kind": "X"}, {"priority": "X"}, {"from": "2026-01-01T00:00:00"}, {"keyword": "가" * 51}, {"status": "RECEIVED"}):
        get(desk, op, "", 400, "INVALID_REQUEST", **bad)


def test_detail_links_show_single_targets_and_customer_trip():
    from support.admin_cases import LINKS, _links

    def row(link_id, relation="SUBJECT", **targets):
        return (link_id, relation, *(targets.get(kind) for kind in LINKS))

    assert _links([
        row("link_1", DRIVER="drv_1"),
        row("link_2", CALL="call_1", TRIP="trip_1"),
        row("link_3"),
        row("link_4", "TRIP", TRIP="trip_2", RIDE="ride_2"),
        row("link_5", TRIP="trip_3", RIDE="ride_3"),
        row("link_6", "TRIP", TRIP="trip_4", RIDE="ride_4", CALL="call_4"),
        row("link_7", "TRIP", TRIP="trip_5", DRIVER="drv_5"),
        row("link_8", RIDE="ride_6"),
    ]) == [
        {"link_id": "link_1", "type": "DRIVER", "target_id": "drv_1"},
        {"link_id": "link_4", "type": "TRIP", "target_id": "trip_2"},
        {"link_id": "link_8", "type": "RIDE", "target_id": "ride_6"},
    ]


def patch_links(desk, op, case, status=200, error=None, headers=None, **changes):
    return desk("PATCH", f"/admin/cases/{case['case_id']}/links", op["token"], status, error,
                json={"version": case["version"], "reason": "기록 대조", **changes}, headers=headers or {})


def test_links_update_and_replay_with_current_assignee(desk):
    from tools.payments_demo import make_trip

    trip = make_trip(desk.conn, parties=[{"A": 1}, {"B": 1}], fares=(9000,))
    rider, other_party = (trip.people[name] for name in "AB")
    op, other_op = operator(desk), operator(desk)
    case = started(desk, op, reporter_id=rider.member)
    h = key()
    patch_links(desk, other_op, case, 403, "NOT_CASE_ASSIGNEE", call_id=rider.call)
    patch_links(desk, op, case, 422, "RECORD_OWNER_MISMATCH", call_id=other_party.call, trip_id=trip.id)
    for field in ("order_id", "share_id", "ride_id"):
        patch_links(desk, op, case, 400, "INVALID_REQUEST", call_id=rider.call, **{field: None})
    saved = patch_links(desk, op, case, headers=h, call_id=rider.call, trip_id=trip.id)
    assert {link["target_id"] for link in saved["links"]} == {rider.call, trip.id}
    assert saved == patch_links(desk, op, case, headers=h, call_id=rider.call, trip_id=trip.id)
    patch_links(desk, op, case, 409, "IDEMPOTENCY_KEY_REUSED", h, call_id=rider.call)
    patch_links(desk, op, case, 409, "VERSION_CONFLICT", call_id=None)
    assert saved == patch_links(desk, op, saved, trip_id=trip.id)
    assert get(desk, op, f"/{case['case_id']}")["links"] == saved["links"]
    next_trip = make_trip(desk.conn, parties=[{"A": 1}], fares=(8000,))
    next_rider = next_trip.people["A"]
    desk.sql("update party_members set member_id=%s where member_id=%s", rider.member, next_rider.member)
    replaced = patch_links(desk, op, saved, call_id=next_rider.call, trip_id=next_trip.id)
    cleared = patch_links(desk, op, replaced, call_id=None)
    assert cleared["links"] == [next(link for link in replaced["links"] if link["type"] == "TRIP")]
    history = events(desk, op, case)
    assert [event["type"] for event in history] == ["ASSIGN", "LINK", "LINK", "LINK"]
    logs = audits(desk, case)
    assert [log[0] for log in logs] == ["CASE_RECEIVE", "CASE_ASSIGN", "CASE_LINK", "CASE_LINK", "CASE_LINK"]
    assert [(before["links"], after["links"], after["entry_id"]) for _, _, before, after in logs[2:]] == [
        ({"call_id": None, "trip_id": None}, {"call_id": rider.call, "trip_id": trip.id}, history[1]["entry_id"]),
        ({"call_id": rider.call, "trip_id": trip.id}, {"call_id": next_rider.call, "trip_id": next_trip.id}, history[2]["entry_id"]),
        ({"call_id": next_rider.call, "trip_id": next_trip.id}, {"call_id": None, "trip_id": next_trip.id}, history[3]["entry_id"]),
    ]
    assign(desk, op, case, other_op, version=cleared["version"])
    patch_links(desk, op, case, 403, "NOT_CASE_ASSIGNEE", h, call_id=rider.call, trip_id=trip.id)


@pytest.mark.parametrize("invite_status", ["PENDING", "DECLINED", "EXPIRED"])
def test_links_requires_an_accepted_member_of_the_same_party(desk, invite_status):
    from tools.payments_demo import make_trip

    trip = make_trip(desk.conn, parties=[{"A": 1, "B": 1}], fares=(9000,))
    rider = trip.people["B"]
    op = operator(desk)
    case = started(desk, op, reporter_id=rider.member)
    desk.sql("update party_members set invite_status=%s where member_id=%s", invite_status, rider.member)
    before = audits(desk, case)

    patch_links(desk, op, case, 422, "RECORD_OWNER_MISMATCH", call_id=rider.call)

    assert get(desk, op, f"/{case['case_id']}")["version"] == case["version"]
    assert get(desk, op, f"/{case['case_id']}")["links"] == []
    assert audits(desk, case) == before


def wait_for_blocker(desk, backend_pid):
    for _ in range(250):
        if desk.sql("select 1 from pg_stat_activity where datname=current_database() and %s=any(pg_blocking_pids(pid))", backend_pid):
            return
        time.sleep(0.02)
    raise AssertionError("다른 트랜잭션이 구성원 잠금을 기다리지 않았어요")


@pytest.mark.parametrize("membership_first", [True, False])
def test_links_serializes_with_member_status_change(desk, url, monkeypatch, membership_first):
    from support import admin_cases
    from tools.payments_demo import make_trip

    trip = make_trip(desk.conn, parties=[{"A": 1, "B": 1}], fares=(9000,))
    rider = trip.people["B"]
    op = operator(desk)
    case = started(desk, op, reporter_id=rider.member)
    change_membership = "update party_members set invite_status='CANCELED' where member_id=%s"

    with ThreadPoolExecutor(2) as pool, psycopg.connect(url) as membership:
        if membership_first:
            membership.execute(change_membership, (rider.member,))
            linking = pool.submit(patch_links, desk, op, case, 422, "RECORD_OWNER_MISMATCH", call_id=rider.call)
            wait_for_blocker(desk, membership.info.backend_pid)
            membership.commit()
            linking.result(timeout=15)
        else:
            ready, resume = Event(), Event()
            backend_pids = []
            add_event = admin_cases._add_event

            async def hold_before_event(conn, *args, **kwargs):
                backend_pids.append(conn.info.backend_pid)
                ready.set()
                assert await asyncio.to_thread(resume.wait, 10)
                return await add_event(conn, *args, **kwargs)

            monkeypatch.setattr(admin_cases, "_add_event", hold_before_event)
            linking = pool.submit(patch_links, desk, op, case, call_id=rider.call)
            try:
                assert ready.wait(timeout=10)
                leaving = pool.submit(membership.execute, change_membership, (rider.member,))
                wait_for_blocker(desk, backend_pids[0])
            finally:
                resume.set()
            linking.result(timeout=15)
            leaving.result(timeout=15)
            membership.commit()

    assert desk.sql("select invite_status from party_members where member_id=%s", rider.member) == [("CANCELED",)]
    detail = get(desk, op, f"/{case['case_id']}")
    assert [link["target_id"] for link in detail["links"]] == ([] if membership_first else [rider.call])
    assert detail["version"] == case["version"] + (not membership_first)


@pytest.mark.parametrize("kind,category", [("LOST", "LOST_ITEM"), ("FOUND", "FOUND_ITEM"), ("REPORT", "NO_SHOW"), ("INQUIRY", "FARE")])
def test_links_guard_protected_trip_and_keep_ledger(desk, kind, category):
    from tools.payments_demo import make_trip

    trip = make_trip(desk.conn, parties=[{"A": 1}, {"B": 1}], fares=(9000,))
    rider, other_party = (trip.people[name] for name in "AB")
    op = operator(desk)
    case = started(desk, op, reporter_id=rider.member)
    case_id = case["case_id"]
    desk.sql("update cases set kind=%s, category=%s where case_id=%s", kind, category, case_id)
    ride = rider.ride if kind == "INQUIRY" else None
    desk.sql("insert into case_links (case_id, trip_id, ride_id, relation) values (%s,%s,%s,'TRIP')", case_id, trip.id, ride)
    if kind in ("LOST", "FOUND"):
        desk.sql("insert into lost_items (case_id, trip_id, kind, item_name) values (%s,%s,%s,'합성 우산')", case_id, trip.id, kind)
    order, = desk.sql("insert into orders (trip_party_id, policy_id, base_fare, final_fare)"
                      " select tp.trip_party_id, c.policy_id, 9000, 9000 from trip_parties tp join calls c using (call_id)"
                      " where tp.call_id=%s returning order_id", rider.call)[0]
    share, = desk.sql("insert into order_shares (order_id, ride_id, amount, effective_amount, basis)"
                      " values (%s,%s,4500,4500,'{}') returning share_id", order, rider.ride)[0]
    desk.sql("insert into case_links (case_id, order_id, share_id, relation) values (%s,%s,%s,'PAYMENT')", case_id, order, share)
    def stored():
        return (
            desk.sql("select to_jsonb(l) from case_links l where case_id=%s and relation<>'CALL' order by link_id", case_id),
            desk.sql("select to_jsonb(l) from lost_items l where case_id=%s", case_id),
            desk.sql("select to_jsonb(o) from orders o where order_id=%s", order),
            desk.sql("select to_jsonb(s) from order_shares s where share_id=%s", share),
        )
    before = stored()
    for trip_id in (None, "unrelated_trip"):
        patch_links(desk, op, case, 409, "INVALID_CASE_STATUS", trip_id=trip_id)
    patch_links(desk, op, case, 422, "RECORD_OWNER_MISMATCH", call_id=other_party.call)
    saved = patch_links(desk, op, case, call_id=rider.call, trip_id=trip.id)
    assert saved["version"] == case["version"] + 1
    assert stored() == before


def test_links_roll_back_and_serialize(desk, monkeypatch):
    from support import admin_cases
    from tools.payments_demo import make_trip

    trip = make_trip(desk.conn, parties=[{"A": 1}], fares=(9000,))
    rider = trip.people["A"]
    op = operator(desk)
    case = started(desk, op, reporter_id=rider.member)
    case_id = case["case_id"]
    verify = admin_cases._verify

    async def fail_on_exit(conn, who):
        await verify(conn, who)
        if await (await conn.execute("select 1 from case_links where case_id=%s", (case_id,))).fetchone():
            raise admin_cases.unauthorized()

    h = key()
    before_audits = audits(desk, case)
    with monkeypatch.context() as scoped:
        scoped.setattr(admin_cases, "_verify", fail_on_exit)
        patch_links(desk, op, case, 401, "UNAUTHORIZED", h, call_id=rider.call)
    assert desk.sql("select * from case_links where case_id=%s", case_id) == []
    assert desk.sql("select version from cases where case_id=%s", case_id) == [(case["version"],)]
    assert desk.sql("select * from idempotency_keys where key=%s", h["Idempotency-Key"]) == []
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN"]
    assert audits(desk, case) == before_audits

    def submit():
        return desk.client.patch(f"/api/v1/admin/cases/{case_id}/links", headers={"Authorization": f"Bearer {op['token']}"},
                                 json={"version": case["version"], "reason": "동시 접수", "trip_id": trip.id})

    with ThreadPoolExecutor(2) as pool:
        left, right = (future.result() for future in [pool.submit(submit), pool.submit(submit)])
    assert sorted([left.status_code, right.status_code]) == [200, 409]
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN", "LINK"]
    assert desk.sql("select trip_id from case_links where case_id=%s", case_id) == [(trip.id,)]


def test_links_preserve_subject_with_existing_trip(desk):
    from tools.payments_demo import make_trip

    subject = make_trip(desk.conn, parties=[{"Subject": 1}], fares=(9000,))
    linked = make_trip(desk.conn, parties=[{"Reporter": 1}], fares=(9000,))
    reporter = linked.people["Reporter"]
    op = operator(desk)
    case = started(desk, op, reporter_id=reporter.member)
    case_id = case["case_id"]
    link_id, = desk.sql("insert into case_links (case_id,trip_id,driver_id,relation) values (%s,%s,%s,'SUBJECT') returning link_id",
                       case_id, subject.id, subject.driver)[0]
    for trip_id in (linked.id, None):
        patch_links(desk, op, case, 409, "INVALID_CASE_STATUS", trip_id=trip_id)
    assert patch_links(desk, op, case, trip_id=subject.id)["version"] == case["version"]
    saved = patch_links(desk, op, case, call_id=reporter.call)
    assert [(link["type"], link["target_id"]) for link in saved["links"]] == [("CALL", reporter.call)]
    assert desk.sql("select trip_id,driver_id,relation from case_links where link_id=%s", link_id) == [(subject.id, subject.driver, "SUBJECT")]


def test_detail_hides_internal_records(desk):
    op = operator(desk)
    case = started(desk, op, original="  원문이에요.  ")
    post(desk, op, case, "notes", 201, note="내부 메모예요")
    for body, status, sent in (("보낸 답변", "SENT", "2026-12-24T13:00:00Z"), ("보내는 중", "QUEUED", None), ("못 보냄", "FAILED", None)):
        desk.sql("insert into replies (case_id, operator_id, body, status, sent_at) values (%s, %s, %s, %s, %s)", case["case_id"], op["id"], body, status, sent)
    seen = get(desk, op, f"/{case['case_id']}")
    assert set(seen) == ITEM | {"original", "reported_plate_number", "links", "replies", "reply_statuses", "resolution"}
    assert seen["reply_statuses"] == [{"reply_id": rid, "status": status, "sent_at": None} for rid, status in desk.sql(
        "select reply_id, status from replies where case_id = %s and status <> 'SENT' order by reply_id", case["case_id"])]
    assert all(body not in str(seen) for body in ("보내는 중", "못 보냄"))
    assert (seen["original"], seen["reported_plate_number"], seen["links"], seen["resolution"]) == ("원문이에요.", None, [], None)
    assert [(set(r), r["body"], r["sent_at"]) for r in seen["replies"]] == [({"reply_id", "body", "sent_at"}, "보낸 답변", "2026-12-24T13:00:00Z")]
    assert "내부 메모예요" not in str(seen)
    assert [set(e) for e in events(desk, op, case)] == [EVENT] * 2
    get(desk, op, "/case_none", 404, "CASE_NOT_FOUND")
    get(desk, op, "/case_none/events", 404, "CASE_NOT_FOUND")
    get(desk, op, "/a%00", 400, "INVALID_REQUEST")


def test_permission(desk):
    op, reviewer = operator(desk), operator(desk, "DRIVER_REVIEWER")
    case = started(desk, op)
    get(desk, reviewer, "", 403, "PERMISSION_DENIED")
    get(desk, reviewer, f"/{case['case_id']}", 403, "PERMISSION_DENIED")
    get(desk, reviewer, f"/{case['case_id']}/events", 403, "PERMISSION_DENIED")
    get(desk, reviewer, f"/{case['case_id']}/replies/reply_1", 403, "PERMISSION_DENIED")
    receive(desk, reviewer, 403, "PERMISSION_DENIED")
    for action in ("assignments", "notes", "notes/evt_1/corrections", "replies", "resolution", "reopen"):
        post(desk, reviewer, case, action, 403, "PERMISSION_DENIED")
        desk("POST", f"/admin/cases/{case['case_id']}/{action}", None, 401, "UNAUTHORIZED", json={})
    desk("GET", "/admin/cases", None, 401, "UNAUTHORIZED")
    desk.sql("update admin_sessions set revoked_at = now() where admin_session_id = %s", op["session"])
    get(desk, op, "", 401, "UNAUTHORIZED")


def test_assign_and_transfer(desk):
    first, second, admin = operator(desk), operator(desk), operator(desk, "ADMIN")
    case, h = receive(desk, admin), key()
    done = assign(desk, admin, case, first, headers=h, reason="요금 담당")
    assert done == {"case_id": case["case_id"], "assignee_id": first["id"], "status": "IN_PROGRESS", "version": 2}
    assert assign(desk, admin, case, first, headers=h, reason="요금 담당") == done
    assign(desk, admin, case, second, 1, 409, "VERSION_CONFLICT")
    assign(desk, admin, case, second, 2, 403, "NOT_CASE_ASSIGNEE")
    assign(desk, admin, case, admin, 2, 403, "NOT_CASE_ASSIGNEE")
    assign(desk, first, case, first, 2, 409, "ALREADY_ASSIGNED")
    assert assign(desk, first, case, second, 2, reason="휴가")["version"] == 3
    assert desk.sql("select operator_id, reason from case_events where case_id = %s and type = 'ASSIGN' order by occurred_at", case["case_id"]) \
        == [(admin["id"], "요금 담당"), (first["id"], "휴가")]
    entries = [e["entry_id"] for e in events(desk, first, case)]
    assert audits(desk, case)[1:] == [
        ("CASE_ASSIGN", admin["id"], {"status": "RECEIVED", "assignee_id": None, "version": 1},
         {"status": "IN_PROGRESS", "assignee_id": first["id"], "version": 2, "entry_id": entries[0]}),
        ("CASE_ASSIGN", first["id"], {"status": "IN_PROGRESS", "assignee_id": first["id"], "version": 2},
         {"status": "IN_PROGRESS", "assignee_id": second["id"], "version": 3, "entry_id": entries[1]})]
    post(desk, second, case, "resolution", evidence="영수증", result="안내", version=3)
    assign(desk, second, case, first, 4, 409, "INVALID_CASE_STATUS")


def test_assignee_must_be_able_to_work(desk):
    op, reviewer, gone = operator(desk), operator(desk, "DRIVER_REVIEWER"), operator(desk)
    desk.sql("update operators set status = 'DISABLED' where operator_id = %s", gone["id"])
    case = receive(desk, op)
    for to in (reviewer, gone, {"id": "op_none"}):
        assign(desk, op, case, to, 1, 422, "ASSIGNEE_NOT_AVAILABLE")
    for bad in ({"reason": " "}, {"version": "1"}, {"version": 0}, {"assignee_id": ""}, {"extra": 1}):
        post(desk, op, case, "assignments", 400, "INVALID_REQUEST", **{"assignee_id": op["id"], "reason": "담당", "version": 1, **bad})
    assert events(desk, op, case) == []


@pytest.mark.parametrize("change", ["status = 'DISABLED'", "role = 'DRIVER_REVIEWER'"])
def test_take_over_only_from_unavailable_assignee(desk, change):
    old, me, third = operator(desk), operator(desk), operator(desk)
    case = started(desk, old)
    assign(desk, me, case, me, 2, 403, "NOT_CASE_ASSIGNEE")
    desk.sql(f"update operators set {change} where operator_id = %s", old["id"])
    assign(desk, me, case, third, 2, 403, "NOT_CASE_ASSIGNEE")
    assert assign(desk, me, case, me, 2)["assignee_id"] == me["id"]


def test_transfer_at_once(desk):
    op, rivals = operator(desk), [operator(desk), operator(desk)]
    case = started(desk, op)

    def send(to):
        return desk.client.post(f"/api/v1/admin/cases/{case['case_id']}/assignments", json={"assignee_id": to["id"], "reason": "이관", "version": 2},
                                headers={**key(), "Authorization": f"Bearer {op['token']}"}).json()["error"]
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, rivals), key=str) == [None, "VERSION_CONFLICT"]
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN", "ASSIGN"]
    assert get(desk, op, f"/{case['case_id']}")["version"] == 3


def test_same_key_at_once(desk):
    op, (reporter, _), h = operator(desk), member(desk), key()

    def send(_):
        return desk.client.post("/api/v1/admin/cases", json=case_body(reporter), headers={**h, "Authorization": f"Bearer {op['token']}"}).json()["data"]
    with ThreadPoolExecutor(3) as pool:
        made = list(pool.map(send, range(3)))
    assert made[0] and made == [made[0]] * 3
    assert desk.sql("select count(*) from cases where member_id = %s", reporter) == [(1,)]


def test_notes_and_corrections(desk):
    op, next_op, h, h2 = operator(desk), operator(desk), key(), key()
    case, other = started(desk, op), started(desk, op)
    note = post(desk, op, case, "notes", 201, headers=h, note="  처음 메모 ")
    assert set(note) == EVENT and (note["type"], note["note"], note["operator_id"], note["previous_entry_id"]) == ("NOTE", "처음 메모", op["id"], None)
    assert post(desk, op, case, "notes", 201, headers=h, note="  처음 메모 ") == note
    path = f"notes/{note['entry_id']}/corrections"
    fixed = post(desk, op, case, path, 201, headers=h2, note="고친 메모", reason="오타")
    assert (fixed["type"], fixed["note"], fixed["previous_entry_id"]) == ("NOTE_CORRECTION", "고친 메모", note["entry_id"])
    assert [e for e in events(desk, op, case) if e["type"] != "ASSIGN"] == [note, fixed]
    assert get(desk, op, f"/{case['case_id']}")["version"] == 2
    assert [a[2:] for a in audits(desk, case)[2:]] == [(None, {"entry_id": note["entry_id"]}), ({"entry_id": note["entry_id"]}, {"entry_id": fixed["entry_id"]})]

    post(desk, op, other, path, 404, "NOTE_NOT_FOUND", note="다른 문의", reason="오타")
    for entry in (fixed["entry_id"], events(desk, op, case)[0]["entry_id"], "evt_none"):
        post(desk, op, case, f"notes/{entry}/corrections", 404, "NOTE_NOT_FOUND", note="고침", reason="오타")
    for bad in ({"note": " ", "reason": "오타"}, {"note": "고침", "reason": " "}, {"note": "고침"}, {"note": "고침", "reason": "오타", "version": 2}):
        post(desk, op, case, path, 400, "INVALID_REQUEST", **bad)
    post(desk, op, case, "notes", 400, "INVALID_REQUEST", note=" ")
    post(desk, next_op, case, "notes", 403, "NOT_CASE_ASSIGNEE", note="남의 문의")

    assign(desk, op, case, next_op, 2)
    before = events(desk, op, case)
    post(desk, op, case, "notes", 403, "NOT_CASE_ASSIGNEE", headers=h, note="  처음 메모 ")
    post(desk, op, case, path, 403, "NOT_CASE_ASSIGNEE", headers=h2, note="고친 메모", reason="오타")
    post(desk, op, case, path, 403, "NOT_CASE_ASSIGNEE", note="새 정정", reason="오타")
    assert events(desk, op, case) == before
    post(desk, next_op, case, path, 201, note="새 담당자의 정정", reason="보완")


def test_resolve_and_reopen(desk):
    op, other, h, h2 = operator(desk), operator(desk), key(), key()
    case = started(desk, op)
    for bad in ({}, {"evidence": "영수증"}, {"result": "안내"}, {"evidence": " ", "result": "안내"}, {"evidence": "영수증", "result": None}):
        post(desk, op, case, "resolution", 400, "RESOLUTION_REQUIRED", version=2, **bad)
    post(desk, op, case, "resolution", 400, "INVALID_REQUEST", evidence="영수증", result="안내")
    first = {"evidence": "영수증", "result": "요금 안내", "version": 2}
    post(desk, other, case, "resolution", 403, "NOT_CASE_ASSIGNEE", **first)
    post(desk, op, case, "resolution", 409, "VERSION_CONFLICT", **{**first, "version": 1})
    post(desk, op, case, "reopen", 409, "INVALID_CASE_STATUS", reason="재문의", version=2)
    done = post(desk, op, case, "resolution", headers=h, **first)
    assert {k: done[k] for k in ("case_id", "status", "version")} == {"case_id": case["case_id"], "status": "RESOLVED", "version": 3}
    assert set(done) == {"case_id", "status", "version", "resolved_at"}
    assert post(desk, op, case, "resolution", headers=h, **first) == done
    post(desk, op, case, "resolution", 409, "INVALID_CASE_STATUS", **{**first, "version": 3})
    post(desk, op, case, "notes", 409, "INVALID_CASE_STATUS", note="늦은 메모")
    kept = {"evidence": "영수증", "result": "요금 안내", "resolved_at": done["resolved_at"]}
    assert get(desk, op, f"/{case['case_id']}")["resolution"] == kept

    post(desk, other, case, "reopen", 403, "NOT_CASE_ASSIGNEE", reason="재문의", version=3)
    post(desk, op, case, "reopen", 409, "VERSION_CONFLICT", reason="재문의", version=2)
    post(desk, op, case, "reopen", 400, "INVALID_REQUEST", reason=" ", version=3)
    again = post(desk, op, case, "reopen", headers=h2, reason="재문의", version=3)
    assert again == {"case_id": case["case_id"], "status": "IN_PROGRESS", "version": 4}
    assert post(desk, op, case, "reopen", headers=h2, reason="재문의", version=3) == again
    post(desk, op, case, "reopen", 409, "VERSION_CONFLICT", reason="재문의", version=3)
    seen = get(desk, op, f"/{case['case_id']}")
    assert (seen["status"], seen["assignee_id"], seen["resolution"]) == ("IN_PROGRESS", op["id"], kept)
    post(desk, op, case, "resolution", evidence="통화 기록", result="다시 안내", version=4)
    assert get(desk, op, f"/{case['case_id']}")["resolution"]["result"] == "다시 안내"
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN", "RESOLVE", "REOPEN", "RESOLVE"]
    assert desk.sql("select evidence, result from case_events where case_id = %s and type = 'RESOLVE' order by occurred_at", case["case_id"]) \
        == [("영수증", "요금 안내"), ("통화 기록", "다시 안내")]
    assert [(a[0], a[2]["status"], a[3]["status"], a[3]["version"]) for a in audits(desk, case)[2:]] == [
        ("CASE_RESOLVE", "IN_PROGRESS", "RESOLVED", 3), ("CASE_REOPEN", "RESOLVED", "IN_PROGRESS", 4), ("CASE_RESOLVE", "IN_PROGRESS", "RESOLVED", 5)]


def test_audit_has_no_original_text(desk):
    op = operator(desk)
    case = started(desk, op, original="비밀원문")
    note = post(desk, op, case, "notes", 201, note="비밀메모")
    post(desk, op, case, f"notes/{note['entry_id']}/corrections", 201, note="비밀정정", reason="비밀사유")
    post(desk, op, case, "resolution", evidence="비밀근거", result="비밀결과", version=2)
    post(desk, op, case, "reopen", reason="비밀재개", version=3)
    logs = desk.sql("select * from audit_logs where target_key = %s", case["case_id"])
    assert len(logs) == 6 and "비밀" not in str(logs)


@pytest.mark.parametrize("table, change, status, error", [
    ("admin_sessions", "revoked_at = now()", 401, "UNAUTHORIZED"),
    ("admin_sessions", "expires_at = now()", 401, "UNAUTHORIZED"),
    ("admin_sessions", "status = 'UNAUTHENTICATED'", 401, "UNAUTHORIZED"),
    ("operators", "status = 'DISABLED'", 401, "UNAUTHORIZED"),
    ("operators", "role = 'DRIVER_REVIEWER'", 403, "PERMISSION_DENIED"),
])
@pytest.mark.parametrize("reading", [True, False])
def test_access_lost_while_waiting_for_case(desk, url, table, change, status, error, reading):
    op, watcher = operator(desk), operator(desk)
    case = started(desk, op)

    def send():
        if reading:
            return get(desk, op, f"/{case['case_id']}", status, error)
        return post(desk, op, case, "resolution", status, error, key(), evidence="영수증", result="안내", version=2)
    while_locked(desk, url, "select 1 from cases where case_id = %s for update", (case["case_id"],), send,
                 lambda: desk.sql(f"update {table} set {change} where operator_id = %s", op["id"]))
    assert [e["type"] for e in events(desk, watcher, case)] == ["ASSIGN"]


def test_session_expires_while_waiting_for_key(desk, url):
    op, (reporter, _), h = operator(desk, seconds=3), member(desk), key()
    value = uuid.UUID(h["Idempotency-Key"])
    while_locked(desk, url, "insert into idempotency_keys (user_id, key, request_hash) values (%s, %s, 'x')", (op["id"], value),
                 lambda: receive(desk, op, 401, "UNAUTHORIZED", headers=h, reporter_id=reporter),
                 lambda: desk.sql("select pg_sleep_until(expires_at) from admin_sessions where admin_session_id = %s", op["session"]))
    assert desk.sql("select count(*) from cases where member_id = %s", reporter) == [(0,)]
    assert desk.sql("select count(*) from idempotency_keys where key = %s", value) == [(0,)]


def test_new_assignee_disabled_while_waiting(desk, url):
    op, to = operator(desk), operator(desk)
    case = started(desk, op)
    while_locked(desk, url, "select 1 from cases where case_id = %s for update", (case["case_id"],),
                 lambda: assign(desk, op, case, to, 2, 422, "ASSIGNEE_NOT_AVAILABLE"),
                 lambda: desk.sql("update operators set status = 'DISABLED' where operator_id = %s", to["id"]))
    assert get(desk, op, f"/{case['case_id']}")["assignee_id"] == op["id"]


def reply(desk, op, case, status=202, error=None, headers=None, body="확인하고 안내드릴게요."):
    return post(desk, op, case, "replies", status, error, headers or key(), body=body)


def replies(desk, case):
    return desk.sql("select reply_id, operator_id, body, status, sent_at from replies where case_id = %s", case["case_id"])


@pytest.mark.parametrize("reporter_type, reporter", [("CUSTOMER", member), ("DRIVER", driver)])
def test_reply_is_queued_once_and_keeps_the_case(desk, reporter_type, reporter):
    op, h = operator(desk), key()
    case = started(desk, op, reporter_type=reporter_type, reporter_id=reporter(desk)[0])
    before = get(desk, op, f"/{case['case_id']}")
    made = reply(desk, op, case, headers=h, body="  비밀답변 ")
    assert made == {"reply_id": made["reply_id"], "case_id": case["case_id"], "body": "비밀답변", "status": "QUEUED", "sent_at": None}
    assert replies(desk, case) == [(made["reply_id"], op["id"], "비밀답변", "QUEUED", None)]
    assert before["reply_statuses"] == []
    assert get(desk, op, f"/{case['case_id']}") == {
        **before, "reply_statuses": [{"reply_id": made["reply_id"], "status": "QUEUED", "sent_at": None}]}

    history = events(desk, op, case)
    assert [(e["type"], e["operator_id"], e["note"]) for e in history] == [("ASSIGN", op["id"], None), ("REPLY", op["id"], None)]
    assert audits(desk, case)[-1] == ("CASE_REPLY", op["id"], None, {"reply_id": made["reply_id"], "entry_id": history[1]["entry_id"]})
    assert "비밀답변" not in str(desk.sql("select * from audit_logs where target_key = %s", case["case_id"]))

    desk.sql("update replies set status = 'SENT', sent_at = '2026-12-24T13:00:00Z' where reply_id = %s", made["reply_id"])
    assert reply(desk, op, case, headers=h, body="  비밀답변 ") == made  # 그사이 보냈어도 처음 결과를 그대로 준다
    reply(desk, op, case, 409, "IDEMPOTENCY_KEY_REUSED", h, "다른 답변")
    other = started(desk, op)
    reply(desk, op, other, 409, "IDEMPOTENCY_KEY_REUSED", h, "  비밀답변 ")
    assert (len(replies(desk, case)), replies(desk, other)) == (1, [])
    assert events(desk, op, case) == history


def test_reply_checks_current_assignee_before_key(desk):
    op, next_op, h = operator(desk), operator(desk), key()
    case = receive(desk, op)
    reply(desk, op, case, 403, "NOT_CASE_ASSIGNEE")
    assign(desk, op, case, op)
    made = reply(desk, op, case, headers=h)
    reply(desk, next_op, case, 403, "NOT_CASE_ASSIGNEE")
    assign(desk, op, case, next_op, 2)
    reply(desk, op, case, 403, "NOT_CASE_ASSIGNEE", h)
    reply(desk, op, case, 403, "NOT_CASE_ASSIGNEE", h, "다른 답변")  # 키를 먼저 봤다면 409다
    assert [r[0] for r in replies(desk, case)] == [made["reply_id"]]
    assign(desk, next_op, case, op, 3)
    assert reply(desk, op, case, headers=h) == made


def test_reply_to_resolved_case(desk):
    op = operator(desk)
    case = started(desk, op)
    post(desk, op, case, "resolution", evidence="영수증", result="안내", version=2)
    reply(desk, op, case)
    seen = get(desk, op, f"/{case['case_id']}")
    assert (seen["status"], seen["version"], len(replies(desk, case))) == ("RESOLVED", 3, 1)


def test_reply_errors(desk):
    op = operator(desk)
    case = started(desk, op)
    for bad in ({}, {"body": None}, {"body": " "}, {"body": "가\x00"}, {"body": "가" * 2001}, {"body": "답변", "version": 2},
                {"body": "답변", "recipient_id": case["reporter_id"]}):
        post(desk, op, case, "replies", 400, "INVALID_REQUEST", key(), **bad)
    for headers in ({}, {"Idempotency-Key": "not-uuid"}):
        post(desk, op, case, "replies", 400, "INVALID_REQUEST", headers, body="답변")
    reply(desk, op, {"case_id": "case_none"}, 404, "CASE_NOT_FOUND")
    assert replies(desk, case) == []
    assert len(reply(desk, op, case, body="가" * 2000)["body"]) == 2000


def test_reply_rolls_back_with_its_key(desk, monkeypatch):
    from support import admin_cases
    op, h = operator(desk), key()
    case = started(desk, op)

    async def broken(*args, **kw):
        raise RuntimeError("감사 저장 실패")
    with monkeypatch.context() as scoped:
        scoped.setattr(admin_cases, "audit", broken)
        reply(desk, op, case, 500, "INTERNAL_SERVER_ERROR", h)
    assert replies(desk, case) == []
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN"]
    assert desk.sql("select count(*) from idempotency_keys where key = %s", uuid.UUID(h["Idempotency-Key"])) == [(0,)]
    reply(desk, op, case, headers=h)
    assert len(replies(desk, case)) == 1


def test_reply_with_same_key_at_once(desk):
    op, h = operator(desk), key()
    case = started(desk, op)
    with ThreadPoolExecutor(3) as pool:
        made = list(pool.map(lambda _: reply(desk, op, case, headers=h), range(3)))
    assert made == [made[0]] * 3
    assert [r[0] for r in replies(desk, case)] == [made[0]["reply_id"]]
    assert [e["type"] for e in events(desk, op, case)] == ["ASSIGN", "REPLY"]


def test_reply_is_not_saved_when_logged_out_while_waiting(desk, url):
    op = operator(desk)
    case = started(desk, op)
    while_locked(desk, url, "select 1 from cases where case_id = %s for update", (case["case_id"],),
                 lambda: reply(desk, op, case, 401, "UNAUTHORIZED"),
                 lambda: desk.sql("update admin_sessions set revoked_at = now() where admin_session_id = %s", op["session"]))
    assert replies(desk, case) == []


def test_reply_status(desk):
    """자동으로 만들지 않는 FAILED도 기존 상태 조회에서 읽을 수 있다."""
    op, reader = operator(desk), operator(desk)
    case, other = started(desk, op), started(desk, op)
    for status, sent in (("QUEUED", None), ("SENT", "2026-12-24T13:00:00Z"), ("FAILED", None)):
        reply_id, = desk.sql("insert into replies (case_id, operator_id, body, status, sent_at) values (%s, %s, '답변', %s, %s) returning reply_id",
                             case["case_id"], op["id"], status, sent)[0]
        for who in (op, reader):
            assert get(desk, who, f"/{case['case_id']}/replies/{reply_id}") == {"reply_id": reply_id, "status": status, "sent_at": sent}
        for path in (f"/{other['case_id']}/replies/{reply_id}", f"/{case['case_id']}/replies/reply_none", f"/case_none/replies/{reply_id}"):
            get(desk, op, path, 404, "REPLY_NOT_FOUND")
    desk.sql("update admin_sessions set revoked_at = now() where admin_session_id = %s", reader["session"])
    get(desk, reader, f"/{case['case_id']}/replies/{reply_id}", 401, "UNAUTHORIZED")
    get(desk, reader, f"/{case['case_id']}", 401, "UNAUTHORIZED")


def test_reply_snapshot_during_delivery_and_after_transfer(desk, url):
    from support.reply_delivery import Sweep, deliver_one
    op, other = operator(desk), operator(desk)
    case = started(desk, op)
    rid = reply(desk, op, case, body="인계 전 답변")["reply_id"]
    assign(desk, op, case, other, 2)
    post(desk, other, case, "resolution", evidence="확인", result="완료", version=3)
    history, log = events(desk, other, case), audits(desk, case)
    path = f"/{case['case_id']}"
    before = get(desk, other, path)
    assert before["replies"] == [] and before["reply_statuses"] == [{"reply_id": rid, "status": "QUEUED", "sent_at": None}]

    async def deliver():
        async with await psycopg.AsyncConnection.connect(url) as conn:
            async with conn.transaction():
                # 같은 모듈의 다른 시험에서 남긴 접수는 잠금으로 제외한다.
                assert await deliver_one(conn, Sweep(end=rid))
                assert get(desk, other, path) == before

    with psycopg.connect(url) as locks:
        locks.execute("select reply_id from replies where status = 'QUEUED' and reply_id <> %s for update", (rid,))
        asyncio.run(deliver())
    sent = get(desk, other, f"{path}/replies/{rid}")
    assert sent["status"] == "SENT" and sent["sent_at"]
    assert get(desk, other, path) == {**before, "reply_statuses": [], "replies": [
        {"reply_id": rid, "body": "인계 전 답변", "sent_at": sent["sent_at"]}]}
    assert (events(desk, other, case), audits(desk, case)) == (history, log)
    desk.sql("update operators set role = 'DRIVER_REVIEWER' where operator_id = %s", other["id"])
    get(desk, other, path, 403, "PERMISSION_DENIED")
    get(desk, other, f"{path}/replies/{rid}", 403, "PERMISSION_DENIED")
