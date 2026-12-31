"""격리된 빈 연습 DB에서만 실행한다. HTTP 세 세션으로 기존 기사/승객 API를 실제로 호출한다."""
import json
import os
from contextlib import ExitStack
from datetime import datetime, timezone
from threading import Event, Thread
import time
from uuid import uuid4

import httpx
from websockets.sync.client import connect

from sumo_link.seed import PHONE, check_local


class Phone:
    def __init__(self, name, resources):
        role = "driver" if name == "driver" else "customer"
        self.name = name
        self.client = resources.enter_context(httpx.Client(base_url=f"http://127.0.0.1:8780/api/v1/{role}/", trust_env=False, timeout=30))
        login = {"phone": PHONE} if role == "driver" else {"login_id": name}
        auth = self("auth/sessions", dict(password=os.environ["SUMO_LOGIN_PASSWORD"], **login))
        self.client.headers["Authorization"] = "Bearer " + auth["access_token"]

        self.locations = set()
        self.events = set()
        self.socket = resources.enter_context(connect(f"ws://127.0.0.1:8781/api/v1/{role}/stream", open_timeout=12))
        self.socket.send(json.dumps({"type": "auth", "data": {"access_token": auth["access_token"]}}))
        assert json.loads(self.socket.recv(timeout=10))["type"] == "auth.ok"
        self.reader = Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for message in self.socket:
            event = json.loads(message)
            self.events.add(event["type"])
            if event["type"] == "driver.location.updated":
                loc = event["data"]
                self.locations.add((loc["lat"], loc["lng"]))

    def __call__(self, path, body=None, expect=None):
        res = self.client.request("POST" if body is not None else "GET", path, json=body, headers={"Idempotency-Key": str(uuid4())})
        if expect:
            assert res.status_code == expect, (path, res.status_code)
            return
        if not res.is_success:
            raise RuntimeError((self.name, path, res.status_code, res.text[:300]))
        return res.json()["data"]


def wait(label, get, seconds=160):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = get()
        if value:
            print(label, flush=True)
            return value
        time.sleep(.55)
    raise TimeoutError(label)


