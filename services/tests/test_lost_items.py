import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import psycopg
import pytest
from test_boarding import key, ride  # noqa: F401
from test_customer_cases import lose, ridden
from test_drivers import operator  # noqa: F401

numbers = count(790000)
ITEMS, PAIRS = "/admin/lost-items", "/admin/lost-item-pairs"
ITEM = {"item_id", "case_id", "case_no", "kind", "trip_id", "item_name", "features", "location", "occurred_at", "status", "pair_id"}
PAIR = {"pair_id", "lost_case_id", "found_case_id", "trip_id", "status", "matched_at"}
HANDED = {"is_identity_checked": True, "method": "유실물 센터 방문 수령", "handed_over_at": "2026-12-01T05:30:00Z"}
ENDED = [(401, "UNAUTHORIZED", "update admin_sessions set revoked_at = now() where operator_id = %s"),
         (401, "UNAUTHORIZED", "update admin_sessions set expires_at = now() where operator_id = %s"),
         (401, "UNAUTHORIZED", "update operators set status = 'DISABLED' where operator_id = %s"),
         (403, "PERMISSION_DENIED", "update operators set role = 'DRIVER_REVIEWER' where operator_id = %s")]


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


@pytest.fixture
def staff(operator):  # noqa: F811
    return operator("CUSTOMER_SUPPORT")


@pytest.fixture
def trip(api, ride):  # noqa: F811
    x = ride()
    ridden(api, x, x.people[0])
    return x


def item(api, case):
    [(item_id, number)] = api.sql("select item_id, case_no from lost_items join cases using (case_id) where case_id = %s", case["case_id"])
    return SimpleNamespace(id=item_id, case=case["case_id"], no=case["case_no"], number=number)


def lost(api, x, **body):
    return item(api, lose(api, x.people[0], x.trip.id, **body))


def found(api, x, **body):
    return item(api, api("POST", f"/driver/trips/{x.trip.id}/found-items", x.driver.token, 201, json={"item_name": "검은 우산", **body}, headers=key()))


def both(api, x):
    return lost(api, x), found(api, x)


def raw(api, token, path, body, headers=None):
    res = api.client.post(f"/api/v1{path}", headers={"Authorization": f"Bearer {token}", **(headers or key())}, json=body)
    return res.status_code, res.json()["error"], res.json()["data"]


def linking(a, b, reason="스티커와 위치가 일치"):
    return PAIRS, {"lost_case_id": a.case, "found_case_id": b.case, "reason": reason}


def unlinking(pair, reason="물품 특징이 다름"):
    return f"{PAIRS}/{pair['pair_id']}/unlink", {"reason": reason}


def handing(pair, **body):
    return f"{PAIRS}/{pair['pair_id']}/handover", {**HANDED, **body}


def post(api, staff, request, status=200, error=None, headers=None):
    path, body = request
    return api("POST", path, staff["access_token"], status, error, json=body, headers=headers or key())


def link(api, staff, a, b, status=201, error=None, headers=None):
    return post(api, staff, linking(a, b), status, error, headers)


def search(api, staff, **params):
    return api("GET", ITEMS, staff["access_token"], params=params)


def ids(page):
    return [one["item_id"] for one in page["items"]]


def saved(api, *items):
    item_ids, cases = [i.id for i in items], [i.case for i in items]
    return (api.sql("select item_id, status from lost_items where item_id = any(%s) order by 1", item_ids),
            api.sql("select * from pairs where lost_id = any(%s) or found_id = any(%s) order by pair_id", item_ids, item_ids),
            api.sql("select * from case_events where case_id = any(%s) order by entry_id", cases),
            api.sql("select count(*) from audit_logs where target_type = 'LOST_ITEM_PAIR'"),
            api.sql("select case_id, status, assignee_id, version from cases where case_id = any(%s) order by 1", cases))


def history(api, one):
    return api.sql("select type, note, reason, result, operator_id from case_events where case_id = %s order by occurred_at", one.case)


