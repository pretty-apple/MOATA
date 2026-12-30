"""제재·재심 경계와 실제 로그인·DB·라우팅을 통한 처리 검증."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_boarding import add, key, person
from test_call_create import connect, customer, post, solo
from test_drivers import operator  # noqa: F401
from test_fare_estimates import road  # noqa: F401
from test_reservations import NOON, book

from backoffice import moderation
from core import http
from core.auth import create_token, read_token
from core.permissions import PERMISSIONS

ADMIN, MINE = "/admin/sanctions", "/customer/me/restrictions"
SIGNALS, APPEALS = "/admin/signals", "/admin/appeals"
AUTO_REASON = "당일 자진 취소에 따른 자동 호출 제한"
SHORT = 3  # 곧 끝나는 토큰의 수명(초). exp는 초 아래를 버리므로 실제로는 2초를 넘고 3초를 넘지 않는다
EVIDENCE = {"reason": "신고 접수", "evidence": [{"type": "CALL", "id": "call_5", "summary": "연락 2회"}]}
WARNING = {"decision": "WARNING", "evidence": "내부 근거", "user_reason": "승객 안내"}
numbers = count(9_300_000)  # 다른 시험의 여섯 자리 번호와 겹치지 않는다. 한 DB를 함께 쓰므로 시작이 같으면 전화번호가 충돌한다


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


@pytest.fixture
def booking(monkeypatch, road):  # noqa: F811
    """예약은 지금을 오늘 정오로 두고 시험한다. test_reservations와 같다."""
    async def clock(conn):
        return NOON
    monkeypatch.setattr("reservations.service.clock", clock)


@pytest.fixture
def client(monkeypatch):
    from conftest import SECRET
    monkeypatch.setenv("JWT_SECRET", SECRET)
    app = FastAPI()
    http.install(app)
    app.include_router(moderation.router)
    return TestClient(app)


def signal(api, member=None, driver=None, case=None):
    return add(api, "signals", member_id=member, driver_id=driver, case_id=case, evidence=json.dumps(EVIDENCE))


def direct(sig, member):
    return {"signal_id": sig, "target_type": "CUSTOMER", "target_id": member, "action": "WARNING", "reason": "경고"}


def warn(api, op, member):
    return api("POST", ADMIN, op["access_token"], 201, json=direct(signal(api, member), member), headers=key())["sanction_id"]


def suspend(api, op, member):
    sig, h = signal(api, member), key()
    path = f"{SIGNALS}/{sig}/decisions"
    body = {"decision": "SUSPENSION", "evidence": "내부 근거", "user_reason": "승객 안내",
            "ends_at": http.utc_z(datetime.now(timezone.utc) + timedelta(days=1))}
    data = api("POST", path, op, json=body, headers=h)
    assert data["signal_id"] == sig and data["status"] == "ACTIONED"
    assert api("POST", path, op, json=body, headers=h) == data
    api("POST", path, op, 409, "IDEMPOTENCY_KEY_REUSED", json={**body, "evidence": "다른 요청"}, headers=h)
    api("POST", path, op, 409, "SIGNAL_ALREADY_DECIDED", json=body, headers=key())
    api("POST", ADMIN, op, 409, "SANCTION_ALREADY_EXISTS", json=direct(sig, member), headers=key())
    return data["sanction_id"]


def limit(api, member):
    """취소 담당이 이미 저장한 자동 제한."""
    now = datetime.now(timezone.utc)
    return add(api, "sanctions", member_id=member, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="당일 자진 취소 3회",
               starts_at=now - timedelta(days=2), ends_at=now + timedelta(days=2))


def send(api, path, token, body, headers=None):
    res = api.client.post(f"/api/v1{path}", json=body, headers={"Authorization": f"Bearer {token}", **(headers or key())})
    seen = res.json()
    return res.status_code, seen["error"], seen["data"]


def wait_for(api, waiting):
    until = time.monotonic() + 5
    while api.sql("select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'")[0][0] < waiting:
        assert time.monotonic() < until, "잠금을 기다리지 않음"
        time.sleep(0.01)


def in_order(api, lock, *jobs, change=None):
    """lock을 쥔 채 jobs를 차례로 세워 두고, change를 적용한 뒤 한꺼번에 푼다. 먼저 기다린 쪽이 먼저 처리된다."""
    with ThreadPoolExecutor(len(jobs)) as pool:
        with connect(api) as other:
            other.execute(*lock)
            sent = []
            for i, job in enumerate(jobs):
                sent.append(pool.submit(job))
                wait_for(api, i + 1)
            if change:
                other.execute(*change)
        return [job.result(timeout=10) for job in sent]


def short_token(app, token):
    """같은 사람과 같은 세션의 토큰. DB의 세션은 그대로 두고 토큰만 먼저 끝난다."""
    claims = read_token(app, token)
    return create_token(app, claims["sub"], claims["sid"], timedelta(seconds=SHORT))[0]


def outlive(api, table, query, value, job):
    """job이 그 줄의 잠금을 기다리는 동안 짧은 토큰이 끝나게 한다. 시계 대신 지난 시간으로 재서 DB와 시각이 달라도 된다."""
    lock = (f"select 1 from {table} where {query} = %s for update", (value,))
    [seen] = in_order(api, lock, job, change=("select pg_sleep(%s)", (SHORT,)))
    return seen


def traces(api, sig, member, headers):
    """실패하거나 거절되면 하나도 달라지지 않아야 하는 것."""
    return [api.sql("select status from signals where signal_id = %s", sig),
            api.sql("select sanction_id, status, revoked_at from sanctions where signal_id = %s", sig),
            api.sql("select count(*) from notices where member_id = %s", member),
            api.sql("select count(*) from outbox where entity_key in (select sanction_id from sanctions where signal_id = %s)", sig),
            api.sql("select count(*) from audit_logs where action_group = 'CHANGE' and target_key in"
                    " (select sanction_id from sanctions where signal_id = %s)", sig),
            api.sql("select request_hash, response::text from idempotency_keys where key = %s", headers["Idempotency-Key"])]


# --- 공개 형식과 권한

def test_routes_and_missing_auth(client):
    routes = {(m, p) for p, methods in client.app.openapi()["paths"].items() for m in methods}
    assert len(routes) == 10
    for method, path in routes:
        assert client.request(method, path, json={}).status_code == 401


def test_only_sanction_permissions_were_added():
    assert {role for role, codes in PERMISSIONS.items() if "SANCTION_READ" in codes} == {"CUSTOMER_SUPPORT", "ADMIN"}
    assert {role for role, codes in PERMISSIONS.items() if "SANCTION_WRITE" in codes} == {"ADMIN"}


def test_server_keeps_the_other_routes(api):
    paths = api.client.app.openapi()["paths"]
    assert {f"/api/v1{p}" for p in (ADMIN, SIGNALS, APPEALS, MINE)} <= set(paths)
    assert {"/api/v1/customer/calls/{call_id}/share-links", "/api/v1/customer/calls/{call_id}/safety-events",
            "/api/v1/customer/calls/{call_id}/non-boarding-reports", "/api/v1/admin/pools", "/api/v1/customer/calls"} <= set(paths)


@pytest.mark.parametrize("data", [
    {"decision": "WARNING", "evidence": "검토"},
    {"decision": "SUSPENSION", "evidence": "검토", "user_reason": "사유"},
    {"decision": "WARNING", "evidence": "  ", "user_reason": "사유"},
    {"decision": "DISMISSED", "evidence": "검토", "ends_at": "2030-01-01T00:00:00Z"},
    {"decision": "SUSPENSION", "evidence": "검토", "user_reason": "사유", "ends_at": "2030-01-01T00:00:00"},
    {"decision": "SUSPENSION", "evidence": "검토", "user_reason": "사유", "ends_at": 2000000000},
])
def test_action_requires_reason_and_only_suspension_has_end(data):
    with pytest.raises(ValueError):
        moderation.SignalDecision.model_validate(data)


def test_signal_does_not_expose_unrelated_fields():
    evidence = {**EVIDENCE, "private": "내부번호", "evidence": [{**EVIDENCE["evidence"][0], "phone": "비공개"}]}
    shown = moderation.signal_view(("sig", "mem", None, evidence, "NEW", datetime.now(timezone.utc)))
    assert shown["evidence"] == EVIDENCE["evidence"]
    assert "private" not in shown


def test_role_and_search(api, operator):  # noqa: F811
    target = person(api, "customer")
    sig = signal(api, target.id)
    sid = warn(api, operator("ADMIN"), target.id)
    clerk, other = operator("CUSTOMER_SUPPORT")["access_token"], operator()["access_token"]
    for path in (SIGNALS, ADMIN, APPEALS):
        api("GET", path, other, 403, "PERMISSION_DENIED")
        api("GET", path, clerk, 400, "INVALID_REQUEST", params={"size": 101})
        api("GET", path, clerk, 400, "INVALID_REQUEST", params={"from": "2026-12-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"})
        api("GET", path, target.token, 401, "UNAUTHORIZED")
    for path, body in ((f"{SIGNALS}/{sig}/decisions", WARNING), (ADMIN, direct(sig, target.id)), (f"{ADMIN}/{sid}/revocation", {"reason": "확인"}),
                       (APPEALS, {"sanction_id": sid, "grounds": "확인"}), (f"{APPEALS}/apl_none/decisions", {"decision": "UPHELD", "result_reason": "확인"})):
        api("POST", path, clerk, 403, "PERMISSION_DENIED", json=body, headers=key())
    assert api.sql("select status from signals where signal_id = %s", sig) == [("NEW",)]
    api("GET", MINE, clerk, 401, "UNAUTHORIZED")
    params = {"target_type": "CUSTOMER", "target_id": target.id, "status": "NEW", "size": 1}
    page = api("GET", SIGNALS, clerk, params=params)
    assert page["total_count"] == page["size"] == 1
    assert page["items"][0]["signal_id"] == sig and page["items"][0]["evidence"] == EVIDENCE["evidence"]
    assert api("GET", SIGNALS, clerk, params={**params, "page": 2})["items"] == []
    assert api("GET", SIGNALS, clerk, params={**params, "target_type": "DRIVER"})["total_count"] == 0


@pytest.mark.parametrize("path", [f"{SIGNALS}/sig_none/decisions", ADMIN, APPEALS, f"{APPEALS}/apl_none/decisions"])
def test_key_is_required(api, operator, path):  # noqa: F811
    body = {f"{SIGNALS}/sig_none/decisions": WARNING, ADMIN: direct("sig_none", "mem_none"), APPEALS: {"sanction_id": "san_none", "grounds": "확인"},
            f"{APPEALS}/apl_none/decisions": {"decision": "UPHELD", "result_reason": "확인"}}[path]
    token = operator("ADMIN")["access_token"]
    api("POST", path, token, 400, "INVALID_REQUEST", json=body)
    missing = {APPEALS: "SANCTION_NOT_FOUND", f"{APPEALS}/apl_none/decisions": "APPEAL_NOT_FOUND"}.get(path, "SIGNAL_NOT_FOUND")
    api("POST", path, token, 404, missing, json=body, headers=key())


# --- 판단, 등록, 이의, 재심

def test_suspend_appeal_and_restore(api, operator):  # noqa: F811
    original, reviewer = operator("ADMIN"), operator("ADMIN")
    op, other_op = original["access_token"], reviewer["access_token"]
    mine, stranger = person(api, "customer"), person(api, "customer")
    sid = suspend(api, op, mine.id)
    [record] = api("GET", ADMIN, op, params={"target_id": mine.id, "status": "ACTIVE"})["items"]
    assert (record["source_type"], record["operator_id"], record["reason"]) == ("MANUAL", original["operator_id"], "내부 근거")
    assert api("GET", MINE, stranger.token)["items"] == []
    [restriction] = api("GET", MINE, mine.token)["items"]
    assert set(restriction) == {"restriction_id", "source_type", "action", "reason", "starts_at", "ends_at", "appeal_status"}
    assert (restriction["restriction_id"], restriction["reason"], restriction["appeal_status"]) == (sid, "승객 안내", None)
    appeal_path, grounds = f"{MINE}/{sid}/appeals", {"grounds": "통제 확인"}
    api("POST", appeal_path, stranger.token, 404, "RESTRICTION_NOT_FOUND", json=grounds)
    receipt = api("POST", appeal_path, mine.token, 201, json=grounds)
    assert set(receipt) == {"appeal_id", "received_at", "status"} and receipt["status"] == "RECEIVED"
    api("POST", appeal_path, mine.token, 409, "APPEAL_ALREADY_EXISTS", json=grounds)
    api("POST", APPEALS, op, 409, "APPEAL_ALREADY_EXISTS", json={**grounds, "sanction_id": sid}, headers=key())
    assert api("GET", MINE, mine.token)["items"][0]["appeal_status"] == "RECEIVED"
    [appeal] = api("GET", APPEALS, op, params={"sanction_id": sid, "status": "RECEIVED"})["items"]
    assert appeal["customer_id"] == mine.id and appeal["appeal_id"] == receipt["appeal_id"]
    path = f"{APPEALS}/{receipt['appeal_id']}/decisions"
    payload = {"decision": "OVERTURNED", "result_reason": "현장 확인 완료"}
    api("POST", path, op, 403, "SAME_REVIEWER_NOT_ALLOWED", json=payload, headers=key())
    h = key()
    decision = api("POST", path, other_op, json=payload, headers=h)
    assert decision["status"] == "OVERTURNED" and decision["sanction_status"] == "REVOKED"
    assert decision["reviewer_id"] == reviewer["operator_id"]
    assert api("POST", path, other_op, json=payload, headers=h) == decision
    api("POST", path, other_op, 409, "APPEAL_ALREADY_DECIDED", json=payload, headers=key())
    assert api("GET", MINE, mine.token)["items"] == []
    assert api.sql("select count(*) from notices where member_id = %s", mine.id) == [(2,)]
    assert api.sql("select count(*) from audit_logs where action_group = 'CHANGE' and target_key in (%s, %s)", sid, appeal["appeal_id"]) == [(3,)]


def test_direct_registration_returns_201_and_hides_the_reason(api, operator):  # noqa: F811
    op, user, h = operator("ADMIN"), person(api, "customer"), key()
    sig = signal(api, user.id)
    body = {**direct(sig, user.id), "reason": "신고자 김신고의 제보"}
    first = send(api, ADMIN, op["access_token"], body, h)
    assert first[:2] == (201, None) and send(api, ADMIN, op["access_token"], body, h) == first
    assert set(first[2]) == {"sanction_id", "source_type", "target_type", "target_id", "action", "status", "reason", "signal_id", "operator_id",
                             "starts_at", "ends_at"}
    [seen] = api("GET", MINE, user.token)["items"]
    assert seen["reason"] == "운영자의 경고 조치" and "김신고" not in str(seen)
    assert "김신고" not in str(api.sql("select title from notices where member_id = %s", user.id))
    api("POST", f"{SIGNALS}/{sig}/decisions", op["access_token"], 409, "SIGNAL_ALREADY_DECIDED", json=WARNING, headers=key())


def test_signal_target_dismissal_and_warning(api, operator):  # noqa: F811
    token = operator("ADMIN")["access_token"]
    reporter, driver = person(api, "customer"), person(api, "driver")
    case = add(api, "cases", member_id=reporter.id, kind="REPORT", category="SAFETY", original="불편 접수")
    sig = signal(api, reporter.id, case=case)
    api("POST", ADMIN, token, 422, "SANCTION_TARGET_MISMATCH", json=direct(sig, reporter.id), headers=key())
    api("POST", f"{SIGNALS}/{sig}/decisions", token, 422, "SANCTION_TARGET_MISMATCH", json=WARNING, headers=key())
    dismissed = api("POST", f"{SIGNALS}/{sig}/decisions", token, headers=key(), json={"decision": "DISMISSED", "evidence": "대상자 확인 오류"})
    assert dismissed == {"signal_id": sig, "sanction_id": None, "status": "DISMISSED"}
    assert not api.sql("select sanction_id from sanctions where signal_id = %s", sig)
    api("POST", ADMIN, token, 409, "SIGNAL_ALREADY_DECIDED", json=direct(sig, reporter.id), headers=key())  # 조치는 없으므로 이미 조치했다고 하지 않는다
    sig = signal(api, driver=driver.id, case=case)
    api("POST", ADMIN, token, 422, "SANCTION_TARGET_MISMATCH", json=direct(sig, reporter.id), headers=key())
    record = api("POST", ADMIN, token, 201, json={**direct(sig, driver.id), "target_type": "DRIVER"}, headers=key())
    assert record["status"] == "ISSUED" and record["target_type"] == "DRIVER"
    sid = record["sanction_id"]
    assert api.sql("select driver_id from notices where target_id = %s", sid) == [(driver.id,)]
    path, reason = f"{ADMIN}/{sid}/revocation", {"reason": "현장 이력 확인"}
    revoked = api("POST", path, token, json=reason)
    assert revoked["status"] == "REVOKED" and revoked["reason"] == record["reason"] and revoked["revoked_at"]
    api("POST", path, token, 409, "INVALID_SANCTION_STATUS", json=reason)
    assert api.sql("select reason from audit_logs where target_key = %s and action = 'SANCTION_REVOKE'", sid) == [("현장 이력 확인",)]


def test_driver_reporter_is_protected(api, operator):  # noqa: F811
    token, driver = operator("ADMIN")["access_token"], person(api, "driver")
    case = add(api, "cases", driver_id=driver.id, kind="REPORT", category="SAFETY", original="불편 접수")
    api("POST", f"{SIGNALS}/{signal(api, driver=driver.id, case=case)}/decisions", token, 422, "SANCTION_TARGET_MISMATCH", json=WARNING, headers=key())


@pytest.mark.parametrize("is_direct", [True, False])
def test_driver_suspension_is_told_only_as_a_record(api, operator, is_direct):  # noqa: F811
    """배차가 이 기록을 읽지 않으므로 이용이 멈췄다고 알리지 않는다. 기록과 응답은 그대로다."""
    op, driver = operator("ADMIN"), person(api, "driver")
    sig, ends_at = signal(api, driver=driver.id), http.utc_z(datetime.now(timezone.utc) + timedelta(days=1))
    if is_direct:
        made = api("POST", ADMIN, op["access_token"], 201, headers=key(),
                   json={**direct(sig, driver.id), "target_type": "DRIVER", "action": "SUSPENSION", "ends_at": ends_at})
        assert (made["action"], made["status"], made["ends_at"]) == ("SUSPENSION", "ACTIVE", ends_at)
    else:
        made = api("POST", f"{SIGNALS}/{sig}/decisions", op["access_token"], json={**WARNING, "decision": "SUSPENSION", "ends_at": ends_at}, headers=key())
        assert made["status"] == "ACTIONED"
    sid = made["sanction_id"]
    assert api.sql("select driver_id, action, status from sanctions where sanction_id = %s", sid) == [(driver.id, "SUSPENSION", "ACTIVE")]
    assert api.sql("select driver_id, title from notices where target_id = %s", sid) == [
        (driver.id, "기간 정지 조치가 등록됐습니다. 고객센터에서 이의를 신청할 수 있습니다.")]


def test_invalid_and_expired(api, operator):  # noqa: F811
    now, user, token = datetime.now(timezone.utc), person(api, "customer"), operator("ADMIN")["access_token"]
    sig = signal(api, user.id)
    invalid = {**direct(sig, user.id), "action": "SUSPENSION", "ends_at": http.utc_z(now - timedelta(minutes=1))}
    api("POST", ADMIN, token, 400, "INVALID_REQUEST", json=invalid, headers=key())
    assert api.sql("select status from signals where signal_id = %s", sig) == [("NEW",)]
    sid = add(api, "sanctions", member_id=user.id, source_type="AUTO", status="ACTIVE", reason="오늘", action="CALL_LIMIT",
              starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1))
    [item] = api("GET", ADMIN, token, params={"target_id": user.id, "status": "EXPIRED"})["items"]
    assert item["signal_id"] is item["operator_id"] is None and item["sanction_id"] == sid
    assert api("GET", MINE, user.token)["items"] == []
    api("POST", f"{MINE}/{sid}/appeals", user.token, 404, "RESTRICTION_NOT_FOUND", json={"grounds": "종료"})
    api("POST", APPEALS, token, 409, "INVALID_SANCTION_STATUS", json={"sanction_id": sid, "grounds": "종료"}, headers=key())
    api("POST", f"{ADMIN}/{sid}/revocation", token, 409, "INVALID_SANCTION_STATUS", json={"reason": "종료"})
    api("POST", f"{ADMIN}/missing/revocation", token, 404, "SANCTION_NOT_FOUND", json={"reason": "없음"})


def test_before_sanction_starts(api, operator):  # noqa: F811
    user, token = person(api, "customer"), operator("ADMIN")["access_token"]
    sid = suspend(api, token, user.id)
    api.sql("update sanctions set starts_at = now() + interval '1 hour' where sanction_id = %s", sid)
    assert api("GET", MINE, user.token)["items"] == []
    api("POST", f"{MINE}/{sid}/appeals", user.token, 404, "RESTRICTION_NOT_FOUND", json={"grounds": "확인"})
    api("POST", APPEALS, token, 409, "INVALID_SANCTION_STATUS", json={"sanction_id": sid, "grounds": "확인"}, headers=key())
    api("POST", f"{ADMIN}/{sid}/revocation", token, 409, "INVALID_SANCTION_STATUS", json={"reason": "확인"})
    assert not api.sql("select 1 from appeals where sanction_id = %s", sid)
    assert api.sql("select status, revoked_at from sanctions where sanction_id = %s", sid) == [("ACTIVE", None)]


def test_upheld_appeal_keeps_the_sanction(api, operator):  # noqa: F811
    user, first, second = person(api, "customer"), operator("ADMIN"), operator("ADMIN")
    sid = warn(api, first, user.id)
    aid = api("POST", f"{MINE}/{sid}/appeals", user.token, 201, json={"grounds": "확인"})["appeal_id"]
    done = api("POST", f"{APPEALS}/{aid}/decisions", second["access_token"], json={"decision": "UPHELD", "result_reason": "이력 확인"}, headers=key())
    assert (done["status"], done["sanction_status"]) == ("UPHELD", "ISSUED")
    assert [(i["restriction_id"], i["appeal_status"]) for i in api("GET", MINE, user.token)["items"]] == [(sid, "UPHELD")]
    api("POST", f"{MINE}/{sid}/appeals", user.token, 201, json={"grounds": "다시 확인"})  # 심사 중인 신청만 하나로 막는다


@pytest.mark.parametrize("is_revoked", [True, False], ids=["수동 철회", "자연 만료"])
def test_open_appeal_is_reported_after_the_sanction_ends(api, operator, is_revoked):  # noqa: F811
    """심사 중에 조치가 끝나도 본인과 운영자에게는 중복 접수로 답하고, 남에게는 있는지조차 알리지 않는다."""
    op, mine, stranger, h = operator("ADMIN")["access_token"], person(api, "customer"), person(api, "customer"), key()
    sid = suspend(api, op, mine.id)
    path, grounds = f"{MINE}/{sid}/appeals", {"grounds": "확인"}
    first = send(api, path, mine.token, grounds, h)
    assert first[:2] == (201, None)
    if is_revoked:
        api("POST", f"{ADMIN}/{sid}/revocation", op, json={"reason": "철회"})
    else:
        api.sql("update sanctions set starts_at = now() - interval '2 hours', ends_at = now() - interval '1 hour' where sanction_id = %s", sid)
    [record] = api("GET", ADMIN, op, params={"sanction_id": sid})["items"]
    assert record["status"] == ("REVOKED" if is_revoked else "EXPIRED")
    seen = [send(api, path, mine.token, grounds), send(api, APPEALS, op, {**grounds, "sanction_id": sid})]
    assert seen == [(409, "APPEAL_ALREADY_EXISTS", None)] * 2
    assert send(api, path, stranger.token, grounds) == (404, "RESTRICTION_NOT_FOUND", None)
    assert send(api, path, mine.token, grounds, h) == first  # 끝나기 전에 받은 접수 결과는 같은 키로 그대로 다시 준다
    assert api.sql("select appeal_id, status from appeals where sanction_id = %s", sid) == [(first[2]["appeal_id"], "RECEIVED")]


@pytest.mark.parametrize("is_decided", [False, True], ids=["신청 없음", "결정된 신청만 있음"])
def test_revoked_sanction_without_an_open_appeal_is_refused_as_ended(api, operator, is_decided):  # noqa: F811
    """심사 중인 건이 없으면 끝난 조치의 응답은 그대로다. 만료된 조치는 test_invalid_and_expired가 본다."""
    first, second, user = operator("ADMIN"), operator("ADMIN"), person(api, "customer")
    sid = warn(api, first, user.id)
    path, grounds = f"{MINE}/{sid}/appeals", {"grounds": "확인"}
    if is_decided:
        aid = api("POST", path, user.token, 201, json=grounds)["appeal_id"]
        api("POST", f"{APPEALS}/{aid}/decisions", second["access_token"], json={"decision": "UPHELD", "result_reason": "이력 확인"}, headers=key())
    api("POST", f"{ADMIN}/{sid}/revocation", first["access_token"], json={"reason": "철회"})
    assert send(api, path, user.token, grounds) == (404, "RESTRICTION_NOT_FOUND", None)
    assert send(api, APPEALS, first["access_token"], {**grounds, "sanction_id": sid}) == (409, "INVALID_SANCTION_STATUS", None)
    assert api.sql("select count(*) from appeals where sanction_id = %s", sid) == [(int(is_decided),)]


# --- 멱등 키

def test_customer_retry_with_the_same_key(api, operator):  # noqa: F811
    user, op, h = person(api, "customer"), operator("ADMIN"), key()
    sid, other = warn(api, op, user.id), warn(api, op, user.id)
    path, grounds = f"{MINE}/{sid}/appeals", {"grounds": "확인"}
    first = send(api, path, user.token, grounds, h)
    assert first[:2] == (201, None) and send(api, path, user.token, grounds, h) == first
    for where, body in ((path, {"grounds": "다른 말"}), (f"{MINE}/{other}/appeals", grounds)):
        api("POST", where, user.token, 409, "IDEMPOTENCY_KEY_REUSED", json=body, headers=h)
    assert api.sql("select count(*) from appeals where sanction_id = any(%s)", [sid, other]) == [(1,)]


def test_revocation_retry_with_the_same_key(api, operator):  # noqa: F811
    user, op, h = person(api, "customer"), operator("ADMIN"), key()
    path, body = f"{ADMIN}/{warn(api, op, user.id)}/revocation", {"reason": "확인"}
    first = send(api, path, op["access_token"], body, h)
    assert first[:2] == (200, None) and send(api, path, op["access_token"], body, h) == first
    api("POST", path, op["access_token"], 409, "INVALID_SANCTION_STATUS", json=body, headers=key())


@pytest.mark.parametrize("is_decision_first", [True, False])
def test_one_key_is_not_shared_between_the_two_endpoints(api, operator, is_decision_first):  # noqa: F811
    token, user, h = operator("ADMIN")["access_token"], person(api, "customer"), key()
    sig = signal(api, user.id)
    asks = [(f"{SIGNALS}/{sig}/decisions", WARNING, 200), (ADMIN, direct(sig, user.id), 201)]
    (path, body, status), (other_path, other_body, _) = asks if is_decision_first else asks[::-1]
    first = send(api, path, token, body, h)
    assert first[:2] == (status, None)
    assert send(api, other_path, token, other_body, h)[:2] == (409, "IDEMPOTENCY_KEY_REUSED")
    assert send(api, path, token, body, h) == first
    assert api.sql("select count(*) from sanctions where signal_id = %s", sig) == [(1,)]


def test_same_request_sent_five_times_at_once(api, operator):  # noqa: F811
    token, user, h = operator("ADMIN")["access_token"], person(api, "customer"), key()
    sig = signal(api, user.id)
    with ThreadPoolExecutor(5) as pool:
        replies = list(pool.map(lambda _: send(api, ADMIN, token, direct(sig, user.id), h), range(5)))
    assert replies[0][:2] == (201, None) and all(reply == replies[0] for reply in replies)
    sid = replies[0][2]["sanction_id"]
    assert api.sql("select count(*) from sanctions where signal_id = %s", sig) == [(1,)]
    for table, column in (("notices", "target_id"), ("outbox", "entity_key"), ("audit_logs", "target_key")):
        assert api.sql(f"select count(*) from {table} where {column} = %s", sid) == [(1,)], table


# --- 경합

@pytest.mark.parametrize("is_decision_first", [True, False])
def test_two_endpoints_decide_one_signal_once(api, operator, is_decision_first):  # noqa: F811
    first, second, user = operator("ADMIN"), operator("ADMIN"), person(api, "customer")
    sig = signal(api, user.id)
    jobs = [lambda: send(api, f"{SIGNALS}/{sig}/decisions", first["access_token"], WARNING),
            lambda: send(api, ADMIN, second["access_token"], direct(sig, user.id))]
    done, refused = in_order(api, ("select 1 from signals where signal_id = %s for update", (sig,)), *(jobs if is_decision_first else jobs[::-1]))
    assert done[:2] == ((200, None) if is_decision_first else (201, None))
    assert refused[:2] == (409, "SANCTION_ALREADY_EXISTS" if is_decision_first else "SIGNAL_ALREADY_DECIDED")
    [(sid,)] = api.sql("select sanction_id from sanctions where signal_id = %s", sig)
    assert done[2]["sanction_id"] == sid
    assert api.sql("select count(*) from notices where member_id = %s", user.id) == [(1,)]
    assert api.sql("select count(*) from audit_logs where action = 'SANCTION_CREATE' and target_key = %s", sid) == [(1,)]


@pytest.mark.parametrize("is_customer_first", [True, False])
def test_one_open_appeal_from_both_sides(api, operator, is_customer_first):  # noqa: F811
    op, user = operator("ADMIN"), person(api, "customer")
    sid = warn(api, op, user.id)
    jobs = [lambda: send(api, f"{MINE}/{sid}/appeals", user.token, {"grounds": "접수"}),
            lambda: send(api, APPEALS, op["access_token"], {"grounds": "접수", "sanction_id": sid})]
    done, refused = in_order(api, ("select 1 from sanctions where sanction_id = %s for update", (sid,)), *(jobs if is_customer_first else jobs[::-1]))
    assert (done[:2], refused[:2]) == ((201, None), (409, "APPEAL_ALREADY_EXISTS"))
    assert api.sql("select count(*) from appeals where sanction_id = %s", sid) == [(1,)]


@pytest.mark.parametrize("is_revoked_first", [True, False])
def test_revocation_and_review_revoke_once(api, operator, is_revoked_first):  # noqa: F811
    first, second, user = operator("ADMIN"), operator("ADMIN"), person(api, "customer")
    sid, other = warn(api, first, user.id), warn(api, first, user.id)
    aid = api("POST", f"{MINE}/{sid}/appeals", user.token, 201, json={"grounds": "확인"})["appeal_id"]
    jobs = [lambda: send(api, f"{ADMIN}/{sid}/revocation", first["access_token"], {"reason": "철회"}),
            lambda: send(api, f"{APPEALS}/{aid}/decisions", second["access_token"], {"decision": "OVERTURNED", "result_reason": "인용"})]
    results = in_order(api, ("select 1 from sanctions where sanction_id = %s for update", (sid,)), *(jobs if is_revoked_first else jobs[::-1]))
    revoked, reviewed = results if is_revoked_first else results[::-1]
    assert revoked[:2] == ((200, None) if is_revoked_first else (409, "INVALID_SANCTION_STATUS"))
    assert reviewed[:2] == (200, None) and reviewed[2]["sanction_status"] == "REVOKED"
    # 첫 철회의 사유와 시각만 남고, 같은 사람의 다른 조치는 그대로다
    [(revoked_at,)] = api.sql("select revoked_at from sanctions where sanction_id = %s", sid)
    if is_revoked_first:
        assert http.utc_z(revoked_at) == revoked[2]["revoked_at"]
    assert api.sql("select reason from audit_logs where action = 'SANCTION_REVOKE' and target_key = %s", sid) == [("철회" if is_revoked_first else "인용",)]
    assert [i["restriction_id"] for i in api("GET", MINE, user.token)["items"]] == [other]


# --- 잠금을 기다린 뒤의 접근 확인과 원복

@pytest.mark.parametrize("change, status, error", [
    ("update admin_sessions set revoked_at = now() where operator_id = %s", 401, "UNAUTHORIZED"),
    ("update admin_sessions set expires_at = clock_timestamp() where operator_id = %s", 401, "UNAUTHORIZED"),
    ("update operators set status = 'DISABLED' where operator_id = %s", 401, "UNAUTHORIZED"),
    ("update operators set role = 'CUSTOMER_SUPPORT' where operator_id = %s", 403, "PERMISSION_DENIED")])
@pytest.mark.parametrize("step", ["처음", "재전송", "다른 내용"])
def test_operator_access_is_checked_after_waiting(api, operator, change, status, error, step):  # noqa: F811
    op, user, h = operator("ADMIN"), person(api, "customer"), key()
    sig = signal(api, user.id)
    body = direct(sig, user.id)
    if step != "처음":
        assert send(api, ADMIN, op["access_token"], body, h)[0] == 201
    if step == "다른 내용":
        body = {**body, "reason": "다른 요청"}
    before = traces(api, sig, user.id, h)
    [seen] = in_order(api, ("select 1 from operators where operator_id = %s for update", (op["operator_id"],)),
                      lambda: send(api, ADMIN, op["access_token"], body, h), change=(change, (op["operator_id"],)))
    assert seen == (status, error, None)
    assert traces(api, sig, user.id, h) == before


@pytest.mark.parametrize("change", [
    "update sessions set revoked_at = now() where member_id = %s", "update sessions set expires_at = clock_timestamp() where member_id = %s",
    "update members set status = 'SUSPENDED' where member_id = %s"])
@pytest.mark.parametrize("headers", [None, key()], ids=["키 없음", "키 있음"])
def test_customer_access_is_checked_after_waiting(api, operator, change, headers):  # noqa: F811
    user = person(api, "customer")
    sid = warn(api, operator("ADMIN"), user.id)

    def ask():
        return api("POST", f"{MINE}/{sid}/appeals", user.token, 401, "UNAUTHORIZED", json={"grounds": "확인"}, headers=headers or {})
    in_order(api, ("select 1 from members where member_id = %s for update", (user.id,)), ask, change=(change, (user.id,)))
    assert not api.sql("select 1 from appeals where sanction_id = %s", sid)
    assert not api.sql("select 1 from idempotency_keys where user_id = %s", user.id)


@pytest.mark.parametrize("step", ["시작", "반환", "재전송", "업무 409", "키 없음"])
def test_customer_token_that_ends_while_waiting(api, operator, step):  # noqa: F811
    user, h = person(api, "customer"), {} if step == "키 없음" else key()
    sid = warn(api, operator("ADMIN"), user.id)
    path, body = f"{MINE}/{sid}/appeals", {"grounds": "확인"}
    if step in ("재전송", "업무 409"):
        api("POST", path, user.token, 201, json=body, headers=h if step == "재전송" else key())

    def saved():
        return [api.sql("select appeal_id, status, received_at from appeals where sanction_id = %s", sid),
                api.sql("select key, request_hash, response::text from idempotency_keys where user_id = %s order by key", user.id)]
    before, token = saved(), short_token("customer", user.token)
    # 회원 줄에서는 접근 확인이, 제재 줄에서는 확인을 마친 뒤의 처리가 기다린다
    where = ("members", "member_id", user.id) if step in ("시작", "재전송") else ("sanctions", "sanction_id", sid)
    outlive(api, *where, lambda: api("POST", path, token, 401, "UNAUTHORIZED", json=body, headers=h))
    assert saved() == before
    # 세션은 살아 있으므로 새 토큰이면 같은 키로 이어진다
    api("GET", MINE, user.token)
    api("POST", path, user.token, *((409, "APPEAL_ALREADY_EXISTS") if step == "업무 409" else (201, None)), json=body, headers=h)
    assert len(saved()[0]) == 1


@pytest.mark.parametrize("step", ["시작", "반환", "재전송", "업무 409"])
def test_operator_token_that_ends_while_waiting(api, operator, step):  # noqa: F811
    op, user, h = operator("ADMIN"), person(api, "customer"), key()
    sig = signal(api, user.id)
    body, again = direct(sig, user.id), (201, None)
    if step == "재전송":
        assert send(api, ADMIN, op["access_token"], body, h)[0] == 201
    if step == "업무 409":
        assert send(api, ADMIN, op["access_token"], body)[0] == 201
        again = (409, "SANCTION_ALREADY_EXISTS")
    before, token = traces(api, sig, user.id, h), short_token("admin", op["access_token"])
    where = ("operators", "operator_id", op["operator_id"]) if step in ("시작", "재전송") else ("signals", "signal_id", sig)
    assert outlive(api, *where, lambda: send(api, ADMIN, token, body, h)) == (401, "UNAUTHORIZED", None)
    assert traces(api, sig, user.id, h) == before
    assert send(api, ADMIN, op["access_token"], body, h)[:2] == again
    assert api.sql("select count(*) from sanctions where signal_id = %s", sig) == [(1,)]


@pytest.mark.parametrize("name, status, error", [
    ("audit", 500, "INTERNAL_SERVER_ERROR"), ("_notify", 500, "INTERNAL_SERVER_ERROR"), ("만료", 401, "UNAUTHORIZED")])
def test_failure_rolls_back_everything_and_the_key(api, operator, monkeypatch, name, status, error):  # noqa: F811
    user, op, h = person(api, "customer"), operator("ADMIN"), key()
    sig = signal(api, user.id)
    before = traces(api, sig, user.id, h)

    async def crash(*args, **kwargs):
        raise RuntimeError("쓰기 실패")

    async def expire(conn, *args):
        """처리하는 사이 세션이 끝난 경우. 같은 트랜잭션이라 함께 되돌려진다."""
        await conn.execute("update admin_sessions set expires_at = clock_timestamp() where operator_id = %s", (op["operator_id"],))
    with monkeypatch.context() as patch:
        patch.setattr(moderation, "_notify" if name == "만료" else name, expire if name == "만료" else crash)
        api("POST", ADMIN, op["access_token"], status, error, json=direct(sig, user.id), headers=h)
    assert traces(api, sig, user.id, h) == before and before[-1] == []
    assert api("POST", ADMIN, op["access_token"], 201, json=direct(sig, user.id), headers=h)["status"] == "ISSUED"


def test_failed_review_keeps_the_sanction(api, operator, monkeypatch):  # noqa: F811
    first, second, user, h = operator("ADMIN"), operator("ADMIN"), person(api, "customer"), key()
    sid = warn(api, first, user.id)
    aid = api("POST", f"{MINE}/{sid}/appeals", user.token, 201, json={"grounds": "확인"})["appeal_id"]
    path, body = f"{APPEALS}/{aid}/decisions", {"decision": "OVERTURNED", "result_reason": "인용"}

    async def crash(*args, **kwargs):
        raise RuntimeError("알림 실패")
    with monkeypatch.context() as patch:
        patch.setattr(moderation, "_notify", crash)
        api("POST", path, second["access_token"], 500, "INTERNAL_SERVER_ERROR", json=body, headers=h)
    assert api.sql("select status, revoked_at from sanctions where sanction_id = %s", sid) == [("ISSUED", None)]
    assert api.sql("select status, decided_at from appeals where appeal_id = %s", aid) == [("RECEIVED", None)]
    assert api("POST", path, second["access_token"], json=body, headers=h)["sanction_status"] == "REVOKED"


# --- 기존 호출·예약과의 경계

def test_stored_limit_blocks_until_the_appeal_is_accepted(api, operator, booking):  # noqa: F811
    me, op = customer(api), operator("ADMIN")
    sid = limit(api, me.id)
    [seen] = api("GET", MINE, me.token)["items"]
    assert (seen["restriction_id"], seen["source_type"], seen["action"], seen["reason"]) == (sid, "AUTO", "CALL_LIMIT", AUTO_REASON)
    api("POST", f"{ADMIN}/{sid}/revocation", op["access_token"], 409, "INVALID_SANCTION_STATUS", json={"reason": "수동 철회"})
    aid = api("POST", f"{MINE}/{sid}/appeals", me.token, 201, json={"grounds": "통제 확인"}, headers=key())["appeal_id"]
    post(api, me, solo(api, me), 403, "CALL_RESTRICTED")  # 접수만으로 풀리지 않는다
    book(api, me, 403, "CALL_RESTRICTED")
    # 자동 제한은 원조치 담당자가 없어 누구나 심사한다
    done = api("POST", f"{APPEALS}/{aid}/decisions", op["access_token"], json={"decision": "OVERTURNED", "result_reason": "통제 이력 확인"}, headers=key())
    assert done["sanction_status"] == "REVOKED"
    post(api, me, solo(api, me))
    book(api, me)


def test_limit_saved_without_a_start_is_shown_to_the_blocked_customer(api):
    """시작 시각을 적지 않은 제한도 호출을 막는다. 막혔으면 사유를 보고 이의를 낼 수 있어야 한다."""
    me = customer(api)
    sid = add(api, "sanctions", member_id=me.id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="반복 취소")
    post(api, me, solo(api, me), 403, "CALL_RESTRICTED")
    assert [i["restriction_id"] for i in api("GET", MINE, me.token)["items"]] == [sid]
    api("POST", f"{MINE}/{sid}/appeals", me.token, 201, json={"grounds": "확인"})


def test_internal_reason_of_an_automatic_limit_is_hidden(api):
    me = person(api, "customer")
    sid = limit(api, me.id)
    api.sql("update sanctions set reason = '내부 점검 메모' where sanction_id = %s", sid)
    assert [i["reason"] for i in api("GET", MINE, me.token)["items"]] == [AUTO_REASON]
    api.sql("update sanctions set user_reason = '회원 안내' where sanction_id = %s", sid)
    assert [i["reason"] for i in api("GET", MINE, me.token)["items"]] == ["회원 안내"]


def test_warning_does_not_block_and_suspension_does(api, operator):  # noqa: F811
    op, warned, stopped = operator("ADMIN"), customer(api), customer(api)
    warn(api, op, warned.id)
    post(api, warned, solo(api, warned))
    sid = suspend(api, op["access_token"], stopped.id)
    post(api, stopped, solo(api, stopped), 403, "CALL_RESTRICTED")
    api("POST", f"{ADMIN}/{sid}/revocation", op["access_token"], json={"reason": "확인"})
    post(api, stopped, solo(api, stopped))


@pytest.mark.parametrize("is_appeal_first", [True, False])
@pytest.mark.parametrize("kind", ["호출", "예약"])
def test_same_key_with_a_call_or_reservation_does_not_deadlock(api, operator, booking, kind, is_appeal_first):  # noqa: F811
    """먼저 온 쪽이 키를 쥐고 회원을 기다리는 동안 다른 쪽은 키에서 기다린다. 회원을 먼저 잠그면 서로 물린다."""
    me, h = customer(api), key()
    sid = warn(api, operator("ADMIN"), me.id)
    first, second = (201, None), (409, "IDEMPOTENCY_KEY_REUSED")
    body = solo(api, me)

    def appeal():
        return api("POST", f"{MINE}/{sid}/appeals", me.token, *(first if is_appeal_first else second), json={"grounds": "확인"}, headers=h)

    def ask():
        answer = second if is_appeal_first else first
        return post(api, me, body, *answer, h) if kind == "호출" else book(api, me, *answer, h)
    in_order(api, ("select 1 from members where member_id = %s for update", (me.id,)), *((appeal, ask) if is_appeal_first else (ask, appeal)))
    assert api.sql("select count(*) from appeals where sanction_id = %s", sid) == [(int(is_appeal_first),)]
    assert api.sql("select count(*) from idempotency_keys where user_id = %s and key = %s", me.id, h["Idempotency-Key"]) == [(1,)]
