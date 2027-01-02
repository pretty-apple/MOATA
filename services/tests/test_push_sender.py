import asyncio
import json
import uuid

import httpx
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from test_accounts import PW, join, join_driver, sms  # noqa: F401

TOKENS = "/customer/me/push-tokens"


@pytest.fixture(scope="module")
def key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return {"project_id": "moata-test", "client_email": "push@moata-test.example", "private_key": pem.decode()}


class FakeFcm:
    def __init__(self):
        self.sent, self.answers, self.logins, self.login_status, self.relogin_seconds = [], {}, 0, 200, 0

    async def __call__(self, request):
        if request.url.host == "oauth2.googleapis.com":
            self.logins += 1
            if self.logins > 1:
                await asyncio.sleep(self.relogin_seconds)
            return httpx.Response(self.login_status, json={"access_token": f"at_{self.logins}", "expires_in": 3600})
        assert request.url == "https://fcm.googleapis.com/v1/projects/moata-test/messages:send"
        message = json.loads(request.content)["message"]
        self.sent.append((message, request.headers["authorization"]))
        answers = self.answers.get(message["token"], [])
        answer = answers.pop(0) if answers else 200
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        status, code = answer if isinstance(answer, tuple) else (answer, None)
        return httpx.Response(status, json={"error": {"details": [{"errorCode": code}]}} if code else {})

    def tokens(self):
        return [message["token"] for message, _ in self.sent]


@pytest.fixture
def fcm(monkeypatch):
    from notifications import fcm, sender
    fake = FakeFcm()
    monkeypatch.setattr(fcm, "transport", httpx.MockTransport(fake))
    monkeypatch.setattr(sender, "RETRY_SECONDS", 0)
    return fake


@pytest.fixture
def send(api, fcm, key):
    from notifications.fcm import Fcm
    from notifications.sender import send_pending
    api.sql("update notices set result = 'SENT' where result = 'PENDING'")

    async def go(times):
        async with AsyncConnectionPool(api.conn.info.dsn + f" password={api.conn.info.password}", min_size=1, max_size=1, open=False) as db, Fcm(key) as push:
            return [await send_pending(db, push) for _ in range(times)]
    return lambda times=1: asyncio.run(go(times))


def device(api, user, path=TOKENS, platform="ANDROID"):
    token = f"fcm:{uuid.uuid4().hex}"
    api("POST", path, user["access_token"], json={"device_id": uuid.uuid4().hex, "platform": platform, "push_token": token})
    return token


def notice(api, user_id, owner="member_id", category="DISPATCH", event="dispatch.assigned", age=0, payload=None, channel="PUSH", result="PENDING"):
    outbox_id = api.sql(
        "insert into outbox (event_type, entity_kind, entity_key, payload, created_at)"
        " values (%s, 'CALL', 'call_1', %s, now() - make_interval(secs => %s)) returning outbox_id", event, Jsonb(payload or {}), age)[0][0]
    return api.sql(
        f"insert into notices (outbox_id, {owner}, category, title, target_type, target_id, channel, result, recipient_dedupe_key)"
        " values (%s, %s, %s, '택시가 배정됐어요', 'CALL', 'call_1', %s, %s, %s) returning notice_id",
        outbox_id, user_id, category, channel, result, uuid.uuid4().hex)[0][0]


def result(api, notice_id):
    return api.sql("select result, sent_at is not null from notices where notice_id = %s", notice_id)[0]


def in_seconds(api, seconds):
    return api.sql("select to_char((now() + make_interval(secs => %s)) at time zone 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS.MS\"Z\"')", seconds)[0][0]


def test_sends_once_to_every_device_of_the_owner(api, join, fcm, send):  # noqa: F811
    me, other = join(), join()
    second = api("POST", "/customer/auth/sessions", json={"login_id": me["login_id"], "password": PW})
    mine = {device(api, me), device(api, second)}
    device(api, other)
    sent = notice(api, me["member_id"])
    assert send(2) == [1, 0]
    assert len(fcm.sent) == 2 and set(fcm.tokens()) == mine
    assert result(api, sent) == ("SENT", True)
    message, auth = fcm.sent[0]
    assert auth == "Bearer at_1" and fcm.logins == 1
    assert message["notification"] == {"title": "택시가 배정됐어요"}
    assert message["data"] == {"notification_id": sent, "target_type": "CALL", "target_id": "call_1"}
    assert message["android"]["priority"] == "HIGH"
    assert message["android"]["notification"] == {"channel_id": "default", "tag": sent}