@contextmanager
def transaction():
    from core.db import db
    with psycopg.connect(db.conninfo) as conn:
        yield conn


def wait_for(api, waiting=1):
    for _ in range(500):
        if api.sql("select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'")[0][0] >= waiting:
            return
        time.sleep(0.02)
    raise AssertionError("잠금을 기다리지 않았다")


def together(api, staff, hold, *requests):
    with ThreadPoolExecutor(len(requests)) as pool:
        with transaction() as conn:
            conn.execute("select 1 from lost_items where item_id = %s for update", (hold.id,))
            jobs = []
            for n, request in enumerate(requests, 1):
                jobs.append(pool.submit(raw, api, staff["access_token"], *request))
                wait_for(api, n)
        return [job.result(20) for job in jobs]


def deadlocks(api):
    api.sql("select pg_stat_force_next_flush()")
    return api.sql("select deadlocks from pg_stat_database where datname = current_database()")[0][0]


def requests_for(api, staff, x):
    a, b = both(api, x)
    yield (a, b), linking(a, b)
    for make in (unlinking, handing):
        a, b = both(api, x)
        yield (a, b), make(link(api, staff, a, b))


def test_login_and_permission_are_required(api, trip, staff, operator):  # noqa: F811
    a, b = both(api, trip)
    c, d = both(api, trip)
    pair = link(api, staff, c, d)
    reviewer = operator("DRIVER_REVIEWER")
    before = saved(api, a, b, c, d)
    api("GET", ITEMS, None, 401, "UNAUTHORIZED")
    api("GET", ITEMS, trip.driver.token, 401, "UNAUTHORIZED")
    api("GET", ITEMS, reviewer["access_token"], 403, "PERMISSION_DENIED")
    for path, body in (linking(a, b), unlinking(pair), handing(pair)):
        api("POST", path, None, 401, "UNAUTHORIZED", json=body, headers=key())
        api("POST", path, reviewer["access_token"], 403, "PERMISSION_DENIED", json=body, headers=key())
    assert saved(api, a, b, c, d) == before


def test_reports_from_both_apps_are_listed(api, trip, staff, operator):  # noqa: F811
    a = lost(api, trip, item_name="이어폰", features="흰색", lost_location="뒷좌석", lost_at="2026-12-24T22:00:00+09:00")
    b = found(api, trip)
    page = search(api, staff, trip_id=trip.trip.id)
    assert set(page) == {"items", "page", "size", "total_count"} and (page["page"], page["size"], page["total_count"]) == (1, 20, 2)
    newest, oldest = page["items"]
    assert oldest == {"item_id": a.id, "case_id": a.case, "case_no": a.no, "kind": "LOST", "trip_id": trip.trip.id, "item_name": "이어폰",
                      "features": "흰색", "location": "뒷좌석", "occurred_at": "2026-12-24T13:00:00Z", "status": "UNMATCHED", "pair_id": None}
    assert set(newest) == ITEM and newest["item_id"] == b.id and newest["kind"] == "FOUND"
    assert newest["features"] is newest["location"] is newest["occurred_at"] is None
    assert search(api, operator("ADMIN"), trip_id=trip.trip.id) == page


def test_newest_first_then_item_id(api, trip, staff):
    items = [lost(api, trip) for _ in range(4)]
    api.sql("update cases set created_at = '2026-12-20T00:00:00Z' where case_id = any(%s)", [i.case for i in items[1:]])
    expected = [items[0].id, *sorted(i.id for i in items[1:])]
    assert ids(search(api, staff, trip_id=trip.trip.id)) == expected
    pages = [search(api, staff, trip_id=trip.trip.id, page=n, size=3) for n in (1, 2, 3)]
    assert [ids(p) for p in pages] == [expected[:3], expected[3:], []] and {p["total_count"] for p in pages} == {4}


