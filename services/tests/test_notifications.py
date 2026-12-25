import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_accounts import PW, TERMS, join, join_driver, sms  # noqa: F401

SETTINGS = "/customer/me/notification-preferences"
NOTICES = "/customer/me/notifications"
PUSH = "/customer/me/push-tokens"


def notify(api, member_id, category="DISPATCH", minutes=0, target=("CALL", "call_1"), owner="member_id"):
    outbox_id = api.sql(
        "insert into outbox (event_type, entity_kind, entity_key, payload, created_at)"
        " values ('dispatch.assigned', 'CALL', 'call_1', '{}', now() - make_interval(mins => %s)) returning outbox_id", minutes)[0][0]
    return api.sql(
        f"insert into notices (outbox_id, {owner}, category, title, target_type, target_id, channel, result, recipient_dedupe_key)"
        " values (%s, %s, %s, '택시가 배정됐어요', %s, %s, 'PUSH', 'SENT', %s) returning notice_id",
        outbox_id, member_id, category, *target, uuid.uuid4().hex)[0][0]


def device(**kw):
    return {"device_id": f"dev_{uuid.uuid4().hex}", "platform": "ANDROID", "push_token": f"fcm:{uuid.uuid4().hex}", "app_version": "1.0.0", **kw}


def saved(api, column, value):
    return api.sql(f"select push_token, device_id, session_id from push_tokens where {column} = %s", value)


def log_in(api, user):
    return api("POST", "/customer/auth/sessions", json={"login_id": user["login_id"], "password": PW})


def consents(api, user, code):
    return [row[0] for row in api.sql(
        "select action from consent_events where member_id = %s and terms_code = %s order by occurred_at", user["member_id"], code)]


@pytest.mark.parametrize("method, path", [
    ("GET", SETTINGS), ("PATCH", SETTINGS), ("GET", NOTICES), ("PATCH", f"{NOTICES}/ntf_1"), ("POST", PUSH), ("POST", "/driver/me/push-tokens")])
def test_login_required(api, join, join_driver, method, path):  # noqa: F811
    api(method, path, None, 401, "UNAUTHORIZED", json={})
    other = join() if path.startswith("/driver") else join_driver()
    api(method, path, other["access_token"], 401, "UNAUTHORIZED", json={})


def test_settings_defaults_follow_signup_consent(api, join):  # noqa: F811
    expected = {"is_dispatch_enabled": True, "is_benefit_enabled": False, "is_case_result_enabled": True, "is_location_agreed": True}
    assert api("GET", SETTINGS, join()["access_token"]) == expected
    marketing = join(terms=[*TERMS, {"terms_code": "MARKETING", "terms_version": "1.0", "is_agreed": True}])
    assert api("GET", SETTINGS, marketing["access_token"]) == {**expected, "is_benefit_enabled": True}


def test_settings_change_only_sent_fields_and_log_consent(api, join):  # noqa: F811
    user = join()
    token = user["access_token"]
    first = api("PATCH", SETTINGS, token, json={"is_dispatch_enabled": False})
    assert first == {"is_dispatch_enabled": False, "is_benefit_enabled": False, "is_case_result_enabled": True, "is_location_agreed": True}
    second = api("PATCH", SETTINGS, token, json={"is_benefit_enabled": True, "is_location_agreed": False, "is_case_result_enabled": False})
    assert second == {"is_dispatch_enabled": False, "is_benefit_enabled": True, "is_case_result_enabled": False, "is_location_agreed": False}
    assert api("PATCH", SETTINGS, token, json={"is_benefit_enabled": True, "is_location_agreed": False}) == second
    assert consents(api, user, "LOCATION") == ["AGREED", "REVOKED"]
    assert consents(api, user, "MARKETING") == ["AGREED"]
    assert api("PATCH", SETTINGS, token, json={}) == api("GET", SETTINGS, token) == second


@pytest.mark.parametrize("body", [{"is_dispatch_enabled": None}, {"is_dispatch_enabled": "yes"}, {"is_location_agreed": 1}, []])
def test_settings_reject_bad_values(api, join, body):  # noqa: F811
    api("PATCH", SETTINGS, join()["access_token"], 400, "INVALID_REQUEST", json=body)


def test_list_newest_first_and_only_mine(api, join, join_driver):  # noqa: F811
    user, other, driver = join(), join(), join_driver()
    old, new = notify(api, user["member_id"], minutes=5), notify(api, user["member_id"], "BENEFIT", target=(None, None))
    notify(api, other["member_id"])
    notify(api, driver["driver_id"], owner="driver_id")
    api("PATCH", SETTINGS, user["access_token"], json={"is_dispatch_enabled": False})
    data = api("GET", NOTICES, user["access_token"])
    assert [x["notification_id"] for x in data["items"]] == [new, old]
    assert (data["page"], data["size"], data["total_count"]) == (1, 20, 2)
    assert data["items"][0]["target"] is None
    item = data["items"][1]
    assert item.pop("occurred_at").endswith("Z")
    assert item == {"notification_id": old, "category": "DISPATCH", "event_type": "dispatch.assigned", "title": "택시가 배정됐어요",
                    "target": {"type": "CALL", "id": "call_1"}, "read_at": None}


