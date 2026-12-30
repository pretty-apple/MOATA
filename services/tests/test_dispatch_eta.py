"""기사 도착 시각 어댑터. 지도 없이 도는 모의 시험과, 시험용 작은 지도로 두 호출 경로를 대조하는 시험."""
import asyncio
import json
import time
from copy import deepcopy
from datetime import datetime, timedelta

import httpx
import pytest

from core.http import utc_z
from dispatch import eta
from navigation import service
from navigation.schemas import PickupEta, PickupEtasIn, PickupEtasOut
from test_nav_engine import BLOCK, at, block, build  # noqa: F401
from test_navigation import BUSAN, DEPART, server, use_map  # noqa: F401

HERE = (37.5, 127.0)
PICKUP = {"zone_id": "zone_1", "pickup_point_id": "pick_1", "lat": HERE[0], "lng": HERE[1]}


def north(meters):
    return HERE[0] + meters / 111_195, HERE[1]


def car(i, meters=100, **extra):
    lat, lng = north(meters)
    return {"driver_id": f"drv_{i}", "vehicle_id": f"veh_{i:02}", "lat": lat, "lng": lng,
            "recorded_at": DEPART, **extra}


def arrival(seconds, depart_at=DEPART):
    return utc_z(datetime.fromisoformat(depart_at) + timedelta(seconds=seconds))


def ok(asked, body, seconds=638, **extra):
    return {"driver_id": asked["driver_id"], "vehicle_id": asked["vehicle_id"],
            "pickup_point_id": body["pickup"]["pickup_point_id"], "status": "OK", "distance_meters": 600,
            "duration_seconds": seconds, "eta": arrival(seconds, body["depart_at"]), **extra}


def all_ok(body):
    return [ok(c, body) for c in body["candidates"]]


class Nav:
    """내부 API 자리. answer(body, 몇 번째)는 행 목록이나 httpx.Response를 준다."""

    def __init__(self, answer=None):
        self.answer = answer or (lambda body, n: all_ok(body))
        self.sent = []

    async def handle(self, request):
        assert (request.method, request.url.path) == ("POST", "/internal/pickup-etas")
        body = json.loads(request.content)
        self.sent.append(body)
        out = self.answer(body, len(self.sent) - 1)
        if asyncio.iscoroutine(out):
            out = await out
        return out if isinstance(out, httpx.Response) else httpx.Response(200, json={"results": out})

    def drivers(self, n=0):
        return [c["driver_id"] for c in self.sent[n]["candidates"]]


def run(nav, candidates, pickup=PICKUP, depart_at=DEPART, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(nav.handle), base_url="http://nav") as client:
            rows = await eta.http_estimator(client)(pickup, candidates, depart_at, **kw)
            assert not client.is_closed
            return rows
    return asyncio.run(go())


def statuses(rows):
    return [r["status"] for r in rows]


@pytest.mark.parametrize("count, sizes", [(0, []), (1, [1]), (30, [30]), (31, [30, 1])])
def test_batches(count, sizes):
    nav = Nav()
    rows = run(nav, [car(i) for i in range(count)])
    assert [len(b["candidates"]) for b in nav.sent] == sizes
    assert [r["driver_id"] for r in rows] == [f"drv_{i}" for i in range(count)]
    assert statuses(rows) == ["OK"] * count