def test_keyword(api, trip, staff):
    a = lost(api, trip, item_name="Blue 반값%_할인 우산", features="손잡이에 이름표")
    b = found(api, trip)

    def seen(keyword):
        return ids(search(api, staff, trip_id=trip.trip.id, keyword=keyword))
    for keyword in (a.no, a.no.lower(), a.no.replace("-", ""), f"L-{a.number:07}", str(a.number), "값%_할", "blue", "이름표", f" {a.no} "):
        assert seen(keyword) == [a.id], keyword
    assert seen(b.no) == seen(str(b.number)) == [b.id]
    for keyword in (f"F-{a.number}", f"L-{b.number}", f"Q-{a.number}", "%%", "값_", "우%산", "\\"):
        assert seen(keyword) == [], keyword
    assert seen("우산") == seen("") == [b.id, a.id] and seen("%") == seen("_") == [a.id]


def test_filters_work_together(api, trip, staff, ride):  # noqa: F811
    other = ride()
    a, b = both(api, trip)
    c, d = lost(api, trip, item_name="지갑"), found(api, other)
    pair = link(api, staff, a, b)
    here = {"trip_id": trip.trip.id}
    assert ids(search(api, staff, **here, kind="LOST")) == [c.id, a.id]
    assert ids(search(api, staff, **here, status="MATCHED")) == [b.id, a.id]
    assert ids(search(api, staff, **here, kind="LOST", status="MATCHED", keyword="우산")) == [a.id]
    assert ids(search(api, staff, **here, kind="LOST", status="UNMATCHED", keyword="우산")) == []
    assert d.id not in ids(search(api, staff, **here)) and ids(search(api, staff, keyword=d.no)) == [d.id]
    post(api, staff, handing(pair))
    assert ids(search(api, staff, **here, status="HANDED_OVER")) == [b.id, a.id]
    for wrong in ({"kind": "OTHER"}, {"status": "RECEIVED"}, {"page": 0}, {"size": 101}, {"keyword": "가" * 101}):
        api("GET", ITEMS, staff["access_token"], 400, "INVALID_REQUEST", params=wrong)


def test_times_outside_the_calendar_are_not_shown(api, trip, staff):
    times = {"0001-01-01T00:00:00+14:00": None, "9999-12-31T23:59:59-14:00": None,
             "0001-01-01T00:00:00Z": "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z": "9999-12-31T23:59:59Z"}
    expected = {lost(api, trip, lost_at=sent).id: shown for sent, shown in times.items()}
    assert {i["item_id"]: i["occurred_at"] for i in search(api, staff, trip_id=trip.trip.id)["items"]} == expected


def test_list_and_count_share_one_snapshot(api, trip, staff, monkeypatch):
    from support import lost_items
    read_page, seen = lost_items.read_page, []

    async def spy(conn, *args):
        seen.append([(await (await conn.execute(f"show {name}")).fetchone())[0] for name in ("transaction_isolation", "transaction_read_only")])
        return await read_page(conn, *args)
    monkeypatch.setattr(lost_items, "read_page", spy)
    search(api, staff)
    assert seen == [["repeatable read", "on"]]


def test_link_saves_everything(api, trip, staff):
    a, b = both(api, trip)
    before = saved(api, a, b)[-1]
    pair = link(api, staff, a, b)
    assert set(pair) == PAIR and pair["matched_at"].endswith("Z")
    assert (pair["lost_case_id"], pair["found_case_id"], pair["trip_id"], pair["status"]) == (a.case, b.case, trip.trip.id, "MATCHED")
    op = staff["operator_id"]
    assert api.sql("select lost_id, found_id, operator_id, status, reason, ended_at from pairs where pair_id = %s", pair["pair_id"]) \
        == [(a.id, b.id, op, "MATCHED", "스티커와 위치가 일치", None)]
    assert history(api, a) == [("LINK", f"{b.no}와 연결", "스티커와 위치가 일치", None, op)]
    assert history(api, b) == [("LINK", f"{a.no}와 연결", "스티커와 위치가 일치", None, op)]
    assert {(i["status"], i["pair_id"]) for i in search(api, staff, trip_id=trip.trip.id)["items"]} == {("MATCHED", pair["pair_id"])}
    assert api.sql("select operator_id, action, action_group, result, reason, after from audit_logs where target_key = %s", pair["pair_id"]) \
        == [(op, "LOST_ITEM_LINK", "CHANGE", "SUCCEEDED", "스티커와 위치가 일치", {"status": "MATCHED", "lost_case_id": a.case, "found_case_id": b.case})]
    assert saved(api, a, b)[-1] == before