def test_notice_without_target(api, join, fcm, send):  # noqa: F811
    me = join()
    device(api, me)
    api.sql("update notices set target_type = null, target_id = null where notice_id = %s", sent := notice(api, me["member_id"]))
    send()
    assert fcm.sent[0][0]["data"] == {"notification_id": sent}


def test_driver_notice(api, join_driver, fcm, send):  # noqa: F811
    me = join_driver()
    token = device(api, me, "/driver/me/push-tokens")
    sent = notice(api, me["driver_id"], owner="driver_id")
    send()
    assert fcm.tokens() == [token] and result(api, sent) == ("SENT", True)


@pytest.mark.parametrize("gone", ["logout", "expired", "suspended", "ios", "none"])
def test_no_push_without_a_live_android_session(api, join, fcm, send, gone):  # noqa: F811
    me = join()
    if gone != "none":
        token = device(api, me, platform="IOS" if gone == "ios" else "ANDROID")
        session = api.sql("select session_id from push_tokens where push_token = %s", token)[0][0]
    if gone == "logout":
        api.sql("update sessions set revoked_at = now() where session_id = %s", session)
    elif gone == "expired":
        api.sql("update sessions set expires_at = now() where session_id = %s", session)
    elif gone == "suspended":
        api.sql("update members set status = 'SUSPENDED' where member_id = %s", me["member_id"])
    sent = notice(api, me["member_id"])
    send()
    assert fcm.sent == [] and result(api, sent) == ("NO_DEVICE", False)


@pytest.mark.parametrize("kw", [
    {"channel": "APP"}, {"result": "SENT"}, {"result": "SENDING"}, {"channel": "APP", "result": "SENT"}])
def test_leaves_other_notices_alone(api, join, fcm, send, kw):  # noqa: F811
    me = join()
    device(api, me)
    kept = notice(api, me["member_id"], **kw)
    assert send() == [0]
    assert fcm.sent == [] and result(api, kept) == (kw.get("result", "PENDING"), False)


@pytest.mark.parametrize("event, field", [("proposal.created", "expires_at"), ("pickup.change_proposed", "expires_at"), ("dispatch.requested", "respond_by"), ("driver.arrived", "boarding_deadline_at")])
def test_deadline_from_the_event(api, join, fcm, send, event, field):  # noqa: F811
    me = join()
    device(api, me)
    late = notice(api, me["member_id"], event=event, payload={field: in_seconds(api, -1)})
    open_ = notice(api, me["member_id"], event=event, payload={field: in_seconds(api, 45)})
    send()
    assert result(api, late) == ("EXPIRED", False) and result(api, open_) == ("SENT", True)
    [(message, _)] = fcm.sent
    assert 30 <= int(message["android"]["ttl"].removesuffix("s")) <= 45


@pytest.mark.parametrize("category, limit", [
    ("INVITATION", 600), ("DISPATCH", 600), ("TRIP", 600), ("PAYMENT", 86400), ("CASE", 86400), ("BENEFIT", 86400)])
def test_old_notices_are_not_sent(api, join, fcm, send, category, limit):  # noqa: F811
    me = join()
    device(api, me)
    late = notice(api, me["member_id"], category=category, age=limit + 1)
    fresh = notice(api, me["member_id"], category=category, age=limit - 60)
    send()
    assert result(api, late) == ("EXPIRED", False) and result(api, fresh) == ("SENT", True)
    [(message, _)] = fcm.sent
    assert 1 <= int(message["android"]["ttl"].removesuffix("s")) <= 60