def test_request_and_row_shape():
    nav = Nav()
    cars = [car(0, shift_id="shift_0", seq=7, heading_degrees=None, recorded_at="2026-12-24T13:04:01.250000Z")]
    pickup, before = dict(PICKUP), deepcopy(cars)
    [row] = run(nav, cars, pickup=pickup, depart_at="2026-12-24T13:04:02.750000Z")
    assert (cars, pickup) == (before, PICKUP)
    assert nav.sent[0] == {
        "depart_at": "2026-12-24T13:04:02.750000Z",
        "pickup": {"pickup_point_id": "pick_1", "lat": HERE[0], "lng": HERE[1]},
        "candidates": [{"driver_id": "drv_0", "vehicle_id": "veh_00", "lat": cars[0]["lat"], "lng": cars[0]["lng"],
                        "recorded_at": "2026-12-24T13:04:01.250000Z"}]}
    assert row == {"driver_id": "drv_0", "vehicle_id": "veh_00", "pickup_point_id": "pick_1",
                   "recorded_at": "2026-12-24T13:04:01.250000Z", "status": "OK", "distance_meters": 600,
                   "duration_seconds": 638, "eta": "2026-12-24T13:14:40Z"}


def test_datetime_input_keeps_the_given_recorded_at():
    nav = Nav()
    recorded = datetime.fromisoformat("2026-12-24T22:04:01.250000+09:00")
    [row] = run(nav, [car(0, recorded_at=recorded)], depart_at=datetime.fromisoformat(DEPART))
    assert row["recorded_at"] is recorded and row["status"] == "OK"
    assert datetime.fromisoformat(nav.sent[0]["candidates"][0]["recorded_at"]) == recorded


def test_nearest_first_then_vehicle_then_shift():
    nav = Nav()
    cars = [car(3, 5001), car(2, 100), car(1, 100), car(4, 4999), car(5, 9000),
            car(6, 100, vehicle_id="veh_00", shift_id="b"), car(7, 100, vehicle_id="veh_00", shift_id="a")]
    rows = run(nav, cars)
    assert nav.drivers() == ["drv_7", "drv_6", "drv_1", "drv_2", "drv_4", "drv_3", "drv_5"]
    assert [r["driver_id"] for r in rows] == [c["driver_id"] for c in cars]


def test_rechecked_driver_goes_first_once():
    nav = Nav()
    rows = run(nav, [car(i, 100 + i) for i in range(31)], recheck_driver_id="drv_30")
    assert nav.drivers(0)[:2] == ["drv_30", "drv_0"] and len(nav.drivers(0)) == 30
    assert nav.drivers(1) == ["drv_29"]
    assert len(rows) == 31


@pytest.mark.parametrize("heading, sent", [(None, "omitted"), (0, 0), (360, 360), (361, None)])
def test_heading(heading, sent):
    nav = Nav()
    rows = run(nav, [car(0, heading_degrees=heading), car(1)])
    asked = {c["driver_id"]: c.get("heading_degrees", "omitted") for c in nav.sent[0]["candidates"]}
    if sent is None:
        assert "drv_0" not in asked and statuses(rows) == ["ERROR", "OK"]
    else:
        assert asked["drv_0"] == sent and statuses(rows) == ["OK", "OK"]


@pytest.mark.parametrize("bad", [{"lat": 91}, {"lat": float("nan")}, {"lng": float("inf")}, {"lng": -180.1},
                                 {"recorded_at": "2026-12-24T13:04:02"}, {"recorded_at": None}, {"driver_id": None},
                                 {"vehicle_id": 7}])
def test_bad_candidate_is_set_aside(bad):
    nav = Nav()
    rows = run(nav, [car(0, **bad), car(1)])
    assert nav.drivers() == ["drv_1"]
    assert statuses(rows) == ["ERROR", "OK"] and rows[0]["eta"] is None


@pytest.mark.parametrize("pickup, depart_at", [
    ({**PICKUP, "lat": 91}, DEPART), ({"lat": 37.5, "lng": 127.0}, DEPART), (PICKUP, "2026-12-24T13:04:02")])
def test_bad_common_input_sends_nothing(pickup, depart_at):
    nav = Nav()
    rows = run(nav, [car(0), car(1)], pickup=pickup, depart_at=depart_at)
    assert nav.sent == [] and statuses(rows) == ["ERROR", "ERROR"]


