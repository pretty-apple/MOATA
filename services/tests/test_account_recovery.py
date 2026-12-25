from datetime import date, timedelta

import psycopg
import pytest
from test_accounts import PW, driver_body, get_proof, join, join_driver, key, new_phone, ready_proof, signup_body, sms  # noqa: F401

NEW_PW = "brand-new-pass-2"
LOOKUP, RESET = "/customer/auth/login-id-lookups", "/customer/auth/password-resets"


def reset(api, phone, proof, status=200, error=None, headers=None, **kw):
    return api("POST", RESET, None, status, error, headers=headers or key(),
               json={"phone": phone, "proof": proof, "password": NEW_PW, "password_confirm": NEW_PW, **kw})


def test_passenger_finds_id_and_resets_password(api, sms, redis_, join):  # noqa: F811
    me = join()
    proof, h = get_proof(api, sms, redis_, me["phone"], "PASSWORD_RESET"), key()
    assert api("POST", LOOKUP, None, json={"phone": me["phone"], "proof": proof}) == {"login_id": me["login_id"], "is_kakao_linked": False}
    first = reset(api, me["phone"], proof, headers=h)
    assert first["reset_at"].endswith("Z") and reset(api, me["phone"], proof, headers=h) == first
    api("GET", "/customer/accounts/me", me["access_token"], 401, "UNAUTHORIZED")
    api("POST", "/customer/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"login_id": me["login_id"], "password": PW})
    api("POST", "/customer/auth/sessions", json={"login_id": me["login_id"], "password": NEW_PW})
    reset(api, me["phone"], proof, 400, "INVALID_PHONE_PROOF")
    api("POST", LOOKUP, None, 400, "INVALID_PHONE_PROOF", json={"phone": me["phone"], "proof": proof})


def test_recovery_answers_for_missing_kakao_and_suspended(api, join):  # noqa: F811
    phone = new_phone()
    for path, more in ((LOOKUP, {}), (RESET, {"password": NEW_PW, "password_confirm": NEW_PW})):
        api("POST", path, None, 404, "ACCOUNT_NOT_FOUND", json={"phone": phone, "proof": ready_proof(phone, "PASSWORD_RESET"), **more}, headers=key())
        api("POST", path, None, 400, "INVALID_PHONE_PROOF", json={"phone": phone, "proof": ready_proof(phone), **more}, headers=key())
    [(member,)] = api.sql("insert into members (phone, name, gender, birth_date, phone_verified) values (%s, '김윤서', 'FEMALE', '2001-03-15', true)"
                          " returning member_id", phone)
    api.sql("insert into social_accounts (member_id, provider, provider_user_id) values (%s, 'KAKAO', %s)", member, phone)
    assert api("POST", LOOKUP, None, json={"phone": phone, "proof": ready_proof(phone, "PASSWORD_RESET")}) == {"login_id": None, "is_kakao_linked": True}
    reset(api, phone, ready_proof(phone, "PASSWORD_RESET"), 404, "ACCOUNT_NOT_FOUND")
    me = join()
    api.sql("update members set status = 'SUSPENDED' where member_id = %s", me["member_id"])
    reset(api, me["phone"], ready_proof(me["phone"], "PASSWORD_RESET"), 403, "MEMBER_SUSPENDED")


def test_withdrawn_member_is_not_found(api, join):  # noqa: F811
    me = join()
    api("POST", "/customer/accounts/me/withdrawals", me["access_token"], json={"is_confirmed": True})
    api("POST", LOOKUP, None, 404, "ACCOUNT_NOT_FOUND", json={"phone": me["phone"], "proof": ready_proof(me["phone"], "PASSWORD_RESET")})


def test_signup_retry_during_reset_leaves_no_session(api, monkeypatch):
    from accounts import customer
    phone, h = new_phone(), key()
    body, real = signup_body(phone, ready_proof(phone)), customer.check_password
    api("POST", "/customer/accounts", None, 201, json=body, headers=h)

    async def slow(password, saved):
        ok = await real(password, saved)
        api.sql("update local_accounts set password_hash = 'changed' where login_id = %s", body["login_id"])
        return ok
    monkeypatch.setattr(customer, "check_password", slow)
    api("POST", "/customer/accounts", None, 401, "INVALID_CREDENTIALS", json=body, headers=h)


def test_phone_cannot_change_during_reset(api, join, monkeypatch):  # noqa: F811
    from accounts import phone
    me, real = join(), phone.check_proof

    async def slow(*args):
        with psycopg.connect(api.conn.info.dsn, password=api.conn.info.password, options="-c lock_timeout=300") as other, \
                pytest.raises(psycopg.errors.LockNotAvailable):
            other.execute("update members set phone = %s where member_id = %s", (new_phone(), me["member_id"]))
        return await real(*args)
    monkeypatch.setattr(phone, "check_proof", slow)
    reset(api, me["phone"], ready_proof(me["phone"], "PASSWORD_RESET"))


def test_old_password_login_during_passenger_reset(api, join, monkeypatch):  # noqa: F811
    from accounts import customer
    me, real = join(), customer.check_password

    async def slow(password, saved):
        ok = await real(password, saved)
        api.sql("update local_accounts set password_hash = 'changed' where member_id = %s", me["member_id"])
        return ok
    monkeypatch.setattr(customer, "check_password", slow)
    api("POST", "/customer/auth/sessions", None, 401, "INVALID_CREDENTIALS", json={"login_id": me["login_id"], "password": PW})


@pytest.mark.parametrize("weak", ["12345678", "Password1", "qwer1234", "aaaaaaaa", "password1234", "12345678910", "{phone}!", "dashed", "{login_id}99"])
def test_weak_passwords(api, weak):
    phone = new_phone()
    body = signup_body(phone, ready_proof(phone))
    bad = f"{phone[:3]}-{phone[3:7]}-{phone[7:]}!" if weak == "dashed" else weak.format(phone=phone, login_id=body["login_id"])
    body |= {"password": bad, "password_confirm": bad}
    api("POST", "/customer/accounts", None, 400, "WEAK_PASSWORD", json=body, headers=key())
    if "login_id" not in weak:
        body = driver_body(phone=phone, proof=ready_proof(phone), password=bad, password_confirm=bad)
        api("POST", "/driver/accounts", None, 400, "WEAK_PASSWORD", json=body, headers=key())


def test_weak_password_is_refused_when_resetting(api, join, join_driver):  # noqa: F811
    for me, path in ((join(), RESET), (join_driver(), "/driver/auth/password-resets")):
        api("POST", path, None, 400, "WEAK_PASSWORD", headers=key(), json={
            "phone": me["phone"], "proof": ready_proof(me["phone"], "PASSWORD_RESET"), "password": "12345678", "password_confirm": "12345678"})


def test_only_14_and_older_can_join(api):
    today = date.today()
    birthday = today.replace(year=today.year - 14, day=min(today.day, 28))
    for born, status, error in ((birthday + timedelta(days=5), 400, "UNDER_MINIMUM_AGE"), (birthday - timedelta(days=5), 201, None)):
        phone = new_phone()
        api("POST", "/customer/accounts", None, status, error, json=signup_body(phone, ready_proof(phone), birth_date=str(born)), headers=key())


def test_sms_warns_not_to_share(api, sms):  # noqa: F811
    api("POST", "/customer/phone-verifications", None, 201, json={"phone": new_phone(), "purpose": "SIGNUP"})
    assert "알려주지 마세요" in sms[-1][1] and len(sms[-1][1].encode("euc-kr")) <= 90


def test_reset_opens_a_locked_login(api, sms, redis_, join):  # noqa: F811
    me = join()
    body = {"login_id": me["login_id"], "password": "wrong-password"}
    for _ in range(10):
        api("POST", "/customer/auth/sessions", None, 401, "INVALID_CREDENTIALS", json=body)
    api("POST", "/customer/auth/sessions", None, 429, "TOO_MANY_ATTEMPTS", json=body)
    reset(api, me["phone"], get_proof(api, sms, redis_, me["phone"], "PASSWORD_RESET"))
    api("POST", "/customer/auth/sessions", json={**body, "password": NEW_PW})