def run(driver, customers):
    assert driver("auth/me")["approval_status"] == "APPROVED"
    assert driver("applications/current")["status"] == "APPROVED"
    assert driver("vehicle-registrations/current")
    car = driver("sumo")
    assert not car["guided"] and not driver("dispatch/current")["trip"], "이미 사용 중인 세션입니다."
    driver("shifts", dict(lat=car["lat"], lng=car["lng"], accuracy_meters=3))
    driver("sumo/guide", {})
    assert len(driver("sumo/route")) > 2
    for rider, mine, other in zip(customers, ("강남역", "사당역"), ("사당역", "강남역"), strict=True):
        info = rider("sumo")
        call = info["call"]
        assert info["stations"] == {"mine": mine, "other": other} and call["destination"]["name"] == mine
        src, dst = call["origin"], call["destination"]
        price = rider(f"pool-estimates?origin_lat={src['lat']}&origin_lng={src['lng']}&dest_lat={dst['lat']}&dest_lng={dst['lng']}&passenger_count={call['headcount']}")
        print(dst["name"], "단독 예상", price["solo_fare_estimate_krw"], "동승", [o["min_fare_estimate_krw"] for o in price["options"]])
    wait("동문 300 m", lambda: driver("sumo")["ready"])
    calls = []
    for rider in customers:
        form = rider("sumo")["call"]
        made = rider("calls", dict(**form, ready_at=datetime.now(timezone.utc).isoformat()))
        calls.append(made["call_id"])
    wait("동승 제안", lambda: customers[0](f"calls/{calls[0]}/matching")["matching_status"] == "PROPOSED")
    for rider, cid in zip(customers, calls):
        proposal = rider(f"calls/{cid}/matching")["proposal"]
        path = "dispatch-proposals/" + proposal["proposal_id"]
        details = rider(path)
        print("승객 동의", rider.name, details.get("pooled_fare_est"))
        rider(path + "/responses", dict(version=details["version"], decision="ACCEPTED"))
    offer = wait("기사 제안", lambda: driver("dispatch/current")["pending_request"])
    driver("dispatch-proposals/" + offer["proposal_id"] + "/responses",
           dict(decision="ACCEPTED", version=offer["version"], attempt_no=offer["attempt_no"]))
    path = "trips/" + driver("dispatch/current")["trip"]["trip_id"]
    trip = driver(path)
    drops = sorted([s for s in trip["stops"] if s["kind"] == "DROPOFF"], key=lambda s: s["sequence"])
    assert [s["name"] for s in drops] == ["강남역", "사당역"]
    parties = [[person["participant_id"] for person in s["passengers"]] for s in drops]
    first = "sumo/calls/" + calls[0] + "/boarding"
    driver(first, dict(trip_id=trip["trip_id"], participant_ids=parties[0]), expect=409)
    for rider, cid in zip(customers, calls):
        point = rider("sumo")["walker"]
        guide = rider(f"calls/{cid}/pickup-guide?lat={point['lat']}&lng={point['lng']}")
        assert guide["pickup"]["bay_id"] == trip["pickup"]["bay_id"] and not guide["is_path_blocked"]
        assert guide["vehicle"]["plate_number"].endswith("1234")
        print("승차 안내", rider.name, guide["pickup"]["name"], guide["pickup"]["bay_name"])
    wait("동문 정차", lambda: driver("sumo")["stopped"])
    s = driver("sumo")
    driver(path + "/arrivals", dict(bay_id=trip["pickup"]["bay_id"], state_version=trip["state_version"],
                                    lat=s["lat"], lng=s["lng"], accuracy_meters=3))
    rider = customers[1]
    req = rider("calls/" + calls[1] + "/contact-requests",
                dict(purpose="FIND_VEHICLE", message="차가 보이지 않아요. 어디 계세요?", is_approved=True,
                     confirmed_location=rider("sumo")["walker"]))
    assert any(q["request_id"] == req["request_id"] for q in driver("contact-requests")["items"])
    reply = "sumo/contact-requests/" + req["request_id"] + "/answers"
    follow = driver(reply, dict(turn=1, heard="승차장에 있어요"))
    assert follow["follow_up_question"] == "앞에 무엇이 보이나요?", follow
    answer = driver(reply, dict(turn=2, heard="요금소 앞, 주황색 기둥 옆이에요"))
    assert "기둥" in answer["summary"], answer
    assert rider("contact-requests/" + req["request_id"])["result"]["summary"] == answer["summary"]
    print("차량 찾기", follow["follow_up_question"], answer["summary"])
    time.sleep(3)
    driver(first, dict(trip_id=trip["trip_id"], participant_ids=parties[1]), expect=409)
    for cid, ids in zip(calls, parties):
        driver("sumo/calls/" + cid + "/boarding", dict(trip_id=trip["trip_id"], participant_ids=ids))
        print("일행 탑승", len(ids))
    driver(path + "/start", dict(state_version=driver(path)["state_version"]))
    for leg, (stop, cid, ids, meter) in enumerate(zip(drops, calls, parties, (8200, 13300)), 1):
        def parked():
            s = driver("sumo")
            return s["leg"] == leg and s["stopped"]
        wait(stop["name"] + " 정차", parked)
        driver("calls/" + cid + "/alighting", dict(trip_id=trip["trip_id"], stop_sequence=stop["sequence"],
                                                    participant_ids=ids, meter_total_krw=meter))
    final = driver(path)
    driver(path + "/completion", dict(state_version=final["state_version"], meter_total_krw=final["meter_total_krw"]))
    assert driver(path)["status"] == "COMPLETED"
    print("운행 종료", final["meter_total_krw"])

    def summary():
        state = driver.client.get("http://127.0.0.1:8780/sumo/state").raise_for_status().json()
        assert not state["error"], state["error"]
        if state["fares"] and len(state["taxi"]["departures"]) == 30:
            return state["fares"]
        return None

    fares = wait("30대 출발과 정산", summary)
    assert len(fares["people"]) == sum(map(len, parties)) and all(p["paid"] for p in fares["people"]), fares
    assert fares["driver"] == driver(path + "/fares")["total_fare_krw"] > 0
    print("기사 총 운임", fares["driver"])
    assert all(len(c.locations) >= 2 for c in customers), [(p.name, len(p.locations)) for p in customers]
    print("WebSocket 승객별 위치 수", [len(p.locations) for p in customers], "테스트 승인", fares["people"])


def main():
    check_local()
    with ExitStack() as resources:
        phones = [Phone(name, resources) for name in ("driver", "gangnam", "sadang")]
        exercise(phones)


def exercise(phones):
    stop = Event()

    def heartbeat():
        while not stop.wait(1):
            for phone in phones:
                phone("sumo")

    thread = Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        run(phones[0], phones[1:])
    finally:
        stop.set()
        thread.join()
        for phone in phones:
            phone.socket.close()
            phone.reader.join(timeout=2)


if __name__ == "__main__":
    main()
