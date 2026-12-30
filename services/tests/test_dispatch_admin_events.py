"""#284 운영자 배차 이력. 단위 테스트는 조회 결과를 넣고, DB 사례는 Postgres가 있는 CI에서 돈다."""
import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_dispatch_admin import dsn, run, w  # noqa: F401

from core import auth, http, permissions
from core.auth import create_token
from dispatch import admin, admin_api, reregistration

T0 = datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc)
KEYS = {"proposal_id", "attempt_no", "kind", "actor", "reason", "occurred_at", "created_at", "notified_at", "version"}
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def row(item="dev_1", pickup_name="동문 승차장", pickup_at=T0, **changes):
    values = {"proposal_id": "P-1", "attempt_no": None, "kind": "HELD", "actor": "SYSTEM", "reason": None, "occurred_at": T0,
              "notified_at": None, "item_id": item, "version": 1} | changes
    return (*values.values(), pickup_name, pickup_at)


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    async def fetchone(self):
        return self.rows[0]

    async def fetchall(self):
        return self.rows


class Conn:
    """페이지 조회와 인증·권한 확인에만 답한다."""
    def __init__(self, state):
        self.state = state

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query, values=None):
        self.state["queries"].append((query, list(values or ())))
        if query.startswith("select count(*)"):
            return Cursor([(self.state["total"],)])
        if "from operators" in query and "admin_sessions" not in query:
            return Cursor([(self.state["role"],)])
        if "admin_sessions" in query:
            return Cursor([(1,)])
        return Cursor(self.state["rows"])


@pytest.fixture
def state(monkeypatch):
    data = {"rows": [row()], "total": 1, "role": "ADMIN", "queries": [], "audits": [], "rides": []}

    async def rides(conn, query, *values):
        assert query == admin.CONFIRMED_RIDES and values == ("C-1",)
        return data["rides"]

    monkeypatch.setattr(admin.repo, "rows", rides)

    async def found(conn, query, *values):
        return None if values[0] == "none" else {"?column?": 1}

    async def audit(conn, *args):
        data["audits"].append(args)

    monkeypatch.setattr(admin.repo, "row", found)
    monkeypatch.setattr(admin, "audit", audit)
    monkeypatch.setattr(permissions, "audit", audit)
    return data


def events(state, call_id="C-1", **kw):
    return asyncio.run(admin.dispatch_events(Conn(state), "OP-1", call_id, **kw))


def history(state, **kw):
    return asyncio.run(admin.read_history(Conn(state), "C-1", kw.get("page", 1), kw.get("size", 20)))


def test_history_carries_the_recorded_pickup_of_each_proposal(state):
    state["rows"] = [row(), row("dev_2", pickup_name=None, pickup_at=T0 + timedelta(minutes=5), proposal_id="P-2")]
    first, second = history(state)["items"]
    assert (first["pickup_name"], first["pickup_at"]) == ("동문 승차장", "2026-12-29T04:00:00Z")
    assert (second["proposal_id"], second["pickup_name"], second["pickup_at"]) == ("P-2", None, "2026-12-29T04:05:00Z")


def test_an_event_without_a_linked_proposal_stays(state):
    state["rows"] = [row(pickup_name=None, pickup_at=None)]
    item, = history(state)["items"]
    assert (item["kind"], item["pickup_name"], item["pickup_at"]) == ("HELD", None, None)


def ride(proposal="P-501", call_status="CONFIRMED", trip_status="ASSIGNED", left=None, no=1, minutes=0,
         proposal_status="CONFIRMED"):
    return {"proposal_id": proposal, "call_status": call_status, "trip_status": trip_status, "left_at": left,
            "proposal_status": proposal_status, "assigned_at": T0 + timedelta(minutes=minutes), "trip_no": no}


def test_response_carries_the_grounded_fields(state):
    state["rides"] = [ride()]
    conn = Conn(state)
    out = asyncio.run(admin.dispatch_events(conn, "OP-1", "C-1"))
    item, = out["items"]
    assert set(item) == KEYS | {"pickup_name", "pickup_at"} and item["pickup_at"] == "2026-12-29T04:00:00Z"
    assert out["valid_proposal_id"] == "P-501"
    assert state["audits"] == [("OP-1", "DISPATCH_EVENTS_READ", None, "CALL", "C-1")]
    assert conn.state["queries"][0][0] == "set transaction isolation level repeatable read"


def test_fields_without_evidence_are_left_out_and_the_event_stays(state):
    state["rows"] = [row(pickup_name=None), row("dev_2", pickup_name=None, pickup_at=None)]
    out = events(state)
    assert [set(i) - KEYS for i in out["items"]] == [{"pickup_at"}, set()]
    assert "valid_proposal_id" not in out