def test_link_is_saved_once_per_key(api, trip, staff):
    a, b = both(api, trip)
    c, d = both(api, trip)
    headers = key()
    pair = link(api, staff, a, b, headers=headers)
    after = saved(api, a, b)
    assert link(api, staff, a, b, headers=headers) == pair and saved(api, a, b) == after
    link(api, staff, c, d, 409, "IDEMPOTENCY_KEY_REUSED", headers)
    api("POST", PAIRS, staff["access_token"], 400, "INVALID_REQUEST", json=linking(c, d)[1])
    link(api, staff, c, d)


def test_link_needs_one_lost_and_one_found(api, trip, staff):
    a, b = both(api, trip)
    none = SimpleNamespace(case="case_none")
    asked = api("POST", "/customer/cases", trip.people[0].token, 201, headers=key(), json={"category": "FARE", "body": "문의"})
    before = saved(api, a, b)
    for left, right in ((none, b), (a, none), (b, a), (a, a), (b, b), (SimpleNamespace(case=asked["case_id"]), b)):
        link(api, staff, left, right, 400, "INVALID_REQUEST")
    for reason in ("", "  ", None, "가" * 501):
        post(api, staff, linking(a, b, reason), 400, "INVALID_REQUEST")
    assert saved(api, a, b) == before


def test_link_needs_the_same_trip(api, trip, staff, ride):  # noqa: F811
    other = ride()
    a, b = both(api, trip)
    d = found(api, other)
    before = saved(api, a, b, d)
    link(api, staff, a, d, 422, "TRIP_MISMATCH")
    api.sql("update lost_items set trip_id = null where item_id = %s", a.id)
    link(api, staff, a, b, 422, "TRIP_MISMATCH")
    api.sql("update lost_items set trip_id = null where item_id = %s", b.id)
    link(api, staff, a, b, 422, "TRIP_MISMATCH")
    assert saved(api, a, b, d) == before


def test_paired_items_cannot_be_linked_again(api, trip, staff):
    a, b = both(api, trip)
    c, d = both(api, trip)
    pair = link(api, staff, a, b)
    for left, right in ((a, b), (a, d), (c, b)):
        link(api, staff, left, right, 409, "ITEM_ALREADY_PAIRED")
    post(api, staff, handing(pair))
    before = saved(api, a, b, c, d)
    for left, right in ((a, b), (a, d), (c, b)):
        link(api, staff, left, right, 409, "ITEM_ALREADY_PAIRED")
    assert saved(api, a, b, c, d) == before


