import json
import random
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from accounts.phone import send_sms as real_send_sms

PW = "correct-horse-1"
TERMS = [{"terms_code": c, "terms_version": "1.0", "is_agreed": True} for c in ("SERVICE", "PRIVACY", "LOCATION")]
_n = iter(range(random.randrange(10_000_000, 90_000_000), 99_999_999))


def new_phone():
    return f"010{next(_n)}"


@pytest.fixture(autouse=True)
def sms(monkeypatch, request):
    from accounts import phone
    request.getfixturevalue("redis_").delete("sms:ip:testclient")
    sent = []

    async def send(to, text):
        sent.append((to, text))
    monkeypatch.setattr(phone, "send_sms", send)
    return sent


def key():
    return {"Idempotency-Key": str(uuid.uuid4())}


def code_of(sms):
    return "".join(c for c in sms[-1][1] if c.isdigit())[:6]


def get_proof(api, sms, redis_, phone, purpose="SIGNUP", token=None):
    redis_.delete(f"sms:wait:{phone}")
    sent = api("POST", "/customer/phone-verifications", token, 201, json={"phone": phone, "purpose": purpose})
    return api("POST", f"/customer/phone-verifications/{sent['verification_id']}/verify", token, json={"code": code_of(sms)})["proof"]


def ready_proof(phone, purpose="SIGNUP"):
    import os

    import redis
    proof = f"pf_{uuid.uuid4().hex}"
    asked = {"phone": phone, "purpose": purpose, "member_id": None, "verification_id": f"ver_{uuid.uuid4().hex}"}
    redis.from_url(os.environ["REDIS_URL"]).set(f"sms:proof:{proof}", json.dumps(asked), ex=60)
    return proof


def driver_body(**kw):
    phone = new_phone()
    return {"name": "김도현", "phone": phone, "proof": ready_proof(phone), "password": PW, "password_confirm": PW, "terms": TERMS, **kw}


def signup_body(phone, proof, **kw):
    return {"login_id": f"u{uuid.uuid4().hex[:12]}", "password": PW, "password_confirm": PW, "name": "김윤서", "gender": "FEMALE",
            "birth_date": "2001-03-15", "phone": phone, "proof": proof, "terms": TERMS, "kakao_ticket": None, **kw}


@pytest.fixture
def join(api, sms, redis_):
    def go(**kw):
        phone = new_phone()
        body = signup_body(phone, get_proof(api, sms, redis_, phone), **kw)
        return {**body, **api("POST", "/customer/accounts", None, 201, json=body, headers=key())}
    return go


@pytest.fixture
def join_driver(api):
    def go(**kw):
        body = driver_body(**kw)
        return {**body, **api("POST", "/driver/accounts", None, 201, json=body, headers=key())}
    return go


def test_sms_response_hides_code(api, sms):
    phone = new_phone()
    data = api("POST", "/customer/phone-verifications", None, 201, json={"phone": phone, "purpose": "SIGNUP"})
    assert set(data) == {"verification_id", "expires_in_seconds", "resend_after_seconds"}
    assert (data["expires_in_seconds"], data["resend_after_seconds"]) == (180, 30)
    assert sms[-1][0] == phone and code_of(sms) not in json.dumps(data)


def test_sms_rules(api, sms, redis_):
    send = lambda phone, status=201, error=None, token=None, purpose="SIGNUP": api(  # noqa: E731
        "POST", "/customer/phone-verifications", token, status, error, json={"phone": phone, "purpose": purpose})
    send("0101234", 400, "INVALID_PHONE")
    send("010１２３４５６７８", 400, "INVALID_PHONE")
    send(new_phone(), 401, "UNAUTHORIZED", purpose="PHONE_CHANGE")
    phone = new_phone()
    first = send(phone)
    send(phone, 429, "RESEND_TOO_EARLY")
    old = code_of(sms)
    redis_.delete(f"sms:wait:{phone}")
    send(phone)
    api("POST", f"/customer/phone-verifications/{first['verification_id']}/verify", None, 410, "CODE_EXPIRED", json={"code": old})
    for _ in range(8):
        redis_.delete(f"sms:wait:{phone}")
        send(phone)
    redis_.delete(f"sms:wait:{phone}")
    send(phone, 429, "RESEND_TOO_EARLY")


def test_sms_failure_allows_retry(api, monkeypatch):
    from accounts import phone as module
    from core.http import ApiError
    phone = new_phone()

    async def broken(to, text):
        raise ApiError(502, "SMS_SEND_FAILED", "문자를 보내지 못했습니다.")
    monkeypatch.setattr(module, "send_sms", broken)
    for _ in range(2):
        api("POST", "/customer/phone-verifications", None, 502, "SMS_SEND_FAILED", json={"phone": phone, "purpose": "SIGNUP"})


def test_sms_limit_per_ip_ignores_forged_address(api, redis_):
    redis_.set("sms:ip:203.0.113.9", 100, ex=60)
    api("POST", "/customer/phone-verifications", None, 429, "RESEND_TOO_EARLY", json={"phone": new_phone(), "purpose": "SIGNUP"},
        headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})


def test_sms_ip_limit_does_not_block_the_phone(api, sms, redis_):
    phone = new_phone()
    body = {"phone": phone, "purpose": "SIGNUP"}
    redis_.set("sms:ip:203.0.113.10", 100, ex=60)
    api("POST", "/customer/phone-verifications", None, 429, "RESEND_TOO_EARLY", json=body, headers={"X-Forwarded-For": "203.0.113.10"})
    api("POST", "/customer/phone-verifications", None, 201, json=body)