def test_unregistered_token_is_deleted(api, join, fcm, send):  # noqa: F811
    me = join()
    second = api("POST", "/customer/auth/sessions", json={"login_id": me["login_id"], "password": PW})
    dead, alive = device(api, me), device(api, second)
    fcm.answers[dead] = [(404, "UNREGISTERED")]
    sent = notice(api, me["member_id"])
    send()
    assert result(api, sent) == ("SENT", True)
    assert api.sql("select push_token from push_tokens where push_token = any(%s)", [dead, alive]) == [(alive,)]


@pytest.mark.parametrize("answer", [(400, "INVALID_ARGUMENT"), (403, "SENDER_ID_MISMATCH"), 404, 500, httpx.ReadTimeout("slow")])
def test_failure_is_not_repeated_and_keeps_the_token(api, join, fcm, send, answer):  # noqa: F811
    me = join()
    token = device(api, me)
    fcm.answers[token] = [answer]
    sent = notice(api, me["member_id"])
    send(2)
    assert fcm.tokens() == [token] and result(api, sent) == ("FAILED", False)
    assert api.sql("select 1 from push_tokens where push_token = %s", token)


@pytest.mark.parametrize("status", [401, 429, 503])
def test_refused_push_is_tried_once_more(api, join, fcm, send, status):  # noqa: F811
    me = join()
    token = device(api, me)
    fcm.answers[token] = [status]
    sent = notice(api, me["member_id"])
    send()
    assert fcm.tokens() == [token] * 2 and result(api, sent) == ("SENT", True)
    assert [auth for _, auth in fcm.sent] == (["Bearer at_1", "Bearer at_2"] if status == 401 else ["Bearer at_1"] * 2)


def test_logout_before_the_second_try(api, join, fcm, send):  # noqa: F811
    me = join()
    token = device(api, me)

    def log_out():
        api.sql("update sessions set revoked_at = now() where member_id = %s", me["member_id"])
        return 503
    fcm.answers[token] = [log_out]
    sent = notice(api, me["member_id"])
    send()
    assert fcm.tokens() == [token] and result(api, sent) == ("NO_DEVICE", False)


def test_deadline_passes_while_logging_in_again(api, join, fcm, send):  # noqa: F811
    me = join()
    token = device(api, me)
    fcm.answers[token], fcm.relogin_seconds = [401], 2
    sent = notice(api, me["member_id"], event="proposal.created", payload={"expires_at": in_seconds(api, 2.5)})
    send()
    assert fcm.tokens() == [token] and result(api, sent) == ("EXPIRED", False)


def test_one_bad_push_does_not_stop_the_others(api, join, fcm, send):  # noqa: F811
    first, second = join(), join()
    bad = device(api, first)
    device(api, second)
    fcm.answers[bad] = [RuntimeError("broken")]
    one, two = notice(api, first["member_id"]), notice(api, second["member_id"])
    send()
    assert result(api, one) == ("FAILED", False) and result(api, two) == ("SENT", True)


def test_notices_wait_while_google_login_fails(api, join, fcm, send):  # noqa: F811
    me = join()
    device(api, me)
    waiting = notice(api, me["member_id"])
    fcm.login_status = 500
    with pytest.raises(httpx.HTTPStatusError):
        send()
    assert result(api, waiting) == ("PENDING", False)
    fcm.login_status = 200
    send()
    assert result(api, waiting) == ("SENT", True)


@pytest.mark.parametrize("value", [None, "", "not json", "{}", '{"project_id": "p", "client_email": "e", "private_key": "SECRET-KEY"}'])
def test_worker_runs_without_a_usable_key(monkeypatch, capsys, value):
    from notifications import sender
    monkeypatch.delenv("FCM_SERVICE_ACCOUNT", raising=False)
    if value is not None:
        monkeypatch.setenv("FCM_SERVICE_ACCOUNT", value)
    asyncio.run(asyncio.wait_for(sender.run(), 5))
    out = capsys.readouterr().out
    assert "휴대폰 푸시를 보내지 않음" in out and "SECRET-KEY" not in out


def test_broken_push_does_not_stop_events(url, monkeypatch):
    import worker_outbox
    from notifications import sender
    monkeypatch.setenv("DATABASE_URL", url)
    rounds = []

    async def broken():
        raise OSError("push")

    async def publish(*_):
        rounds.append(1)
        return 0
    monkeypatch.setattr(sender, "run", broken)
    monkeypatch.setattr(worker_outbox, "get_redis", lambda: None)
    monkeypatch.setattr(worker_outbox, "publish_pending", publish)
    with pytest.raises(TimeoutError):
        asyncio.run(asyncio.wait_for(worker_outbox.main(), 2))
    assert len(rounds) > 1