def test_mixed_answer_in_any_order():
    def answer(body, n):
        a, b, c, d, e, f = body["candidates"]
        return [ok(f, body), None, "깨진 행", {"status": "OK"},
                ok(b, body, status="NO_ROUTE", distance_meters=None, duration_seconds=None, eta=None),
                ok(c, body, status="TIMEOUT", eta=None), ok(d, body, status="ERROR", eta=None),
                ok(e, body), ok(e, body, status="ERROR"),
                ok(a, body, driver_id="drv_다름"), ok(a, body, pickup_point_id="pick_2"),
                ok({"driver_id": "drv_99", "vehicle_id": "veh_99"}, body)]
    rows = run(Nav(answer), [car(i, 100 + i) for i in range(6)])
    assert statuses(rows) == ["ERROR", "NO_ROUTE", "TIMEOUT", "ERROR", "ERROR", "OK"]
    assert [r["eta"] is None for r in rows] == [True] * 5 + [False]
    assert all((r["pickup_point_id"], r["driver_id"]) == ("pick_1", f"drv_{i}") for i, r in enumerate(rows))


@pytest.mark.parametrize("key", ["driver_id", "vehicle_id", "pickup_point_id"])
def test_answer_without_an_id_is_not_used(key):
    def answer(body, n):
        row = ok(body["candidates"][0], body)
        del row[key]
        return [row, ok(body["candidates"][1], body)]
    assert statuses(run(Nav(answer), [car(0, 1), car(1, 2)])) == ["ERROR", "OK"]


def test_answer_for_another_batch_is_not_used():
    nav = Nav(lambda body, n: all_ok(body) + [ok(car(30), body)] if n == 0 else [])
    rows = run(nav, [car(i, 100 + i) for i in range(31)])
    assert statuses(rows) == ["OK"] * 30 + ["ERROR"]


@pytest.mark.parametrize("extra", [
    {"distance_meters": -1}, {"duration_seconds": -1}, {"distance_meters": True}, {"duration_seconds": "638"},
    {"duration_seconds": 638.0}, {"distance_meters": None}, {"eta": None}, {"eta": "2026-12-24T13:14:40"},
    {"eta": "내일"}, {"eta": "2026-12-24T13:14:41Z"}, {"duration_seconds": 10**18}, {"status": "MAYBE"}])
def test_broken_ok_is_dropped(extra):
    def answer(body, n):
        a, b = body["candidates"]
        return [ok(a, body, **extra), ok(b, body)]
    rows = run(Nav(answer), [car(0, 1), car(1, 2)])
    assert statuses(rows) == ["ERROR", "OK"]
    assert (rows[0]["distance_meters"], rows[0]["duration_seconds"], rows[0]["eta"]) == (None, None, None)


@pytest.mark.parametrize("seconds, stated", [(0, DEPART), (638, "2026-12-24T22:14:40.900000+09:00")])
def test_eta_is_compared_by_the_second(seconds, stated):
    nav = Nav(lambda body, n: [ok(body["candidates"][0], body, seconds=seconds, eta=stated)])
    [row] = run(nav, [car(0)], depart_at="2026-12-24T13:04:02.500000Z" if seconds else DEPART)
    assert (row["status"], row["eta"]) == ("OK", "2026-12-24T13:14:40Z" if seconds else DEPART)


@pytest.mark.parametrize("failure", [
    httpx.Response(422, json={"detail": "INVALID_REQUEST"}), httpx.Response(500, text="비밀 37.5"),
    httpx.Response(200, text="{깨짐"), httpx.Response(200, json=[]), httpx.Response(200, json={"results": None}),
    httpx.ConnectError("http://nav 37.5 비밀"), httpx.ReadTimeout("비밀")])