def test_list_filters_and_pages(api, join):  # noqa: F811
    user = join()
    token = user["access_token"]
    ids = [notify(api, user["member_id"], category, minutes) for minutes, category in enumerate(["TRIP", "DISPATCH", "TRIP"])]
    api("PATCH", f"{NOTICES}/{ids[0]}", token, json={"is_read": True})

    def found(**params):
        data = api("GET", NOTICES, token, params=params)
        return [x["notification_id"] for x in data["items"]], data["total_count"]
    assert found(category="TRIP") == ([ids[0], ids[2]], 2)
    assert found(is_read="true") == ([ids[0]], 1)
    assert found(is_read="false") == (ids[1:], 2)
    assert found(page=2, size=2) == ([ids[2]], 3)
    assert found(page=9) == ([], 3)
    for bad in ({"category": "NOPE"}, {"page": 0}, {"size": 101}, {"is_read": "x"}, {"page": 10**30}):
        api("GET", NOTICES, token, 400, "INVALID_REQUEST", params=bad)


def test_read_keeps_first_time(api, join):  # noqa: F811
    user = join()
    token, notice = user["access_token"], notify(api, user["member_id"])
    first = api("PATCH", f"{NOTICES}/{notice}", token, json={"is_read": True})
    assert first["notification_id"] == notice and first["read_at"].endswith("Z")
    api.sql("update notices set read_at = '2026-01-01T00:00:00Z' where notice_id = %s", notice)
    assert api("PATCH", f"{NOTICES}/{notice}", token, json={"is_read": True})["read_at"] == "2026-01-01T00:00:00Z"
    for bad in ({"is_read": False}, {}, {"is_read": None}):
        api("PATCH", f"{NOTICES}/{notice}", token, 400, "INVALID_REQUEST", json=bad)


def test_read_hides_others_notice(api, join):  # noqa: F811
    mine, other = join(), join()
    notice = notify(api, other["member_id"])
    own = notify(api, mine["member_id"])
    for wrong in (notice, "ntf_none"):
        api("PATCH", f"{NOTICES}/{wrong}", mine["access_token"], 404, "NOTIFICATION_NOT_FOUND", json={"is_read": True})
    api("PATCH", f"{NOTICES}/{own}%00", mine["access_token"], 400, "INVALID_REQUEST", json={"is_read": True})
    assert api.sql("select read_at from notices where notice_id in (%s, %s)", notice, own) == [(None,), (None,)]


def test_push_token_register_again_and_replace(api, join):  # noqa: F811
    user, body = join(), device()
    data = api("POST", PUSH, user["access_token"], json=body)
    assert set(data) == {"push_token_id", "device_id", "platform", "registered_at"}
    assert (data["device_id"], data["platform"]) == (body["device_id"], "ANDROID")
    api("POST", PUSH, user["access_token"], json=body)
    assert len(saved(api, "push_token", body["push_token"])) == 1
    changed = {**body, "push_token": f"new:{uuid.uuid4().hex}"}
    api("POST", PUSH, log_in(api, user)["access_token"], json=changed)
    assert [row[0] for row in saved(api, "device_id", body["device_id"])] == [changed["push_token"]]


def test_push_token_moves_to_new_account(api, join, join_driver):  # noqa: F811
    first, second, driver, body = join(), join(), join_driver(), device()
    api("POST", PUSH, first["access_token"], json=body)
    api("POST", PUSH, second["access_token"], json=body)
    rows = api.sql("select s.member_id from push_tokens join sessions s using (session_id) where push_token = %s", body["push_token"])
    assert rows == [(second["member_id"],)]
    api("POST", "/driver/me/push-tokens", driver["access_token"], json=body)
    rows = api.sql("select s.driver_id from push_tokens join sessions s using (session_id) where push_token = %s", body["push_token"])
    assert rows == [(driver["driver_id"],)]


def test_push_token_cannot_cut_off_other_device_id(api, join):  # noqa: F811
    victim, attacker, body = join(), join(), device()
    api("POST", PUSH, victim["access_token"], json=body)
    api("POST", PUSH, attacker["access_token"], json=device(device_id=body["device_id"]))
    assert len(saved(api, "push_token", body["push_token"])) == 1


def test_push_token_removed_on_logout(api, join):  # noqa: F811
    user, body = join(), device()
    api("POST", PUSH, user["access_token"], json=body)
    api("DELETE", "/customer/auth/sessions/current", user["access_token"])
    assert saved(api, "push_token", body["push_token"]) == []


def test_push_token_same_time(api, join):  # noqa: F811
    users, body = [join() for _ in range(4)], device()
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda user: api("POST", PUSH, user["access_token"], json=body), users * 2))
    assert len(saved(api, "push_token", body["push_token"])) == 1


def test_push_token_not_saved_after_session_ends(api, join):  # noqa: F811
    from core.http import ApiError
    from notifications.push import register
    from notifications.schemas import PushTokenIn
    user, body = join(), device()
    session_id = api.sql("select session_id from sessions where member_id = %s", user["member_id"])[0][0]
    api("DELETE", "/customer/auth/sessions/current", user["access_token"])
    with pytest.raises(ApiError) as e:
        api.client.portal.call(register, "customer", user["member_id"], session_id, PushTokenIn(**body))
    assert e.value.status_code == 401 and saved(api, "push_token", body["push_token"]) == []


@pytest.mark.parametrize("change", [{"platform": "WEB"}, {"push_token": ""}, {"push_token": "가" * 10}, {"push_token": "a" * 2001},
                                    {"device_id": " "}, {"device_id": "a\0"}])
def test_push_token_rejects_bad_values(api, join, change):  # noqa: F811
    api("POST", PUSH, join()["access_token"], 400, "INVALID_REQUEST", json=device(**change))