@pytest.mark.parametrize("found, expected", [
    ([ride(), ride("P-502", proposal_status="DRIVER_PENDING", minutes=5, no=2)], "P-501"),
    ([ride("P-OLD", no=1), ride("P-NEW", no=2)], "P-NEW"),
    ([ride(call_status="BOARDED", trip_status="IN_PROGRESS")], "P-501"),
    ([ride(call_status="COMPLETED", trip_status="IN_PROGRESS")], "P-501"),
    ([ride(call_status="COMPLETED", trip_status="INTERRUPTED")], "P-501"),
    ([ride(left=T0)], None),
    ([ride(trip_status="CANCELED")], None),
    ([ride(call_status="REQUESTED")], None),
    ([ride(call_status="CANCELED", trip_status="CANCELED", left=T0)], None),
    ([ride(call_status="NO_SHOW")], None),
    ([], None),
])
def test_valid_proposal_is_the_confirmed_one_still_in_force(state, found, expected):
    state["rides"] = found
    assert events(state).get("valid_proposal_id") == expected


def test_response_names_the_requested_call_even_on_an_empty_page(state):
    state["rows"], state["total"] = [], 0
    out = events(state, page=4)
    assert (out["call_id"], out["items"]) == ("C-1", []) and "valid_proposal_id" not in out


def test_every_page_names_the_same_valid_proposal(state):
    state["rides"], state["total"] = [ride()], 3
    assert {events(state, page=n, size=1)["valid_proposal_id"] for n in (1, 3, 9)} == {"P-501"}


def test_pages_keep_the_total_and_a_stable_order(state):
    state["total"] = 7
    out = events(state, page=3, size=2)
    assert (out["total_count"], out["page"], out["size"]) == (7, 3, 2)
    (count, counted), (page, values) = state["queries"][1:]
    assert "order by occurred_at, item_id limit %s offset %s" in page and values == ["C-1", "C-1", "C-1", 2, 4]
    assert counted == ["C-1", "C-1", "C-1"] and count.count("%s") == len(counted) and page.count("%s") == len(values)


def test_pickup_comes_only_from_records_of_that_proposal():
    query = " ".join(admin.HISTORY.split())
    assert "payload->'pickup'->>'name'" in query and "e.payload->>'proposal_id' = o.proposal_id" in query
    assert "left join" in query and "where o.call_id = %s" in query
    assert not [t for t in ("zones", "bays", "reservations", "active_proposal_id", "final_proposal_id") if t in query]


@pytest.mark.parametrize("kw", [{"page": 0}, {"size": 0}, {"size": 101}])
def test_bad_page_is_not_audited(state, kw):
    with pytest.raises(ValueError):
        events(state, **kw)
    assert state["audits"] == []


def test_route_keeps_the_keys_permissions_and_missing_call(state, monkeypatch):
    class Pool:
        @asynccontextmanager
        async def connection(self):
            yield Conn(state)

    for module in (auth, permissions, admin_api):
        monkeypatch.setattr(module, "db", Pool())
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret")
    app = FastAPI()
    http.install(app)
    app.include_router(admin_api.router)
    headers = {"Authorization": f"Bearer {create_token('admin', 'OP-1', 'S-1', timedelta(hours=1))[0]}"}
    with TestClient(app) as client:
        def get(call_id="C-1", **kw):
            res = client.get(f"/api/v1/admin/calls/{call_id}/dispatch-events", **kw)
            return res.status_code, res.json()

        status, body = get(headers=headers)
        assert status == 200 and set(body["data"]["items"][0]) == KEYS | {"pickup_name", "pickup_at"}
        assert get()[0] == 401
        status, body = get("none", headers=headers)
        assert (status, body["error"]) == (404, "CALL_NOT_FOUND")
        assert [a[1] for a in state["audits"]] == ["DISPATCH_EVENTS_READ"]
        monkeypatch.setitem(permissions.PERMISSIONS, "ADMIN", [])
        status, body = get(headers=headers)
        assert (status, body["error"]) == (403, "PERMISSION_DENIED")


def record(w, proposal, name, call_id=None):
    payload = json.dumps({"proposal_id": proposal, "pickup": {"name": name}}, ensure_ascii=False)
    w.add("outbox", event_type="dispatch.assigned" if call_id else "dispatch.requested",
          entity_kind="CALL" if call_id else "SHIFT", entity_key=call_id or "S-V1", payload=payload)


def replaced(w):
    """C-1042의 옛 제안(거절·해제)을 하나 더 만든다. 지금 제안과 지점·시각이 다르다."""
    old = w.add("proposals", shift_id="S-V1", pickup_at=w.at("13:10:00"), expires_at=w.at("13:02:00"), status="CLOSED",
                route_plan="{}", entrance="동문", close_reason="REP_REJECTED")
    w.add("offer_parties", proposal_id=old, call_id="C-1042", solo_est=1, pooled_est=1, detour=0, wait=0)
    for kind in ("HELD", "REP_REJECTED", "RELEASED"):
        w.add("dispatch_events", proposal_id=old, call_id="C-1042", kind=kind, actor="SYSTEM", version=1,
              created_at=w.at("13:01:00"))
    return old


