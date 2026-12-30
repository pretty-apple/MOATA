import subprocess
import sys

import pytest
from test_accounts import key

ASK = {"purpose": "ASK_TO_WAIT", "message": "조금만 기다려 주세요.", "is_approved": True}


@pytest.fixture
def demo(api, tmp_path, monkeypatch):
    from drivers import files
    from tools import demo
    monkeypatch.setattr(files, "FOLDER", tmp_path)
    monkeypatch.setattr(files, "BUCKET", None)
    made = demo.create(api.conn)
    login = {"password": demo.PASSWORD}
    made["passenger_token"] = api("POST", "/customer/auth/sessions", json={"login_id": made["login_id"], **login})["access_token"]
    made["driver_token"] = api("POST", "/driver/auth/sessions", json={"phone": made["driver_phone"], **login})["access_token"]
    made["admin_token"] = api("POST", "/admin/auth/sessions", json={"operator_account": demo.OPERATOR, **login})["access_token"]
    return made


@pytest.mark.parametrize("env", [{}, {"SMS_TO_LOG": "1"}, {"SMS_TO_LOG": "1", "DOCUMENTS_BUCKET": "b", "DATABASE_URL": "postgresql://postgres/nmm"},
                                 {"SMS_TO_LOG": "1", "DATABASE_URL": "postgresql://localhost/nmm?hostaddr=192.0.2.1&connect_timeout=1"},
                                 {"SMS_TO_LOG": "1", "DATABASE_URL": "postgresql://localhost/nmm?connect_timeout=1", "PGHOSTADDR": "192.0.2.1"}])
def test_refuses_outside_local(env):
    done = subprocess.run([sys.executable, "tools/demo.py"], env={"DATABASE_URL": "postgresql://db.example.com/nmm", **env},
                          capture_output=True, text=True)
    assert done.returncode != 0 and "로컬" in done.stderr


def test_passenger_and_driver_can_try_boarding(api, demo):
    notices = api("GET", "/customer/me/notifications", demo["passenger_token"])["items"]
    [assigned] = [n for n in notices if n["category"] == "DISPATCH"]
    assert assigned["target"] == {"type": "CALL", "id": demo["call_id"]} and len(notices) >= 3
    guide = api("GET", f"/customer/calls/{demo['call_id']}/pickup-guide", demo["passenger_token"])
    assert guide["vehicle"]["plate_number"] and guide["sign_text"]
    assert api.client.get(guide["driver"]["photo_url"]).content.startswith(b"\x89PNG")
    near = api("GET", f"/customer/calls/{demo['call_id']}/pickup-guide?lat=37.51647&lng=127.07485", demo["passenger_token"])  # 북쪽 약 111m
    assert near["walk_polyline"] and 80 < near["walk_seconds"] < 180
    path = f"/driver/calls/{demo['call_id']}"
    api("POST", f"{path}/messages", demo["driver_token"], 201, json={"body": "동문 앞에 있어요."}, headers=key())
    done = api("POST", f"{path}/boarding", demo["driver_token"],
               json={"trip_id": demo["trip_id"], "pin": demo["pin"], "participant_ids": demo["participant_ids"][:1]})
    assert done["call_status"] == "BOARDED"
    api("POST", f"{path}/no-show", demo["driver_token"],
        json={"trip_id": demo["trip_id"], "participant_ids": demo["participant_ids"][1:], "is_contact_attempted": True})