def test_unlink_then_link_again(api, trip, staff):
    a, b = both(api, trip)
    first = link(api, staff, a, b)
    done = post(api, staff, unlinking(first))
    assert set(done) == PAIR | {"ended_at"} and done["ended_at"].endswith("Z")
    assert {**first, "status": "UNMATCHED"} == {name: done[name] for name in PAIR}
    assert api.sql("select status, reason, ended_at is not null from pairs where pair_id = %s", first["pair_id"]) == [("UNMATCHED", "스티커와 위치가 일치", True)]
    assert {(i["status"], i["pair_id"]) for i in search(api, staff, trip_id=trip.trip.id)["items"]} == {("UNMATCHED", None)}
    assert history(api, a)[1:] == [("LINK", f"{b.no}와 연결 해제", "물품 특징이 다름", None, staff["operator_id"])]
    assert history(api, b)[1:] == [("LINK", f"{a.no}와 연결 해제", "물품 특징이 다름", None, staff["operator_id"])]
    assert api.sql("select action_group, reason, before, after from audit_logs where target_key = %s and action = 'LOST_ITEM_UNLINK'", first["pair_id"]) \
        == [("CHANGE", "물품 특징이 다름", {"status": "MATCHED"}, {"status": "UNMATCHED"})]
    second = link(api, staff, a, b)
    assert second["pair_id"] != first["pair_id"]
    assert {(i["status"], i["pair_id"]) for i in search(api, staff, trip_id=trip.trip.id)["items"]} == {("MATCHED", second["pair_id"])}
    assert api.sql("select status, assignee_id, version from cases where case_id = any(%s)", [a.case, b.case]) == [("RECEIVED", None, 1)] * 2


def test_handover_is_saved(api, trip, staff):
    a, b = both(api, trip)
    pair = link(api, staff, a, b)
    done = post(api, staff, handing(pair))
    assert done == {**pair, "status": "HANDED_OVER", "handed_over_at": HANDED["handed_over_at"]} and done["handed_over_at"] < done["matched_at"]
    assert api.sql("select status, reason, ended_at, handover_method, is_identity_checked from pairs where pair_id = %s", pair["pair_id"]) \
        == [("HANDED_OVER", "스티커와 위치가 일치", datetime(2026, 12, 1, 5, 30, tzinfo=timezone.utc), HANDED["method"], True)]
    assert {(i["status"], i["pair_id"]) for i in search(api, staff, trip_id=trip.trip.id)["items"]} == {("HANDED_OVER", pair["pair_id"])}
    assert history(api, a)[1:] == [("LINK", f"{b.no} 인계 완료", None, HANDED["method"], staff["operator_id"])]
    assert history(api, b)[1:] == [("LINK", f"{a.no} 인계 완료", None, HANDED["method"], staff["operator_id"])]
    assert api.sql("select action_group, before, after from audit_logs where target_key = %s and action = 'LOST_ITEM_HANDOVER'", pair["pair_id"]) \
        == [("CHANGE", {"status": "MATCHED"}, {"status": "HANDED_OVER"})]
    assert api.sql("select status, assignee_id, version from cases where case_id = any(%s)", [a.case, b.case]) == [("RECEIVED", None, 1)] * 2


def test_handover_input(api, trip, staff):
    a, b = both(api, trip)
    pair = link(api, staff, a, b)
    before = saved(api, a, b)
    now = datetime.now(timezone.utc)
    for wrong in ({"is_identity_checked": False}, {"is_identity_checked": 1}, {"is_identity_checked": None}, {"method": " "}, {"method": "가" * 501},
                  {"handed_over_at": (now + timedelta(minutes=5)).isoformat()}, {"handed_over_at": "9999-12-31T23:59:59-14:00"}, {"handed_over_at": "0001-01-01T00:00:00+14:00"},
                  {"handed_over_at": "2026-12-01T05:30:00"}, {"handed_over_at": None}):
        post(api, staff, handing(pair, **wrong), 400, "INVALID_REQUEST")
    for reason in ("", " ", None, "가" * 501):
        post(api, staff, unlinking(pair, reason), 400, "INVALID_REQUEST")
    assert saved(api, a, b) == before
    assert post(api, staff, handing(pair, handed_over_at="0001-01-01T00:00:00Z"))["handed_over_at"] == "0001-01-01T00:00:00Z"