def test_slow_push_does_not_delay_events(api, join, fcm, key, monkeypatch):  # noqa: F811
    import worker_outbox
    from core.config import database_url
    me = join()
    device(api, me)
    api.sql("update notices set result = 'SENT' where result = 'PENDING'")
    notice(api, me["member_id"])
    monkeypatch.setenv("DATABASE_URL", database_url().rsplit("/", 1)[0] + "/" + api.conn.info.dbname)
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT", json.dumps(key))
    published, started = [], asyncio.Event()

    class Redis:
        async def publish(self, _, event):
            published.append(json.loads(event)["type"])

    async def stuck(request):
        started.set()
        await asyncio.sleep(60)

    from notifications import fcm as module
    monkeypatch.setattr(module, "transport", httpx.MockTransport(stuck))
    monkeypatch.setattr(worker_outbox, "get_redis", Redis)

    async def go():
        worker = asyncio.create_task(worker_outbox.main())
        await asyncio.wait_for(started.wait(), 10)
        api.sql("insert into outbox (event_type, entity_kind, entity_key, payload) values ('while.push.is.stuck', 'CALL', 'call_1', '{}')")
        for _ in range(30):
            await asyncio.sleep(0.1)
            if "while.push.is.stuck" in published:
                break
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    asyncio.run(go())
    assert "while.push.is.stuck" in published


def test_event_becomes_a_notice_and_then_a_push(api, fcm, send):
    from test_notice_events import emit, publish
    from test_trips import arrive, make_trip

    x = make_trip(api, [2])
    rider = x.people[0]
    token = device(api, {"access_token": rider.token})
    arrive(api, x)
    publish(api)
    send()
    assert [(m["notification"]["title"], m["data"]["target_id"], m["token"]) for m, _ in fcm.sent] == [
        ("기사님이 승차 지점에 도착했어요", x.calls[0].id, token)]
    publish(api)
    assert send() == [0]
    fcm.sent.clear()
    phone = device(api, {"access_token": x.driver.token}, path="/driver/me/push-tokens")
    for seconds in (15, -1):
        emit(api, "dispatch.requested", x.driver.shift, {"respond_by": in_seconds(api, seconds)}, scope="SHIFT")
    publish(api)
    send()
    assert [(m["notification"]["title"], m["token"]) for m, _ in fcm.sent] == [("새 배차 요청이 왔어요. 시간 안에 답해 주세요", phone)]