def test_driver_can_finish_the_trip(api, demo):
    token, trip = demo["driver_token"], f"/driver/trips/{demo['trip_id']}"
    api("POST", f"/driver/calls/{demo['call_id']}/boarding", token,
        json={"trip_id": demo["trip_id"], "pin": demo["pin"], "participant_ids": demo["participant_ids"]})
    version = api.sql("select state_version from shifts join trips using (shift_id) where trip_id = %s", demo["trip_id"])[0][0]
    started = api("POST", f"{trip}/start", token, json={"state_version": version})
    left = api("POST", f"/driver/calls/{demo['call_id']}/alighting", token, headers=key(), json={
        "trip_id": demo["trip_id"], "stop_sequence": started["next_stop"]["sequence"], "participant_ids": demo["participant_ids"], "meter_total_krw": 15000})
    done = api("POST", f"{trip}/completion", token, headers=key(), json={"state_version": left["state_version"], "meter_total_krw": 15000})
    assert (done["status"], done["parties"][0]["passenger_count"]) == ("COMPLETED", 2)


def test_operator_has_something_to_see(api, demo):
    token = demo["admin_token"]
    [(submitted_at,)] = api.sql("select submitted_at from applications where application_id = %s", demo["application_id"])
    # 목록은 오래된 신청부터라, 다른 테스트의 대기 신청이 쌓여 있어도 첫 쪽에 오게 접수 시각부터 묻는다
    waiting = api("GET", "/admin/applications", token, params={"status": "SUBMITTED", "from": submitted_at.isoformat(), "size": 100})["items"]
    assert demo["application_id"] in [a["application_id"] for a in waiting]
    seen = api("GET", f"/admin/applications/{demo['application_id']}", token)
    assert len(seen["documents"]) == 4
    assert api.client.get(seen["documents"][0]["url"]).content.startswith(b"\x89PNG")
    api("POST", f"/admin/applications/{demo['application_id']}/decisions", token, json={"decision": "APPROVED", "version": 1}, headers=key())
    for history in ("applications", "calls", "cases", "trips", "vehicle-registrations"):
        assert api("GET", f"/admin/drivers/{demo['driver_id']}/{history}", token)["total_count"] >= 1, history


def test_field_screens_have_something_to_see(api, demo):
    token = demo["admin_token"]
    [zone] = [z for z in api("GET", "/admin/pickup-zones", token)["zones"] if z["pickup_zone_id"] == demo["zone_id"]]
    assert zone["waiting_passenger_count"] and zone["forecast_5m"] and zone["forecast_10m"]
    assert demo["payment_id"] in [t["payment_id"] for t in api("GET", "/admin/payment-tasks", token)["items"]]
    assert api("GET", f"/public/share-links/{demo['share_token']}")["vehicle"]["plate_number"]
    api("POST", f"/customer/calls/{demo['call_id']}/location-shares", demo["passenger_token"], 201, json={"lat": 37.5154, "lng": 127.0731})
    api("POST", f"/driver/trips/{demo['trip_id']}/found-items", demo["driver_token"], 201, json={"item_name": "우산"}, headers=key())


def test_can_run_again(api, demo):
    from tools import demo as tool
    assert tool.create(api.conn)["login_id"] != demo["login_id"]


def test_fake_question_ends_when_driver_answers(api, demo, monkeypatch):
    from boarding import voice
    monkeypatch.setattr(voice, "FAKE", True)
    path = f"/customer/calls/{demo['call_id']}/contact-requests"
    sent = api("POST", path, demo["passenger_token"], 202, json=ASK, headers=key())
    assert (sent["status"], sent["result"]) == ("CONNECTING", None)
    api("POST", path, demo["passenger_token"], 409, "CONTACT_IN_PROGRESS", json=ASK, headers=key())
    answers = f"/driver/contact-requests/{sent['request_id']}/answers"
    for turn, seconds, status in ((1, 0.5, "IN_CALL"), (2, 2, "COMPLETED")):
        api("POST", answers, demo["driver_token"], data={"turn": turn, "sample_rate": 16000}, files={"audio": ("a.pcm", bytes(int(32000 * seconds)))})
        seen = api("GET", f"/customer/contact-requests/{sent['request_id']}", demo["passenger_token"])
        assert seen["status"] == status
    assert "가짜" in seen["result"]["summary"]
    api("POST", path, demo["passenger_token"], 202, json=ASK, headers=key())