def test_only_matched_pairs_can_end(api, trip, staff):
    none = {"pair_id": "par_none"}
    for make in (unlinking, handing):
        post(api, staff, make(none), 404, "PAIR_NOT_FOUND")
    for end in (unlinking, handing):
        a, b = both(api, trip)
        pair = link(api, staff, a, b)
        post(api, staff, end(pair))
        before = saved(api, a, b)
        for make in (unlinking, handing):
            post(api, staff, make(pair), 409, "INVALID_PAIR_STATUS")
        assert saved(api, a, b) == before


def test_one_item_is_linked_once_at_the_same_time(api, trip, staff):
    before = deadlocks(api)
    for shared in ("lost", "found"):
        a, b = both(api, trip)
        c, d = both(api, trip)
        rivals = [linking(a, b), linking(a, d)] if shared == "lost" else [linking(a, b), linking(c, b)]
        results = together(api, staff, a if shared == "lost" else b, *rivals)
        assert sorted(r[:2] for r in results) == [(201, None), (409, "ITEM_ALREADY_PAIRED")]
        assert len(saved(api, a, b, c, d)[1]) == 1 and len(saved(api, a, b, c, d)[2]) == 2
    assert deadlocks(api) == before


@pytest.mark.parametrize("reverse", [False, True])
def test_unlink_and_handover_at_the_same_time(api, trip, staff, reverse):
    a, b = both(api, trip)
    pair = link(api, staff, a, b)
    rivals = [unlinking(pair), handing(pair)][::-1 if reverse else 1]
    results = together(api, staff, min(a, b, key=lambda i: i.id), *rivals)
    assert sorted(r[:2] for r in results) == [(200, None), (409, "INVALID_PAIR_STATUS")]
    [winner] = [r[2]["status"] for r in results if r[2]]
    assert {status for _, status in saved(api, a, b)[0]} == {winner} and len(saved(api, a, b)[2]) == 4


@pytest.mark.parametrize("make", [unlinking, handing])
@pytest.mark.parametrize("reverse", [False, True])
def test_link_and_end_at_the_same_time(api, trip, staff, make, reverse):
    before = deadlocks(api)
    a, b = both(api, trip)
    d = found(api, trip)
    pair = link(api, staff, a, b)
    results = together(api, staff, a, *[linking(a, d), make(pair)][::-1 if reverse else 1])
    linked, ended = results[::-1] if reverse else results
    assert ended[0] == 200 and linked[:2] in ((201, None), (409, "ITEM_ALREADY_PAIRED"))
    if make is handing:
        assert linked[0] == 409
    current = api.sql("select status from pairs where lost_id = %s and status <> 'UNMATCHED'", a.id)
    assert current == ([("HANDED_OVER",)] if make is handing else [("MATCHED",)] if linked[0] == 201 else [])
    assert deadlocks(api) == before


def test_many_requests_do_not_deadlock(api, trip, staff):
    before = deadlocks(api)
    a, b = both(api, trip)
    c, d = both(api, trip)
    pair = link(api, staff, a, b)
    requests = [linking(a, d), linking(c, b), unlinking(pair), handing(pair), linking(a, b), linking(c, d)] * 3
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda request: raw(api, staff["access_token"], *request), requests))
    assert {status for status, _, _ in results} <= {200, 201, 409} and deadlocks(api) == before
    for one in (a, b, c, d):
        assert api.sql("select count(*) from pairs where (lost_id = %s or found_id = %s) and status <> 'UNMATCHED'", one.id, one.id)[0][0] <= 1


def test_lock_order(api, trip, staff):
    for (a, b), request in requests_for(api, staff, trip):
        steps = [step for i in sorted((a, b), key=lambda i: i.id) for step in (("lost_items", "item_id", i.id), ("cases", "case_id", i.case))]
        steps += [("pairs", "lost_id", a.id)] if request[0] != PAIRS else []
        steps += [("operators", "operator_id", staff["operator_id"]), ("admin_sessions", "operator_id", staff["operator_id"])]
        for n, (table, column, value) in enumerate(steps):
            with ThreadPoolExecutor(1) as pool, transaction() as conn:
                conn.execute(f"select 1 from {table} where {column} = %s for update", (value,))
                job = pool.submit(raw, api, staff["access_token"], *request)
                wait_for(api)
                free = [bool(api.sql(f"select 1 from {t} where {c} = %s for update skip locked", v)) for t, c, v in steps]
                assert free == [False] * (n + 1) + [True] * (len(steps) - n - 1), (request[0], table)
                conn.rollback()
                status, _, data = job.result(20)
            assert status in (200, 201)
            restore(api, a, b, request, data)