def test_solapi_request(monkeypatch):
    import asyncio
    import hashlib
    import hmac

    from core.http import ApiError
    seen = {}

    async def post(self, url, json, headers):
        seen.update(url=url, json=json, auth=headers["Authorization"])
        return httpx.Response(seen["status"], request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.delenv("SOLAPI_API_KEY", raising=False)
    with pytest.raises(ApiError) as e:
        asyncio.run(real_send_sms("01012345678", "x"))
    assert e.value.error == "SMS_SEND_FAILED" and not seen

    for name, value in (("SOLAPI_API_KEY", "k"), ("SOLAPI_API_SECRET", "s"), ("SOLAPI_SENDER", "0212345678")):
        monkeypatch.setenv(name, value)
    seen["status"] = 200
    asyncio.run(real_send_sms("01012345678", "hello"))
    part = dict(x.split("=", 1) for x in seen["auth"].removeprefix("HMAC-SHA256 ").split(", "))
    assert part["apiKey"] == "k" and part["signature"] == hmac.new(b"s", (part["date"] + part["salt"]).encode(), hashlib.sha256).hexdigest()
    assert seen["json"] == {"message": {"to": "01012345678", "from": "0212345678", "text": "hello"}}
    seen["status"] = 402
    with pytest.raises(ApiError):
        asyncio.run(real_send_sms("01012345678", "hello"))


def test_wrong_codes(api, sms):
    sent = api("POST", "/customer/phone-verifications", None, 201, json={"phone": new_phone(), "purpose": "SIGNUP"})
    path = f"/customer/phone-verifications/{sent['verification_id']}/verify"
    right = code_of(sms)
    wrong = "000000" if right != "000000" else "111111"
    api("POST", "/customer/phone-verifications/ver_none/verify", None, 404, "VERIFICATION_NOT_FOUND", json={"code": right})
    for _ in range(4):
        api("POST", path, None, 400, "CODE_MISMATCH", json={"code": wrong})
    api("POST", path, None, 429, "CODE_ATTEMPTS_EXCEEDED", json={"code": wrong})
    api("POST", path, None, 410, "CODE_EXPIRED", json={"code": right})


def test_code_gives_one_proof_even_when_racing(api, sms):
    sent = api("POST", "/customer/phone-verifications", None, 201, json={"phone": new_phone(), "purpose": "SIGNUP"})
    path = f"/api/v1/customer/phone-verifications/{sent['verification_id']}/verify"
    with ThreadPoolExecutor(5) as pool:
        codes = list(pool.map(lambda _: api.client.post(path, json={"code": code_of(sms)}).status_code, range(5)))
    assert sorted(codes) == [200, 410, 410, 410, 410]


def test_signup_saves_everything(api, join):
    me = join(terms=TERMS + [{"terms_code": "MARKETING", "terms_version": "1.0", "is_agreed": False}])
    assert me["phone_verified"] and not me["identity_verified"] and me["token_type"] == "Bearer"
    assert me["expires_at"].endswith("Z") and "." not in me["expires_at"]
    assert api("GET", "/customer/auth/me", me["access_token"]) == {
        "member_id": me["member_id"], "name": "김윤서", "phone_verified": True, "identity_verified": False, "is_kakao_linked": False}
    mine = me["member_id"]
    assert api.sql("select terms_code, action from consent_events where member_id = %s order by 1", mine) == [
        ("LOCATION", "AGREED"), ("PRIVACY", "AGREED"), ("SERVICE", "AGREED")]
    assert api.sql("select verification_type, result from verifications where member_id = %s", mine) == [("SMS", "VERIFIED")]
    saved = str(api.sql("select * from idempotency_keys")) + str(api.sql("select * from local_accounts where member_id = %s", mine))
    assert PW not in saved and me["access_token"] not in saved and me["refresh_token"] not in saved


def test_signup_errors(api, sms, redis_, join):
    old = join()
    phone = new_phone()
    good = signup_body(phone, get_proof(api, sms, redis_, phone))

    def fails(status, error, **kw):
        api("POST", "/customer/accounts", None, status, error, json={**good, **kw}, headers=key())
    fails(400, "REQUIRED_TERMS_NOT_AGREED", terms=TERMS[:2])
    fails(400, "PASSWORD_MISMATCH", password_confirm="other-password")
    fails(400, "INVALID_PHONE_PROOF", proof="pf_none")
    fails(400, "INVALID_PHONE_PROOF", phone=new_phone())
    for bad in ({"login_id": "AB"}, {"password": "short", "password_confirm": "short"}, {"name": "  "}, {"birth_date": "2999-01-01"},
                {"gender": "X"}, {"name": "김\x00"}):
        fails(400, "INVALID_REQUEST", **bad)
    fails(409, "LOGIN_ID_ALREADY_EXISTS", login_id=old["login_id"])
    fails(409, "PHONE_ALREADY_REGISTERED", phone=old["phone"], proof=get_proof(api, sms, redis_, old["phone"]))
    api("POST", "/customer/accounts", None, 201, json=good, headers=key())
    fails(400, "INVALID_PHONE_PROOF", login_id="another_id")


def test_proof_works_once_even_if_redis_keeps_it(api, sms, redis_, monkeypatch):
    from accounts import phone as module

    async def keep(proof): pass
    monkeypatch.setattr(module, "drop_proof", keep)
    phone = new_phone()
    body = signup_body(phone, get_proof(api, sms, redis_, phone))
    me = api("POST", "/customer/accounts", None, 201, json=body, headers=key())
    api("POST", "/customer/accounts/me/withdrawals", me["access_token"], json={"is_confirmed": True})
    api("POST", "/customer/accounts", None, 400, "INVALID_PHONE_PROOF", json=body, headers=key())


def test_signup_retry_with_same_key(api, sms, redis_):
    phone, h = new_phone(), key()
    body = signup_body(phone, get_proof(api, sms, redis_, phone))
    first = api("POST", "/customer/accounts", None, 201, json=body, headers=h)
    again = api("POST", "/customer/accounts", None, 201, json=body, headers=h)
    assert again["member_id"] == first["member_id"] and again["refresh_token"] != first["refresh_token"]
    api("POST", "/customer/accounts", None, 409, "IDEMPOTENCY_KEY_REUSED", json={**body, "name": "다른 이름"}, headers=h)
    api("POST", "/customer/accounts/me/withdrawals", first["access_token"], json={"is_confirmed": True})
    api("POST", "/customer/accounts", None, 401, "INVALID_CREDENTIALS", json=body, headers=h)


def test_login_id_availability(api, join):
    me = join()
    path = "/customer/accounts/login-id-availability"
    assert api("GET", path, params={"login_id": me["login_id"]}) == {"login_id": me["login_id"], "is_available": False}
    assert api("GET", path, params={"login_id": "free_id_1"})["is_available"]
    api("GET", path, None, 400, "INVALID_LOGIN_ID", params={"login_id": "한글아이디"})


def login(api, me, status=200, error=None, **kw):
    return api("POST", "/customer/auth/sessions", None, status, error, json={"login_id": me["login_id"], "password": PW, **kw})


def test_login(api, join, join_driver):
    me = join()
    assert login(api, me, device_name="iPhone 17")["member_id"] == me["member_id"]
    login(api, me, 401, "INVALID_CREDENTIALS", password="wrong-password")
    login(api, me, 401, "INVALID_CREDENTIALS", login_id="nobody_here")
    driver = join_driver()
    login(api, me, 403, "NOT_PASSENGER_ACCOUNT", login_id=driver["phone"])
    login(api, me, 401, "INVALID_CREDENTIALS", login_id=driver["phone"], password="wrong-password")
    items = api("GET", "/customer/accounts/me/login-history", me["access_token"])["items"]
    assert [(i["device_name"], i["is_current"]) for i in items] == [("iPhone 17", False), (None, True)]


def test_too_many_logins(api, join):
    me = join()
    for _ in range(10):
        login(api, me, 401, "INVALID_CREDENTIALS", password="wrong-password")
    login(api, me, 429, "TOO_MANY_ATTEMPTS")


def test_suspended_member(api, join):
    me = join()
    api.sql("update members set status = 'SUSPENDED' where member_id = %s", me["member_id"])
    api("GET", "/customer/auth/me", me["access_token"], 401, "UNAUTHORIZED")
    api("POST", "/customer/auth/tokens", None, 401, "INVALID_REFRESH_TOKEN", json={"refresh_token": me["refresh_token"]})
    login(api, me, 403, "MEMBER_SUSPENDED")


def test_refresh_rotates(api, join, join_driver):
    me = join()

    def refresh(token, status=200, error=None):
        return api("POST", "/customer/auth/tokens", None, status, error, json={"refresh_token": token})
    new = refresh(me["refresh_token"])
    assert new["member_id"] == me["member_id"]
    api("GET", "/customer/auth/me", new["access_token"])
    for bad in (me["access_token"], "abc", join_driver()["refresh_token"]):
        refresh(bad, 401, "INVALID_REFRESH_TOKEN")
    api("GET", "/customer/auth/me", new["refresh_token"], 401, "UNAUTHORIZED")
    with ThreadPoolExecutor(5) as pool:
        codes = list(pool.map(lambda _: api.client.post("/api/v1/customer/auth/tokens", json={"refresh_token": new["refresh_token"]}).status_code, range(5)))
    assert codes == [200] * 5


def test_refresh_after_lost_answer_then_reuse(api, join):
    me = join()

    def refresh(token, status=200, error=None):
        return api("POST", "/customer/auth/tokens", None, status, error, json={"refresh_token": token})
    refresh(me["refresh_token"])
    again = refresh(me["refresh_token"])
    api("GET", "/customer/auth/me", again["access_token"])
    api.sql("update sessions set rotated_at = now() - interval '2 minutes' where member_id = %s", me["member_id"])
    refresh(me["refresh_token"], 401, "INVALID_REFRESH_TOKEN")
    refresh(again["refresh_token"], 401, "INVALID_REFRESH_TOKEN")
    api("GET", "/customer/auth/me", again["access_token"], 401, "UNAUTHORIZED")


def test_repeated_refresh_keeps_every_answer_usable(api, join, join_driver):
    for app, me in (("customer", join()), ("driver", join_driver())):
        def refresh(token):
            return api("POST", f"/{app}/auth/tokens", json={"refresh_token": token})["refresh_token"]
        with ThreadPoolExecutor(3) as pool:
            answers = list(pool.map(lambda _: refresh(me["refresh_token"]), range(3)))
        api.sql("update sessions set rotated_at = now() - interval '2 minutes' where %s in (member_id, driver_id)", me.get("member_id") or me["driver_id"])
        for token in answers:
            refresh(token)


def test_logout(api, join):
    me = join()
    other = login(api, me)
    sid = api.sql("select session_id from sessions where member_id = %s order by issued_at limit 1", me["member_id"])[0][0]
    api.sql("insert into push_tokens (session_id, device_id, platform, push_token) values (%s, 'd', 'IOS', %s)", sid, uuid.uuid4().hex)
    assert api("DELETE", "/customer/auth/sessions/current", me["access_token"])["revoked_at"].endswith("Z")
    api("GET", "/customer/auth/me", me["access_token"], 401, "UNAUTHORIZED")
    api("POST", "/customer/auth/tokens", None, 401, "INVALID_REFRESH_TOKEN", json={"refresh_token": me["refresh_token"]})
    api("GET", "/customer/auth/me", other["access_token"])
    assert api.sql("select count(*) from push_tokens where session_id = %s", sid) == [(0,)]


def test_logout_tells_realtime(api, join, redis_):
    from core.redis import REVOKED
    me = join()
    with redis_.pubsub() as ps:
        ps.subscribe(REVOKED)
        ps.get_message(timeout=2)
        api("DELETE", "/customer/auth/sessions/current", me["access_token"])
        msg = ps.get_message(timeout=2)
    assert msg["data"] == api.sql("select session_id from sessions where member_id = %s", me["member_id"])[0][0]


def test_me_and_edit(api, sms, redis_, join):
    me, other = join(), join()
    token = me["access_token"]
    data = api("GET", "/customer/accounts/me", token)
    assert data["phone"] == f"010-****-{me['phone'][-4:]}" and data["login_id"] == me["login_id"]
    assert (data["birth_date"], data["unpaid_amount_krw"], data["is_kakao_linked"]) == ("2001-03-15", 0, False)
    api.sql("update members set identity_verified = true where member_id = %s", me["member_id"])
    assert api("PATCH", "/customer/accounts/me", token, json={"name": me["name"]})["identity_verified"]
    changed = api("PATCH", "/customer/accounts/me", token, json={"name": "김새봄"})
    assert (changed["name"], changed["identity_verified"]) == ("김새봄", False)

    phone = new_phone()
    api("PATCH", "/customer/accounts/me", token, 400, "INVALID_PHONE_PROOF", json={"phone": phone})
    api("PATCH", "/customer/accounts/me", token, 400, "INVALID_REQUEST", json={"name": " "})
    stolen = get_proof(api, sms, redis_, phone, "PHONE_CHANGE", other["access_token"])
    api("PATCH", "/customer/accounts/me", token, 400, "INVALID_PHONE_PROOF", json={"phone": phone, "proof": stolen})
    api("PATCH", "/customer/accounts/me", token, 400, "INVALID_PHONE_PROOF",
        json={"phone": phone, "proof": get_proof(api, sms, redis_, phone)})
    proof = get_proof(api, sms, redis_, phone, "PHONE_CHANGE", token)
    assert api("PATCH", "/customer/accounts/me", token, json={"phone": phone, "proof": proof})["phone"].endswith(phone[-4:])
    taken = get_proof(api, sms, redis_, other["phone"], "PHONE_CHANGE", token)
    api("PATCH", "/customer/accounts/me", token, 409, "PHONE_ALREADY_REGISTERED", json={"phone": other["phone"], "proof": taken})


def test_call_and_debt_block_leaving(api, join):
    me = join()
    mine, token = me["member_id"], me["access_token"]
    party, = api.sql("insert into parties (party_status, mode) values ('REQUESTED', 'SOLO') returning party_id")[0]
    ptc, = api.sql("insert into party_members (party_id, member_id, role, invite_status, invite_seq)"
                   " values (%s, %s, 'REPRESENTATIVE', 'ACCEPTED', 1) returning participant_id", party, mine)[0]
    call = str(uuid.uuid4())
    api.sql("set session_replication_role = replica")
    api.sql("insert into calls (call_id, party_id, policy_id, origin, origin_name, mode, payment_type, request_key)"
            " values (%s, %s, 'x', 'SRID=4326;POINT(127 37)', '문', 'SOLO', 'CARD', %s)", call, party, call)
    api.sql("insert into trip_passengers (ride_id, trip_party_id, participant_id) values (%s, 'x', %s)", "r" + call, ptc)
    api.sql("insert into order_shares (order_id, ride_id, amount, effective_amount, basis, settlement_status)"
            " values ('x', %s, 9000, 8000, '{}', 'BILLED')", "r" + call)
    api.sql("set session_replication_role = default")
    api("DELETE", "/customer/auth/sessions/current", token, 409, "ACTIVE_CALL_EXISTS")
    api("POST", "/customer/accounts/me/withdrawals", token, 409, "ACTIVE_CALL_EXISTS", json={"is_confirmed": True})
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", call)
    assert api("GET", "/customer/accounts/me", token)["unpaid_amount_krw"] == 8000
    api("POST", "/customer/accounts/me/withdrawals", token, 409, "UNPAID_SHARE_EXISTS", json={"is_confirmed": True})
    api.sql("update order_shares set status = 'PAID', paid_at = now() where ride_id = %s", "r" + call)
    api("POST", "/customer/accounts/me/withdrawals", token, json={"is_confirmed": True})


def test_withdrawal(api, sms, redis_, join):
    me = join()
    other = login(api, me)
    api("POST", "/customer/accounts/me/withdrawals", me["access_token"], 400, "INVALID_REQUEST", json={"is_confirmed": False})
    done = api("POST", "/customer/accounts/me/withdrawals", me["access_token"], json={"is_confirmed": True, "reason": "이용 빈도가 낮아요"})
    assert done["member_status"] == "WITHDRAWN" and done["withdrawn_at"].endswith("Z")
    for token in (me["access_token"], other["access_token"]):
        api("GET", "/customer/auth/me", token, 401, "UNAUTHORIZED")
    login(api, me, 401, "INVALID_CREDENTIALS")
    proof = get_proof(api, sms, redis_, me["phone"])
    api("POST", "/customer/accounts", None, 201, json=signup_body(me["phone"], proof, login_id=me["login_id"]), headers=key())


@pytest.fixture
def kakao(monkeypatch):
    from accounts import kakao as module
    monkeypatch.setenv("KAKAO_REST_API_KEY", "test-rest-key")
    state = {"user": {"id": 1}, "fail": False}

    def answer(req):
        if state["fail"]:
            return httpx.Response(500)
        if req.url.path == "/oauth/token":
            state["form"] = parse_qs(req.content.decode())
            return httpx.Response(200, json={"access_token": "kakao-token"})
        assert req.headers["authorization"] == "Bearer kakao-token"
        return httpx.Response(200, json=state["user"])
    monkeypatch.setattr(module, "transport", httpx.MockTransport(answer))
    return state


def kakao_login(api, status=200, failure=None, app="customer", **kw):
    start = api("GET", f"/{app}/auth/kakao/start")
    return api("GET", f"/{app}/auth/kakao/callback", None, status, failure, params={"code": "c", "state": start["state"], **kw})


def test_kakao_start(api, kakao):
    start = api("GET", "/customer/auth/kakao/start")
    q = parse_qs(urlsplit(start["authorize_url"]).query)
    assert start["authorize_url"].startswith("https://kauth.kakao.com/oauth/authorize?")
    assert (q["client_id"], q["response_type"], q["state"], q["redirect_uri"]) == (
        ["test-rest-key"], ["code"], [start["state"]], [start["redirect_uri"]])
    assert start["redirect_uri"].endswith("/api/v1/customer/auth/kakao/callback")
    api("GET", "/customer/auth/kakao/callback", params={"code": "c", "state": start["state"]})
    assert kakao["form"]["redirect_uri"] == [start["redirect_uri"]]
    api("GET", "/customer/auth/kakao/callback", None, 401, "INVALID_OAUTH_STATE", params={"code": "c", "state": start["state"]})


def test_kakao_errors(api, kakao, monkeypatch):
    kakao_login(api, 400, "KAKAO_LOGIN_CANCELED", code=None, error="access_denied")
    kakao["fail"] = True
    kakao_login(api, 502, "KAKAO_UNAVAILABLE")
    monkeypatch.delenv("KAKAO_REST_API_KEY")
    api("GET", "/customer/auth/kakao/start", None, 502, "KAKAO_UNAVAILABLE")


def test_kakao_rejection_logs_error_code(api, kakao, monkeypatch, caplog):
    from accounts import kakao as module
    body = {"code": "-01012345678", "error_description": "test-rest-key kakao-token", "error_code": "KOE010"}
    monkeypatch.setattr(module, "transport", httpx.MockTransport(lambda request: httpx.Response(401, json=body)))
    monkeypatch.setattr(module.log, "propagate", True)
    kakao_login(api, 502, "KAKAO_UNAVAILABLE")
    assert "KOE010" in caplog.text
    assert not any(secret in caplog.text for secret in ("test-rest-key", "kakao-token", "01012345678"))


def kakao_body(ticket, **kw):
    return {"kakao_ticket": ticket, "name": "김윤서", "gender": "FEMALE", "birth_date": "2001-03-15", "terms": TERMS, **kw}


def kakao_user(phone, **kw):
    return {"id": int(phone), "kakao_account": {
        "name": "김윤서", "gender": "female", "birthyear": "2001", "birthday": "0315", "birthday_type": "SOLAR",
        "phone_number": f"+82 10-{phone[3:7]}-{phone[7:]}", **kw}}


def test_kakao_signup_then_login(api, kakao):
    phone = new_phone()
    kakao["user"] = kakao_user(phone)
    data = kakao_login(api)
    assert (data["result"], data["session"]) == ("SIGNUP_REQUIRED", None)
    assert data["prefill"] == {"name": "김윤서", "gender": "FEMALE", "birth_date": "2001-03-15", "phone": phone}
    me = api("POST", "/customer/accounts", None, 201, json=kakao_body(data["kakao_ticket"]), headers=key())
    assert me["phone_verified"]
    mine = api("GET", "/customer/accounts/me", me["access_token"])
    assert (mine["login_id"], mine["phone"], mine["is_kakao_linked"]) == (None, f"010-****-{phone[7:]}", True)
    again = kakao_login(api)
    assert (again["result"], again["session"]["member_id"], again["kakao_ticket"]) == ("LOGGED_IN", me["member_id"], None)
    api("POST", "/customer/accounts/me/withdrawals", me["access_token"], json={"is_confirmed": True})
    assert kakao_login(api)["result"] == "SIGNUP_REQUIRED"


def test_kakao_signup_without_phone_then_add_one(api, sms, redis_, kakao):
    phone = new_phone()
    kakao["user"] = {"id": int(phone)}
    data = kakao_login(api)
    assert data["prefill"] == {"name": None, "gender": None, "birth_date": None, "phone": None}
    me = api("POST", "/customer/accounts", None, 201, json=kakao_body(data["kakao_ticket"]), headers=key())
    assert not me["phone_verified"]
    mine = api("GET", "/customer/accounts/me", me["access_token"])
    assert (mine["phone"], mine["phone_verified"]) == (None, False)
    api.sql("update members set identity_verified = true where member_id = %s", me["member_id"])
    renamed = api("PATCH", "/customer/accounts/me", me["access_token"], json={"name": "김윤서"})
    assert (renamed["phone"], renamed["identity_verified"]) == (None, True)
    proof = get_proof(api, sms, redis_, phone, "PHONE_CHANGE", me["access_token"])
    added = api("PATCH", "/customer/accounts/me", me["access_token"], json={"phone": phone, "proof": proof})
    assert (added["phone"], added["phone_verified"]) == (f"010-****-{phone[7:]}", True)


def test_kakao_signup_errors(api, kakao, join):
    old = join()
    phone = new_phone()
    kakao["user"] = kakao_user(phone)
    ticket = kakao_login(api)["kakao_ticket"]

    def sign_up(status, error, **kw):
        api("POST", "/customer/accounts", None, status, error, json=kakao_body(ticket, **kw), headers=key())
    sign_up(400, "REQUIRED_TERMS_NOT_AGREED", terms=TERMS[:1])
    sign_up(400, "INVALID_REQUEST", phone=new_phone())
    sign_up(400, "INVALID_REQUEST", login_id="someone_1", password=PW, password_confirm=PW)
    sign_up(400, "INVALID_REQUEST", kakao_ticket="kt_unknown")
    sign_up(400, "INVALID_REQUEST", kakao_ticket=None)
    api.sql("update members set phone = %s where member_id = %s", phone, old["member_id"])
    sign_up(409, "PHONE_ALREADY_REGISTERED")


def test_kakao_signup_retry_and_race(api, redis_, kakao):
    kakao["user"] = kakao_user(new_phone())
    body, h = kakao_body(kakao_login(api)["kakao_ticket"]), key()
    first = api("POST", "/customer/accounts", None, 201, json=body, headers=h)
    assert api("POST", "/customer/accounts", None, 201, json=body, headers=h)["member_id"] == first["member_id"]
    api("POST", "/customer/accounts", None, 409, "PHONE_ALREADY_REGISTERED", json=body, headers=key())
    redis_.delete(f"kakao:customer:ticket:{body['kakao_ticket']}")
    api("POST", "/customer/accounts", None, 400, "INVALID_REQUEST", json=body, headers=h)
    kakao["user"] = {"id": int(new_phone())}
    tickets = [kakao_login(api)["kakao_ticket"] for _ in range(2)]
    api("POST", "/customer/accounts", None, 201, json=kakao_body(tickets[0]), headers=key())
    api("POST", "/customer/accounts", None, 409, "SOCIAL_ACCOUNT_ALREADY_LINKED", json=kakao_body(tickets[1]), headers=key())


@pytest.mark.parametrize("account", [{"birthday": "0230"}, {"birthday_type": "LUNAR"}, {"birthyear": None}, {"birthyear": "1800"}])
def test_kakao_unusable_birthday_is_left_blank(api, kakao, account):
    kakao["user"] = kakao_user(new_phone(), **account)
    prefill = kakao_login(api)["prefill"]
    assert (prefill["birth_date"], prefill["gender"]) == (None, "FEMALE")


def test_kakao_link(api, kakao, join):
    me, other = join(), join()
    kakao["user"] = {"id": int(me["phone"]) + 1, "kakao_account": {"phone_number": f"+82 10-{me['phone'][3:7]}-{me['phone'][7:]}"}}
    data = kakao_login(api)
    assert data["result"] == "LINK_REQUIRED"
    assert not api("GET", "/customer/auth/me", me["access_token"])["is_kakao_linked"]

    def link(who, ticket, status=200, error=None, agreed=True):
        return api("POST", "/customer/auth/social-links", who["access_token"], status, error, json={"kakao_ticket": ticket, "is_agreed": agreed})
    link(me, data["kakao_ticket"], 400, "LINK_CONSENT_REQUIRED", agreed=False)
    assert link(me, data["kakao_ticket"])["provider"] == "KAKAO"
    assert link(me, data["kakao_ticket"])["provider"] == "KAKAO"
    link(other, data["kakao_ticket"], 409, "SOCIAL_ACCOUNT_ALREADY_LINKED")
    kakao_ticket = redis_ticket(api, kakao["user"]["id"])
    link(me, kakao_ticket)
    link(other, redis_ticket(api, kakao["user"]["id"]), 409, "SOCIAL_ACCOUNT_ALREADY_LINKED")


def redis_ticket(api, kakao_id):
    import os

    import redis
    ticket = f"kt_{uuid.uuid4().hex}"
    redis.from_url(os.environ["REDIS_URL"]).set(f"kakao:customer:ticket:{ticket}", str(kakao_id), ex=60)
    return ticket


def kakao_driver(ticket, **kw):
    return {"name": "김도현", "terms": TERMS, "kakao_ticket": ticket, **kw}


def kakao_driver_user(kakao, phone=None):
    account = {"name": "김도현"} | ({"phone_number": f"+82 10-{phone[3:7]}-{phone[7:]}"} if phone else {})
    kakao["user"] = {"id": uuid.uuid4().int % 10**15, "kakao_account": account}


def test_driver_kakao_signup(api, kakao):
    phone, h, path = new_phone(), key(), "/driver/accounts"
    kakao_driver_user(kakao, phone)
    data = kakao_login(api, app="driver")
    assert (data["result"], data["session"], data["prefill"]) == ("SIGNUP_REQUIRED", None, {"name": "김도현", "phone": phone})
    body = kakao_driver(data["kakao_ticket"])
    api("POST", path, None, 400, "REQUIRED_TERMS_NOT_AGREED", json={**body, "terms": TERMS[:1]}, headers=key())
    api("POST", path, None, 400, "INVALID_REQUEST", json={**body, "password": PW, "password_confirm": PW}, headers=key())
    me = api("POST", path, None, 201, json=body, headers=h)
    assert me["approval_status"] == "PENDING"
    assert api("POST", path, None, 201, json=body, headers=h)["driver_id"] == me["driver_id"]
    api("POST", path, None, 409, "PHONE_ALREADY_REGISTERED", json=body, headers=key())
    assert api.sql("select phone, password_hash from drivers where driver_id = %s", me["driver_id"]) == [(phone, None)]
    again = kakao_login(api, app="driver")
    assert (again["result"], again["session"]["driver_id"], again["session"]["approval_status"]) == ("LOGGED_IN", me["driver_id"], "PENDING")
    api("POST", "/driver/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"phone": phone, "password": PW})
    api.sql("update drivers set status = 'SUSPENDED' where driver_id = %s", me["driver_id"])
    kakao_login(api, 403, "DRIVER_SUSPENDED", app="driver")


def test_driver_kakao_signup_without_phone(api, kakao):
    kakao_driver_user(kakao)
    ticket, phone = kakao_login(api, app="driver")["kakao_ticket"], new_phone()
    path, body = "/driver/accounts", kakao_driver(ticket)
    api("POST", path, None, 400, "INVALID_PHONE_PROOF", json=body, headers=key())
    api("POST", path, None, 400, "INVALID_PHONE_PROOF", json={**body, "phone": phone, "proof": "pf_none"}, headers=key())
    me = api("POST", path, None, 201, json={**body, "phone": phone, "proof": ready_proof(phone)}, headers=key())
    assert api.sql("select phone from drivers where driver_id = %s", me["driver_id"]) == [(phone,)]


def test_driver_kakao_link(api, kakao, join_driver):
    me, other = join_driver(), join_driver()
    kakao_driver_user(kakao, me["phone"])
    data = kakao_login(api, app="driver")
    assert data["result"] == "LINK_REQUIRED"
    api("POST", "/driver/accounts", None, 409, "PHONE_ALREADY_REGISTERED", json=kakao_driver(data["kakao_ticket"]), headers=key())

    def link(who, ticket, status=200, error=None, agreed=True):
        return api("POST", "/driver/auth/social-links", who["access_token"], status, error, json={"kakao_ticket": ticket, "is_agreed": agreed})
    link(me, data["kakao_ticket"], 400, "LINK_CONSENT_REQUIRED", agreed=False)
    assert link(me, data["kakao_ticket"])["provider"] == "KAKAO"
    link(me, data["kakao_ticket"])
    link(other, data["kakao_ticket"], 409, "SOCIAL_ACCOUNT_ALREADY_LINKED")
    assert kakao_login(api, app="driver")["session"]["driver_id"] == me["driver_id"]
    kakao_driver_user(kakao)
    link(me, kakao_login(api, app="driver")["kakao_ticket"], 409, "SOCIAL_ACCOUNT_ALREADY_LINKED")


def test_driver_kakao_after_withdrawal(api, kakao):
    kakao_driver_user(kakao, new_phone())
    me = api("POST", "/driver/accounts", None, 201, json=kakao_driver(kakao_login(api, app="driver")["kakao_ticket"]), headers=key())
    api("POST", "/driver/accounts/me/withdrawals", me["access_token"], json={"is_confirmed": True})
    data = kakao_login(api, app="driver")
    assert data["result"] == "SIGNUP_REQUIRED"
    assert api("POST", "/driver/accounts", None, 201, json=kakao_driver(data["kakao_ticket"]), headers=key())["driver_id"] != me["driver_id"]


def test_kakao_apps_are_separate(api, kakao, join_driver):
    kakao_driver_user(kakao, new_phone())
    start = api("GET", "/customer/auth/kakao/start")
    api("GET", "/driver/auth/kakao/callback", None, 401, "INVALID_OAUTH_STATE", params={"code": "c", "state": start["state"]})
    ticket = kakao_login(api)["kakao_ticket"]
    api("POST", "/driver/accounts", None, 400, "INVALID_REQUEST", json=kakao_driver(ticket), headers=key())
    api("POST", "/driver/auth/social-links", join_driver()["access_token"], 400, "INVALID_REQUEST", json={"kakao_ticket": ticket, "is_agreed": True})


def test_driver(api, join_driver):
    me = join_driver()
    assert me["approval_status"] == "PENDING"
    body = {"phone": me["phone"], "password": PW, "device_name": "Galaxy S26"}
    path = "/driver/auth/sessions"
    assert api("POST", path, json=body)["driver_id"] == me["driver_id"]
    api("POST", path, None, 401, "INVALID_CREDENTIALS", json={**body, "password": "wrong-password"})
    new = api("POST", "/driver/auth/tokens", json={"refresh_token": me["refresh_token"]})
    assert new["approval_status"] == "PENDING"
    api("GET", "/customer/auth/me", new["access_token"], 401, "UNAUTHORIZED")
    api("POST", "/driver/accounts", None, 409, "PHONE_ALREADY_REGISTERED", headers=key(),
        json=driver_body(phone=me["phone"], proof=ready_proof(me["phone"])))
    for terms in ([], TERMS[1:], TERMS[:1] + TERMS[2:], TERMS[:2]):
        api("POST", "/driver/accounts", None, 400, "REQUIRED_TERMS_NOT_AGREED", headers=key(), json=driver_body(terms=terms))

    api.sql("set session_replication_role = replica")
    api.sql("insert into shifts (driver_id, vehicle_id, registration_id) values (%s, 'v', 'r')", me["driver_id"])
    api.sql("set session_replication_role = default")
    api("DELETE", "/driver/auth/sessions/current", new["access_token"], 409, "SHIFT_ACTIVE")
    api.sql("update shifts set duty_status = 'OFFLINE', offline_at = now() where driver_id = %s", me["driver_id"])
    api("DELETE", "/driver/auth/sessions/current", new["access_token"])
    api("DELETE", "/driver/auth/sessions/current", new["access_token"], 401, "UNAUTHORIZED")
    api.sql("update drivers set status = 'SUSPENDED' where driver_id = %s", me["driver_id"])
    api("POST", path, None, 403, "DRIVER_SUSPENDED", json=body)


def test_driver_signup_needs_own_phone(api, sms, redis_):
    phone, h = new_phone(), key()
    body = driver_body(phone=phone, proof=get_proof(api, sms, redis_, phone))
    path = "/driver/accounts"
    api("POST", path, None, 400, "INVALID_REQUEST", json={k: v for k, v in body.items() if k != "proof"}, headers=key())
    for bad in ({"proof": "pf_none"}, {"phone": new_phone()}, {"proof": ready_proof(phone, "PHONE_CHANGE")}):
        api("POST", path, None, 400, "INVALID_PHONE_PROOF", json={**body, **bad}, headers=key())
    me = api("POST", path, None, 201, json=body, headers=h)
    assert api("POST", path, None, 201, json=body, headers=h)["driver_id"] == me["driver_id"]
    api("POST", path, None, 400, "INVALID_PHONE_PROOF", json=body, headers=key())


def test_operator(api):
    from core.passwords import hash_now
    account = f"OP-{uuid.uuid4().hex[:6]}"
    op, = api.sql("insert into operators (auth_subject, password_hash, display_name, role) values (%s, %s, '이하늘', 'CUSTOMER_SUPPORT')"
                  " returning operator_id", account, hash_now(PW))[0]
    body = {"operator_account": account, "password": PW}
    path = "/admin/auth/sessions"
    api("POST", path, None, 401, "INVALID_CREDENTIALS", json={**body, "password": "wrong-password"})
    api("POST", path, None, 401, "INVALID_CREDENTIALS", json={**body, "operator_account": account + "x"})
    me = api("POST", path, json=body)
    assert me["operator_id"] == op and {"CASE_READ", "CASE_WRITE"} <= set(me["permissions"]) and "refresh_token" not in me
    seen = api("GET", "/admin/auth/me", me["access_token"])
    assert seen == {k: me[k] for k in ("operator_id", "display_name", "role", "permissions", "expires_at")}
    api.sql("update operators set role = 'ADMIN' where operator_id = %s", op)
    assert "AUDIT_READ" in api("GET", "/admin/auth/me", me["access_token"])["permissions"]
    api("DELETE", "/admin/auth/sessions/current", me["access_token"])
    api("GET", "/admin/auth/me", me["access_token"], 401, "UNAUTHORIZED")
    second = api("POST", path, json=body)
    api.sql("update operators set status = 'DISABLED' where operator_id = %s", op)
    api("GET", "/admin/auth/me", second["access_token"], 401, "UNAUTHORIZED")
    api("POST", path, None, 403, "OPERATOR_INACTIVE", json=body)
    logs = api.sql("select action, action_group, result from audit_logs where target_key like %s or operator_id = %s order by created_at", account + "%", op)
    assert logs == [("LOGIN", "LOGIN", "FAILED"), ("LOGIN", "LOGIN", "FAILED"), ("LOGIN", "LOGIN", "SUCCEEDED"),
                    ("LOGOUT", "LOGIN", "SUCCEEDED"), ("LOGIN", "LOGIN", "SUCCEEDED"), ("LOGIN", "LOGIN", "FAILED")]
    for _ in range(9):
        api("POST", path, None, 401, "INVALID_CREDENTIALS", json={**body, "password": "wrong-password"})
    api("POST", path, None, 429, "TOO_MANY_ATTEMPTS", json=body)
    assert api.sql("select reason from audit_logs where operator_id is null and target_key = %s", account) == [("TOO_MANY_ATTEMPTS",)]


def test_withdrawal_during_login_leaves_no_session(api, join, monkeypatch):
    from accounts import customer
    me, real = join(), customer.check_password

    async def slow(password, saved):
        ok = await real(password, saved)
        api.sql("update members set status = 'WITHDRAWN', withdrawn_at = now() where member_id = %s", me["member_id"])
        return ok
    monkeypatch.setattr(customer, "check_password", slow)
    login(api, me, 401, "UNAUTHORIZED")
    assert api.sql("select count(*) from sessions where member_id = %s", me["member_id"]) == [(1,)]


def test_operator_disabled_during_login(api, monkeypatch):
    from accounts import operator
    from core.passwords import hash_now
    account, real = f"OP-{uuid.uuid4().hex[:6]}", operator.check_password
    api.sql("insert into operators (auth_subject, password_hash, display_name, role) values (%s, %s, '이하늘', 'ADMIN')", account, hash_now(PW))

    async def slow(password, saved):
        ok = await real(password, saved)
        api.sql("update operators set status = 'DISABLED' where auth_subject = %s", account)
        return ok
    monkeypatch.setattr(operator, "check_password", slow)
    api("POST", "/admin/auth/sessions", None, 403, "OPERATOR_INACTIVE", json={"operator_account": account, "password": PW})
    assert api.sql("select count(*) from admin_sessions join operators using (operator_id) where auth_subject = %s", account) == [(0,)]


def test_old_driver_signup_never_opens_new_account(api):
    body, h = driver_body(), key()
    old = api("POST", "/driver/accounts", None, 201, json=body, headers=h)
    api.sql("update drivers set status = 'WITHDRAWN', withdrawn_at = now() where driver_id = %s", old["driver_id"])
    api("POST", "/driver/accounts", None, 201, json={**body, "proof": ready_proof(body["phone"])}, headers=key())
    api("POST", "/driver/accounts", None, 401, "INVALID_CREDENTIALS", json=body, headers=h)
    api("POST", "/driver/accounts", None, 400, "INVALID_REQUEST", json={**body, "password_confirm": "other-password"}, headers=key())


def test_signup_retry_shows_current_identity(api, sms, redis_):
    phone, h = new_phone(), key()
    body = signup_body(phone, get_proof(api, sms, redis_, phone))
    me = api("POST", "/customer/accounts", None, 201, json=body, headers=h)
    api.sql("update members set identity_verified = true where member_id = %s", me["member_id"])
    assert api("POST", "/customer/accounts", None, 201, json=body, headers=h)["identity_verified"]


@pytest.mark.parametrize("user", [{"id": 1, "kakao_account": "x"}, {"id": 1, "kakao_account": {"phone_number": 82}}, [], {"id": None}])
def test_kakao_strange_answer(api, kakao, user):
    kakao["user"] = user
    kakao_login(api, 502, "KAKAO_UNAVAILABLE")


def test_cleanup_failure_does_not_fail_finished_work(api, join, monkeypatch):
    import redis.exceptions

    from core import redis as module
    me = join()

    async def down(*keys):
        raise redis.exceptions.ConnectionError()
    monkeypatch.setattr(module.r, "delete", down)
    login(api, me)
