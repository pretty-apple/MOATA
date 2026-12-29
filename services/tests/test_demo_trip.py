import subprocess
import sys

import pytest
from test_accounts import key


def test_refuses_outside_local():
    done = subprocess.run([sys.executable, "tools/demo_trip.py"], env={"DATABASE_URL": "postgresql://db.example.com/nmm", "SMS_TO_LOG": "1"},
                          capture_output=True, text=True)
    assert done.returncode != 0 and "로컬" in done.stderr


@pytest.fixture
def made(api, tmp_path, monkeypatch):
    from drivers import files
    from tools import demo_trip
    monkeypatch.setattr(files, "FOLDER", tmp_path)
    monkeypatch.setattr(files, "BUCKET", None)
    return demo_trip.create(api.conn)


def test_driver_goes_from_arrival_to_completion(api, made):
    from tools import demo
    token = api("POST", "/driver/auth/sessions", json={"phone": made["driver_phone"], "password": demo.PASSWORD})["access_token"]
    path = f"/driver/trips/{made['trip_id']}"

    def read():
        return api("GET", path, token)
    trip = read()
    pickup, shared, last = trip["stops"]
    assert (trip["status"], trip["boarding_deadline_at"], trip["passenger_count"], trip["party_count"]) == ("ASSIGNED", None, 3, 2)
    assert len({p["call_id"] for p in shared["passengers"]}) == 2 and len(last["passengers"]) == 1

    api("POST", f"{path}/arrivals", token, json={"state_version": trip["state_version"], "bay_id": trip["pickup"]["bay_id"],
                                                 "lat": pickup["lat"], "lng": pickup["lng"], "accuracy_meters": 5})
    for party in made["parties"]:
        api("POST", f"/driver/calls/{party['call_id']}/boarding", token,
            json={"trip_id": made["trip_id"], "pin": party["pin"], "participant_ids": party["participant_ids"]})
    api("POST", f"{path}/start", token, json={"state_version": read()["state_version"]})
    for stop, meter in ((shared, 9000), (last, 12000)):
        for call_id in sorted({p["call_id"] for p in stop["passengers"]}):
            ids = [p["participant_id"] for p in stop["passengers"] if p["call_id"] == call_id]
            api("POST", f"/driver/calls/{call_id}/alighting", token, headers=key(), json={
                "trip_id": made["trip_id"], "stop_sequence": stop["sequence"], "participant_ids": ids, "meter_total_krw": meter})
    done = api("POST", f"{path}/completion", token, headers=key(), json={"state_version": read()["state_version"], "meter_total_krw": 12000})
    assert (done["status"], len(done["parties"])) == ("COMPLETED", 2)


def test_passengers_can_log_in_and_see_the_trip(api, made):
    from tools import demo
    for login_id, participant in zip(made["login_ids"], made["parties"][0]["participant_ids"], strict=True):
        token = api("POST", "/customer/auth/sessions", json={"login_id": login_id, "password": demo.PASSWORD})["access_token"]
        now = api("GET", "/customer/calls/current", token)
        assert (now["trip"]["trip_id"], now["my_ride"]["participant_id"]) == (made["trip_id"], participant)