def restore(api, a, b, request, data):
    if request[0] == PAIRS:
        api.sql("update pairs set status = 'UNMATCHED' where pair_id = %s", data["pair_id"])
    else:
        api.sql("update pairs set status = 'MATCHED', ended_at = null, handover_method = null, is_identity_checked = false where pair_id = %s", data["pair_id"])


@pytest.mark.parametrize("status, error, change", ENDED)
def test_session_and_role_are_checked_after_waiting(api, trip, staff, operator, status, error, change):  # noqa: F811
    for (a, b), request in requests_for(api, staff, trip):
        me = operator("CUSTOMER_SUPPORT")
        before = saved(api, a, b)
        with ThreadPoolExecutor(1) as pool:
            with transaction() as conn:
                conn.execute("select 1 from lost_items where item_id = %s for update", (a.id,))
                job = pool.submit(raw, api, me["access_token"], *request)
                wait_for(api)
                conn.execute(change, (me["operator_id"],))
            assert job.result(20)[:2] == (status, error)
        assert saved(api, a, b) == before


def test_logout_comes_before_other_errors(api, trip, staff, operator):  # noqa: F811
    a, b = both(api, trip)
    d = found(api, trip)
    pair = link(api, staff, a, b)
    post(api, staff, handing(pair))
    for request in (linking(a, d), unlinking(pair), handing(pair)):
        me = operator("CUSTOMER_SUPPORT")
        with ThreadPoolExecutor(1) as pool:
            with transaction() as conn:
                conn.execute("select 1 from lost_items where item_id = %s for update", (a.id,))
                job = pool.submit(raw, api, me["access_token"], *request)
                wait_for(api)
                conn.execute("update admin_sessions set revoked_at = now() where operator_id = %s", (me["operator_id"],))
            assert job.result(20)[:2] == (401, "UNAUTHORIZED")


def test_logout_while_waiting_for_the_same_key(api, trip, operator):  # noqa: F811
    a, b = both(api, trip)
    me, headers = operator("CUSTOMER_SUPPORT"), key()
    link(api, me, a, b, headers=headers)
    with ThreadPoolExecutor(1) as pool:
        with transaction() as conn:
            conn.execute("select 1 from admin_sessions where operator_id = %s for update", (me["operator_id"],))
            job = pool.submit(raw, api, me["access_token"], *linking(a, b), headers)
            wait_for(api)
            conn.execute("update admin_sessions set revoked_at = now() where operator_id = %s", (me["operator_id"],))
        assert job.result(20)[:2] == (401, "UNAUTHORIZED")


@pytest.mark.parametrize("side", [0, 1])
def test_case_desk_with_the_same_key_does_not_deadlock(api, trip, staff, side):
    before = deadlocks(api)
    items, headers = both(api, trip), key()
    with ThreadPoolExecutor(1) as pool:
        with transaction() as conn:
            conn.execute("select 1 from cases where case_id = %s for update", (items[side].case,))
            job = pool.submit(raw, api, staff["access_token"], *linking(*items), headers)
            wait_for(api)
            conn.execute("select 1 from operators where operator_id = %s for share", (staff["operator_id"],))
            conn.execute("select 1 from admin_sessions where operator_id = %s for share", (staff["operator_id"],))
            conn.execute("insert into idempotency_keys (user_id, key, request_hash) values (%s, %s, 'other')",
                         (staff["operator_id"], headers["Idempotency-Key"]))
        assert job.result(20)[:2] == (409, "IDEMPOTENCY_KEY_REUSED")
    assert saved(api, *items)[1:3] == ([], []) and deadlocks(api) == before