@pytest.mark.parametrize("mode", ["on", "pending_off", "before_send_off", "retry_off", "failure", "no_device"])
def test_case_push_checks_setting_and_never_changes_reply(api, join, fcm, send, monkeypatch, mode):  # noqa: F811
    from test_boarding import add
    from test_notice_events import connect

    from notifications import sender
    from notifications.events import CASE_TITLE, make_notices

    me, other = join(), join()
    token = device(api, me) if mode != "no_device" else None
    device(api, other)
    op = add(api, "operators", auth_subject=uuid.uuid4().hex, password_hash="x", display_name="담당", role="CUSTOMER_SUPPORT")
    case = add(api, "cases", member_id=me["member_id"], kind="INQUIRY", category="FARE", original="문의")
    rid = add(api, "replies", case_id=case, operator_id=op, status="SENT", sent_at="2026-12-29T00:00:00Z", body="비공개 본문")
    oid = add(api, "outbox", event_type="case.replied", entity_kind="CASE", entity_key=case, payload=Jsonb({}), dedupe_key=rid)

    async def prepare():
        async with await connect(api) as conn:
            await make_notices(conn, [oid])
            await make_notices(conn, [oid])
    asyncio.run(prepare())
    api.sql("update outbox set published_at = now() where outbox_id = %s", oid)
    [(nid,)] = api.sql("select notice_id from notices where outbox_id = %s and channel = 'PUSH' and result = 'PENDING'", oid)

    def disable():
        api.sql("update members set notification_settings = %s where member_id = %s", Jsonb({"is_case_result_enabled": False}), me["member_id"])
        return 503

    if mode == "pending_off":
        disable()
    elif mode == "before_send_off":
        find = sender._find_devices

        async def turn_off(*args):
            devices = await find(*args)
            disable()
            return devices
        monkeypatch.setattr(sender, "_find_devices", turn_off)
    elif mode == "retry_off":
        fcm.answers[token] = [disable]
    elif mode == "failure":
        fcm.answers[token] = [500]

    assert send(2) == [1, 0]
    assert fcm.tokens() == ([token] if mode in ("on", "retry_off", "failure") else [])
    if fcm.sent:
        message = fcm.sent[0][0]
        assert message["notification"] == {"title": CASE_TITLE}
        assert message["data"] == {"notification_id": nid, "target_type": "CASE", "target_id": case}
        assert "비공개 본문" not in str(message)
    expected = {"failure": "FAILED", "no_device": "NO_DEVICE"}.get(mode, "SENT")
    assert api.sql("select channel, result from notices where outbox_id = %s", oid) == [("APP" if mode.endswith("_off") else "PUSH", expected)]
    assert api.sql("select status, sent_at is not null from replies where reply_id = %s", rid) == [("SENT", True)]
    items = api("GET", "/customer/me/notifications", me["access_token"])["items"]
    assert [item["notification_id"] for item in items] == [nid]
    assert not api("GET", "/customer/me/notifications", other["access_token"])["items"]


def test_only_an_open_recommendation_is_pushed(api, fcm, send):
    from test_boarding import make_shift
    from test_notice_events import emit, publish

    driver = make_shift(api)
    phone = device(api, {"access_token": driver.token}, path="/driver/me/push-tokens")

    def save(status, seconds):
        api.sql("delete from zone_recommendations where recommendation_id = 'zrc-push'")
        api.sql("set session_replication_role = replica")
        api.sql("insert into zone_recommendations (recommendation_id, allocation_id, event_venue_id, shift_id, driver_id, vehicle_id, zone_id, slot_at, slot_end,"
                " status, reasons, distance_meters, drive_seconds, created_at, expires_at, closed_at) select 'zrc-push', 'none', 'none', shift_id, driver_id,"
                " vehicle_id, 'none', now(), now() + interval '5 minutes', %s, '{이유}', 1, 1, now() - interval '1 minute', now() + make_interval(secs => %s),"
                " case when %s = 'CLOSED' then now() end from shifts where shift_id = %s", status, seconds, status, driver.shift)
        api.sql("set session_replication_role = origin")

    try:
        for status, seconds in (("CLOSED", 25), ("OFFERED", -1)):
            save(status, seconds)
            emit(api, "zone.recommended", driver.shift, {"recommendation_id": "zrc-push"}, scope="SHIFT")
            publish(api)
        send()
        assert not fcm.sent
        for is_closed in (True, False):
            save("OFFERED", 25)
            emit(api, "zone.recommended", driver.shift, {"recommendation_id": "zrc-push"}, scope="SHIFT")
            publish(api)
            if is_closed:
                save("CLOSED", 25)
            send()
        [(message, _)] = fcm.sent
        assert message["token"] == phone and int(message["android"]["ttl"].removesuffix("s")) <= 25

        fcm.answers[phone] = [lambda: save("CLOSED", 25) or 503]
        save("OFFERED", 25)
        emit(api, "zone.recommended", driver.shift, {"recommendation_id": "zrc-push"}, scope="SHIFT")
        publish(api)
        send()
        assert len(fcm.sent) == 2

        api.sql("update drivers set is_dispatch_notification_enabled = false where driver_id = (select driver_id from shifts where shift_id = %s)", driver.shift)
        save("OFFERED", 25)
        emit(api, "zone.recommended", driver.shift, {"recommendation_id": "zrc-push"}, scope="SHIFT")
        publish(api)
        send()
        assert len(fcm.sent) == 2
    finally:
        api.sql("delete from zone_recommendations where recommendation_id = 'zrc-push'")
