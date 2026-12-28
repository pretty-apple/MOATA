import json

import pytest

from navigation import service
from navigation.schemas import PickupEta, PickupEtasOut
from test_nav_engine import BLOCK, at, block, build  # noqa: F401
from test_navigation import BUSAN, DEPART, server, use_map  # noqa: F401

URL = "/internal/pickup-etas"
REFUSED = (422, {"detail": "INVALID_REQUEST"})


def body(*drivers, pickup=None):
    lat, lng = pickup or at(500, 0)
    return {"depart_at": DEPART, "pickup": {"pickup_point_id": "pick_1", "lat": lat, "lng": lng}, "candidates": [
        {"driver_id": f"drv_{i}", "vehicle_id": f"veh_{i}", "lat": where[0], "lng": where[1], "recorded_at": DEPART}
        for i, where in enumerate(drivers)]}


def send(server, content):  # noqa: F811
    res = server.post(URL, content=content, headers={"Content-Type": "application/json"})
    return res.status_code, res.json()


@pytest.mark.parametrize("count, status", [(0, 422), (1, 200), (30, 200), (31, 422)])
def test_driver_count(server, use_map, count, status):  # noqa: F811
    use_map(BLOCK, block())
    got, data = send(server, json.dumps(body(*[at(-10 * i, 0) for i in range(count)])))
    assert got == status
    if status == 200:
        assert [(r["driver_id"], r["status"]) for r in data["results"]] == [(f"drv_{i}", "OK") for i in range(count)]
    else:
        assert (got, data) == REFUSED


def test_answer_keeps_the_order_and_the_rest(server, use_map):  # noqa: F811
    use_map(BLOCK, block())
    status, data = send(server, json.dumps(body(at(-100, 0), BUSAN, at(300, 0))))
    far, none, near = data["results"]
    assert status == 200 and set(data) == {"results"}
    assert none == {"driver_id": "drv_1", "vehicle_id": "veh_1", "pickup_point_id": "pick_1", "status": "NO_ROUTE",
                    "distance_meters": None, "duration_seconds": None, "eta": None}
    assert (far["driver_id"], far["status"], far["distance_meters"]) == ("drv_0", "OK", 600)
    assert (near["driver_id"], near["status"], near["distance_meters"]) == ("drv_2", "OK", 200)
    assert far["duration_seconds"] > near["duration_seconds"] > 0 and far["eta"] > near["eta"] > DEPART


@pytest.mark.parametrize("place", ["candidate", "pickup"])
@pytest.mark.parametrize("key, value", [("lat", "NaN"), ("lng", "NaN"), ("lat", "Infinity"), ("lng", "-Infinity"), ("lat", "1e999"),
                                        ("lat", "90.1"), ("lng", "-180.1"), ("lat", "null"), ("lat", '"가"')])
def test_bad_position(server, caplog, place, key, value):  # noqa: F811
    asked = body((37.5123, 127.0456), pickup=(37.5123, 127.0456))
    (asked["pickup"] if place == "pickup" else asked["candidates"][0])[key] = "BAD"
    assert send(server, json.dumps(asked).replace('"BAD"', value)) == REFUSED
    assert "37.5123" not in caplog.text and "127.0456" not in caplog.text


@pytest.mark.parametrize("path", [("depart_at",), ("pickup",), ("candidates",), ("pickup", "pickup_point_id"), ("pickup", "lat"),
                                  *[("candidates", 0, k) for k in ("driver_id", "vehicle_id", "lat", "lng", "recorded_at")]])
def test_missing_field(server, path):  # noqa: F811
    asked = parent = body(at(0, 0))
    for step in path[:-1]:
        parent = parent[step]
    del parent[path[-1]]
    assert send(server, json.dumps(asked)) == REFUSED


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"null", b"\xff\xfe", b'{"depart_at": "\xff"}', b"[" * 100_000])
def test_broken_body(server, content):  # noqa: F811
    assert send(server, content) == REFUSED


def test_without_a_map(server, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NAV_GRAPH_FILE", "/없는/파일.graph")
    status, data = send(server, json.dumps(body(at(0, 0), at(100, 0))))
    assert status == 200 and [r["status"] for r in data["results"]] == ["ERROR", "ERROR"]


def test_out_of_time(server, monkeypatch):  # noqa: F811
    async def late(req):
        return PickupEtasOut(results=[PickupEta(driver_id=c.driver_id, vehicle_id=c.vehicle_id, status="TIMEOUT",
                                                pickup_point_id=req.pickup.pickup_point_id) for c in req.candidates])
    monkeypatch.setattr(service, "estimate_pickup_etas", late)
    status, data = send(server, json.dumps(body(at(0, 0), at(100, 0))))
    assert status == 200 and [(r["driver_id"], r["status"], r["eta"]) for r in data["results"]] == [("drv_0", "TIMEOUT", None), ("drv_1", "TIMEOUT", None)]


def test_only_the_internal_address(server):  # noqa: F811
    from navigation.router import router
    assert [(route.path, route.methods) for route in router.routes] == [(URL, {"POST"})]
    assert not any("pickup-etas" in path for path in server.app.openapi()["paths"])
    assert server.post(URL).status_code == 422
    for path in ("/api/internal/pickup-etas", "/api/v1/internal/pickup-etas", "/api/pickup-etas", "/api/v1/pickup-etas"):
        assert server.post(path, json=body(at(0, 0))).status_code == 404