def test_expired_session_comes_before_a_reused_key(api, trip, operator):  # noqa: F811
    a, b = both(api, trip)
    me, headers = operator("CUSTOMER_SUPPORT"), key()
    api.sql("update admin_sessions set expires_at = clock_timestamp() + interval '1.5 seconds' where operator_id = %s", me["operator_id"])
    with ThreadPoolExecutor(1) as pool:
        with transaction() as conn:
            conn.execute("insert into idempotency_keys (user_id, key, request_hash) values (%s, %s, 'other')",
                         (me["operator_id"], headers["Idempotency-Key"]))
            job = pool.submit(raw, api, me["access_token"], *linking(a, b), headers)
            wait_for(api)
            assert api.sql("select 1 from admin_sessions where operator_id = %s for update skip locked", me["operator_id"]) == []
            time.sleep(1.6)
        assert job.result(20)[:2] == (401, "UNAUTHORIZED")


def test_session_is_checked_again_before_saving(api, trip, staff, operator):  # noqa: F811
    for (a, b), request in requests_for(api, staff, trip):
        me = operator("CUSTOMER_SUPPORT")
        before = saved(api, a, b)
        api.sql("update admin_sessions set expires_at = clock_timestamp() + interval '1.5 seconds' where operator_id = %s", me["operator_id"])
        with ThreadPoolExecutor(1) as pool:
            with transaction() as conn:
                conn.execute("lock table case_events in share mode")
                job = pool.submit(raw, api, me["access_token"], *request)
                wait_for(api)
                assert api.sql("select 1 from admin_sessions where operator_id = %s for update skip locked", me["operator_id"]) == []
                time.sleep(1.6)
            assert job.result(20)[:2] == (401, "UNAUTHORIZED")
        assert saved(api, a, b) == before


@pytest.mark.parametrize("side", ["lost", "found"])
def test_unique_index_returns_conflict(api, trip, staff, side):
    a, b = both(api, trip)
    c, d = both(api, trip)
    rival = (a.id, d.id) if side == "lost" else (c.id, b.id)
    before = saved(api, a, b)
    with ThreadPoolExecutor(1) as pool:
        with transaction() as conn:
            pair_id = conn.execute("insert into pairs (lost_id, found_id, operator_id) values (%s, %s, %s) returning pair_id",
                                   (*rival, staff["operator_id"])).fetchone()[0]
            job = pool.submit(raw, api, staff["access_token"], *linking(a, b))
            wait_for(api)
        assert job.result(20)[:2] == (409, "ITEM_ALREADY_PAIRED")
    after = saved(api, a, b)
    assert [p[0] for p in after[1]] == [pair_id] and (after[0], after[2:]) == (before[0], before[2:])


def test_nothing_is_saved_when_the_last_step_fails(api, trip, staff, monkeypatch):
    from support import lost_items

    async def broken(*args, **kw):
        raise RuntimeError("감사 기록 실패")
    cases = list(requests_for(api, staff, trip))
    for (a, b), request in cases:
        before = saved(api, a, b)
        with monkeypatch.context() as patch:
            patch.setattr(lost_items, "audit", broken)
            assert raw(api, staff["access_token"], *request)[:2] == (500, "INTERNAL_SERVER_ERROR")
        assert saved(api, a, b) == before
        assert raw(api, staff["access_token"], *request)[0] in (200, 201)


def test_nobody_is_notified(api, trip, staff):
    a, b = both(api, trip)
    before = api.sql("select (select count(*) from outbox), (select count(*) from notices)")
    post(api, staff, unlinking(link(api, staff, a, b)))
    post(api, staff, handing(link(api, staff, a, b)))
    assert api.sql("select (select count(*) from outbox), (select count(*) from notices)") == before