def read(w, page=1, size=20):
    return run(w, lambda conn, _operator: admin.read_history(conn, "C-1042", page, size))  # run은 운영자 ID를 끼워 넣는다


@needs_db
def test_each_proposal_keeps_its_own_recorded_pickup(w):  # noqa: F811
    old = replaced(w)
    record(w, old, "옛 승차장", "C-1042")
    record(w, w.proposal, "새 승차장")
    record(w, w.proposal, "새 승차장", "C-1042")
    w.sql("update zones set name = '바뀐 이름'")
    out = read(w)
    shown = {(i["proposal_id"], i["pickup_name"], i["pickup_at"]) for i in out["items"]}
    assert shown == {(old, "옛 승차장", w.z("13:10:00")), (w.proposal, "새 승차장", w.z("13:14:00"))}
    assert out["total_count"] == len(out["items"]) == 6


@needs_db
def test_missing_record_and_another_calls_record_leave_the_name_empty(w):  # noqa: F811
    record(w, w.proposal, "상대 호출 기록", "C-1043")
    out = read(w)
    assert out["total_count"] == 3
    assert {(i["pickup_name"], i["pickup_at"]) for i in out["items"]} == {(None, w.z("13:14:00"))}


@needs_db
def test_same_time_events_split_into_pages_without_overlap(w):  # noqa: F811
    replaced(w)
    pages = [read(w, page=n, size=2) for n in (1, 2, 3)]
    assert [p["total_count"] for p in pages] == [6, 6, 6]
    items = [i for p in pages for i in p["items"]]
    assert items == read(w)["items"] and len(items) == 6
    assert [i["occurred_at"] for i in items] == sorted(i["occurred_at"] for i in items)


@needs_db
def test_a_pending_change_does_not_replace_the_confirmed_proposal(w):  # noqa: F811
    w.sql("update proposals set status = 'CONFIRMED' where proposal_id = %s", w.proposal)
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=w.proposal, plate_shown="서울 배차 V1")
    w.add("trip_parties", trip_id=trip, accepted_proposal_id=w.proposal, call_id="C-1042", pin_ref="x")
    change = w.add("proposals", shift_id="S-V1", pickup_at=w.at("13:20:00"), expires_at=w.at("13:10:00"), status="DRIVER_PENDING",
                   kind="CHANGE", route_plan="{}", entrance="동문")
    w.add("offer_parties", proposal_id=change, call_id="C-1042", solo_est=1, pooled_est=1, detour=0, wait=0)
    w.add("dispatch_events", proposal_id=change, call_id="C-1042", kind="HELD", actor="SYSTEM", version=1,
          created_at=w.at("13:09:00"))
    # 확정 호출은 active_proposal_id를 둘 수 없다. 502는 제안·offer·사건으로만 남는다
    w.sql("update calls set status = 'CONFIRMED', active_proposal_id = null where call_id = 'C-1042'")
    pages = [run(w, admin.dispatch_events, "C-1042", page=n, size=2) for n in (1, 2, 3)]
    assert [p["valid_proposal_id"] for p in pages] == [w.proposal] * 3


def release_record(w, proposal, at):
    w.add("dispatch_events", proposal_id=proposal, call_id="C-1042", kind="CALL_RELEASED", actor="SYSTEM", version=1, reason="3",
          created_at=w.at(at), notified_at=w.at(at))


def test_the_internal_release_record_is_dropped_before_counting_and_paging():
    events_source = " ".join(admin.HISTORY.split()).split("union all")[0]
    assert "from dispatch_events where call_id = %s and kind <> 'CALL_RELEASED'" in events_source


def test_the_filtered_kind_is_the_one_reregistration_writes():
    assert f"kind <> '{reregistration.RELEASED}'" in admin.HISTORY


@needs_db
def test_release_records_change_neither_the_items_nor_the_total_nor_the_pages(w):  # noqa: F811
    old = replaced(w)
    before = read(w)
    pages = [read(w, page=n, size=2) for n in (1, 2, 3)]
    for proposal, at in ((old, "12:59:00"), (old, "13:01:00"), (w.proposal, "13:30:00")):  # 맨 앞, 같은 시각, 맨 뒤
        release_record(w, proposal, at)
    after = read(w)
    assert after == before and after["total_count"] == 6
    assert [read(w, page=n, size=2) for n in (1, 2, 3)] == pages
    assert read(w, page=4, size=2)["items"] == []
    assert {"RELEASED", "REP_REJECTED", "HELD"} <= {i["kind"] for i in after["items"]}


@needs_db
def test_a_call_with_only_a_release_record_has_an_empty_history(w):  # noqa: F811
    w.sql("delete from dispatch_events where call_id = 'C-1042'")
    w.sql("delete from driver_requests where proposal_id = %s", w.proposal)
    release_record(w, w.proposal, "13:01:00")
    out = read(w)
    assert (out["items"], out["total_count"]) == ([], 0)