@pytest.mark.parametrize("broken", [0, 1])
def test_failure_stays_in_its_batch(failure, broken, caplog):
    def answer(body, n):
        if n != broken:
            return all_ok(body)
        if isinstance(failure, Exception):
            raise failure
        return failure
    nav = Nav(answer)
    rows = run(nav, [car(i, 100 + i) for i in range(31)])
    bad = "TIMEOUT" if isinstance(failure, httpx.TimeoutException) else "ERROR"
    assert len(nav.sent) == 2  # 재시도 없음
    assert statuses(rows) == ([bad] * 30 + ["OK"] if broken == 0 else ["OK"] * 30 + [bad])
    mine = "".join(r.getMessage() for r in caplog.records if r.name == "uvicorn.error")
    assert mine and not any(secret in caplog.text for secret in ("비밀", "drv_", "127.0"))


@pytest.mark.parametrize("recheck", [None, "drv_0"])
def test_repeated_candidate_is_not_asked(recheck):
    nav = Nav(lambda body, n: all_ok(body)[:1])
    rows = run(nav, [car(0), car(0, meters=200)], recheck_driver_id=recheck)
    assert nav.sent == [] and statuses(rows) == ["ERROR", "ERROR"]


def test_repeated_candidate_across_batches_keeps_the_neighbours():
    nav = Nav()
    cars = [car(0, 1), *[car(i, 100 + i) for i in range(1, 31)], car(0, 9000)]
    rows = run(nav, cars)
    assert [len(b["candidates"]) for b in nav.sent] == [30]
    assert "drv_0" not in nav.drivers()
    assert statuses(rows) == ["ERROR"] + ["OK"] * 30 + ["ERROR"]


def test_rechecked_driver_with_two_vehicles_is_not_asked():
    nav = Nav()
    rows = run(nav, [car(0), car(0, vehicle_id="veh_99"), car(1)], recheck_driver_id="drv_0")
    assert nav.drivers() == ["drv_1"] and statuses(rows) == ["ERROR", "ERROR", "OK"]


@pytest.mark.parametrize("bad", [
    {"vehicle_id": bytearray(b"x")}, {"driver_id": b"drv_0"}, {"heading_degrees": True}, {"heading_degrees": 90.0},
    {"heading_degrees": "90"}, {"lat": False}, {"lng": "127.0"}, {"recorded_at": 0}, {"recorded_at": "0"},
    {"recorded_at": "2026-12-24X13:04:02Z"}])
def test_values_are_not_converted(bad):
    nav = Nav()
    rows = run(nav, [car(0, **bad), car(1)])
    assert nav.drivers() == ["drv_1"] and statuses(rows) == ["ERROR", "OK"]


@pytest.mark.parametrize("pickup, depart_at", [
    ({**PICKUP, "lat": True}, DEPART), ({**PICKUP, "lng": "127.0"}, DEPART),
    ({**PICKUP, "pickup_point_id": bytearray(b"pick_1")}, DEPART), (PICKUP, 0), (PICKUP, "1766581442")])
def test_common_values_are_not_converted(pickup, depart_at):
    nav = Nav()
    assert statuses(run(nav, [car(0)], pickup=pickup, depart_at=depart_at)) == ["ERROR"]
    assert nav.sent == []


@pytest.mark.parametrize("stated", [
    "2026-12-24X13:14:40Z", "2026-12-24 13:14:40Z", "20261224T131440Z", "2026-12-24T13:14Z"])
def test_eta_must_be_written_as_iso(stated):
    nav = Nav(lambda body, n: [ok(body["candidates"][0], body, eta=stated)])
    assert statuses(run(nav, [car(0)])) == ["ERROR"]


@pytest.mark.parametrize("key", ["driver_id", "vehicle_id"])
def test_id_that_cannot_be_sent_is_set_aside(key):
    nav = Nav()
    rows = run(nav, [car(0, **{key: chr(0xd800)}), car(1)])
    assert nav.drivers() == ["drv_1"] and statuses(rows) == ["ERROR", "OK"]


def test_pickup_id_that_cannot_be_sent():
    nav = Nav()
    rows = run(nav, [car(0)], pickup={**PICKUP, "pickup_point_id": chr(0xd800)})
    assert nav.sent == [] and statuses(rows) == ["ERROR"]


@pytest.mark.parametrize("offset", ["+00:60", "-00:99", "+24:00"])
def test_offset_out_of_range(offset):
    stated = "2026-12-24T14:14:40" + offset
    nav = Nav(lambda body, n: [ok(body["candidates"][0], body, eta=stated)])
    assert statuses(run(nav, [car(0)])) == ["ERROR"]
    nav = Nav()
    assert statuses(run(nav, [car(0, recorded_at=stated), car(1)])) == ["ERROR", "OK"]


async def late(body):
    await asyncio.sleep(5)
    return all_ok(body)


def test_time_used_up_by_the_first_batch(monkeypatch):
    monkeypatch.setattr(eta, "LIMIT_SECONDS", 0.05)
    nav = Nav(lambda body, n: late(body))
    started = time.monotonic()
    rows = run(nav, [car(i) for i in range(31)])
    assert time.monotonic() - started < 1
    assert len(nav.sent) == 1 and statuses(rows) == ["TIMEOUT"] * 31


def test_second_batch_gets_only_what_is_left(monkeypatch):
    monkeypatch.setattr(eta, "LIMIT_SECONDS", 0.5)

    async def slow(body, n):
        await asyncio.sleep(0.2 if n == 0 else 0.4)
        return all_ok(body)
    nav = Nav(slow)
    rows = run(nav, [car(i, 100 + i) for i in range(31)])
    assert len(nav.sent) == 2 and statuses(rows) == ["OK"] * 30 + ["TIMEOUT"]


def test_an_earlier_outer_deadline_wins():
    nav = Nav()
    rows = run(nav, [car(0)], deadline=time.monotonic())
    assert nav.sent == [] and statuses(rows) == ["TIMEOUT"]
    nav = Nav(lambda body, n: late(body))
    started = time.monotonic()
    assert statuses(run(nav, [car(0)], deadline=time.monotonic() + 0.05)) == ["TIMEOUT"]
    assert time.monotonic() - started < 1


def test_cancel_reaches_the_caller():
    async def go():
        nav = Nav(lambda body, n: late(body))
        async with httpx.AsyncClient(transport=httpx.MockTransport(nav.handle), base_url="http://nav") as client:
            task = asyncio.create_task(eta.http_estimator(client)(PICKUP, [car(0)], DEPART))
            while not nav.sent:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(go())


def test_service_path_uses_the_same_checks(monkeypatch):
    async def answer(req):
        assert isinstance(req, PickupEtasIn)
        return PickupEtasOut(results=[PickupEta(
            driver_id=c.driver_id, vehicle_id=c.vehicle_id, pickup_point_id=req.pickup.pickup_point_id,
            status="OK", distance_meters=600, duration_seconds=638, eta="2026-12-24T13:14:41Z")
            for c in req.candidates])
    monkeypatch.setattr(service, "estimate_pickup_etas", answer)
    assert statuses(asyncio.run(eta.service_estimator()(PICKUP, [car(0)], DEPART))) == ["ERROR"]


def test_both_paths_give_the_same_rows(server, use_map):  # noqa: F811
    use_map(BLOCK, block())
    lat, lng = at(500, 0)
    pickup = {"pickup_point_id": "pick_1", "lat": lat, "lng": lng}
    cars = [{"driver_id": f"drv_{i}", "vehicle_id": f"veh_{i}", "lat": where[0], "lng": where[1],
             "recorded_at": DEPART} for i, where in enumerate([at(-100, 0), BUSAN, at(300, 0)])]

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://nav") as client:
            return (await eta.http_estimator(client)(pickup, cars, DEPART),
                    await eta.service_estimator()(pickup, cars, DEPART))
    over_http, in_process = asyncio.run(go())
    assert over_http == in_process
    assert statuses(over_http) == ["OK", "NO_ROUTE", "OK"]
