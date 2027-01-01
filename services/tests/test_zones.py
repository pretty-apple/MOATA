"""승객과 기사가 보는 승차장 현황과 예측 (노션 API 명세)."""

from datetime import timedelta

from navigation.schemas import RouteOut
from test_drivers import operator  # noqa: F401
from test_boarding import assign, make_call, make_shift, person


def test_passengers_and_drivers_see_the_forecast(api):
    venue = api.sql(
        "insert into event_venues (name) values ('조회 시험') returning event_venue_id"
    )[0][0]
    near, far, closed = (
        api.sql(
            "insert into zones (event_venue_id, name, location, status) values (%s, %s,"
            " %s, %s) returning zone_id",
            venue,
            name,
            f"SRID=4326;POINT({lng} 37.5154)",
            status,
        )[0][0]
        for name, lng, status in (
            ("가", 127.0731, "OPEN"),
            ("나", 127.0765, "OPEN"),
            ("다", 127.0731, "CLOSED"),
        )
    )
    api.sql("insert into entrances (zone_id, name) values (%s, '1번 진입로')", near)
    now = api.sql("select date_trunc('minute', now())")[0][0]
    for i in range(5):  # 가: 1분에 2명씩 태우고 24명이 기다린다. 나: 아무도 없다
        for zone, waiting, boarded in ((near, 24, 2), (far, 0, 0)):
            api.sql(
                "insert into zone_metrics (zone_id, bucket_at, waiting, inbound,"
                " occupied_bays, boarded) values (%s, %s, %s, 1, 0, %s)",
                zone,
                now - timedelta(minutes=i),
                waiting,
                boarded,
            )
    api.sql(
        "insert into forecasts (zone_id, as_of, horizon_min, model_ver, waiting_est,"
        " wait_min, capacity_left_est) values (%s, %s, 5, 'T', 20, 10, 0)",
        near,
        now,
    )
    driver, call = make_shift(api), make_call(api)
    assign(api, call, driver)
    token = call.people[0].token
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", call.id)
    seen = api("GET", "/customer/pickup-zones", token, params={"event_venue_id": venue})
    a, b, c = seen["zones"]
    assert (
        a["wait_seconds"],
        a["congestion_level"],
        a["forecast_5m"]["wait_seconds"],
        a["forecast_10m"],
    ) == (720, "HIGH", 600, None)
    assert (
        b["wait_seconds"],
        b["congestion_level"],
        c["is_closed"],
        c["wait_seconds"],
    ) == (0, "LOW", True, None)
    here = {"event_venue_id": venue, "lat": 37.5154, "lng": 127.0731}
    best = api("GET", "/customer/pickup-zones/estimates", token, params=here)
    # 5분 걸어도 줄이 없는 쪽이 빠르다
    assert best["recommended_zone_id"] == far and [
        i["pickup_zone_id"] for i in best["items"]
    ] == [
        far,
        near,
    ]
    assert best["items"][1] == {
        "pickup_zone_id": near,
        "walk_seconds": 0,
        "wait_seconds": 720,
        "total_seconds": 720,
        "fare_estimate_krw": None,
    }
    assert api(
        "GET",
        "/customer/pickup-zones/estimates",
        token,
        params={**here, "walk_limit_minutes": 3, "wait_limit_minutes": 10},
    ) == {"recommended_zone_id": None, "items": []}
    api(
        "GET",
        "/customer/pickup-zones/estimates",
        token,
        400,
        "INVALID_REQUEST",
        params={**here, "walk_limit_minutes": 4},
    )
    # 배차가 확정되면 그때 동의한 예상 요금을 안다
    api.sql("update calls set status = 'CONFIRMED' where call_id = %s", call.id)
    assert {
        i["fare_estimate_krw"]
        for i in api("GET", "/customer/pickup-zones/estimates", token, params=here)[
            "items"
        ]
    } == {9000}
    api.sql("update calls set status = 'COMPLETED' where call_id = %s", call.id)
    api("GET", "/customer/pickup-zones", token, 400, "INVALID_REQUEST")
    api(
        "GET",
        "/driver/entrances/congestion",
        token,
        401,
        "UNAUTHORIZED",
        params={"event_venue_id": venue},
    )
    [road] = api(
        "GET",
        "/driver/entrances/congestion",
        driver.token,
        params={"event_venue_id": venue},
    )["items"]
    assert (
        road["name"],
        road["pickup_zone_id"],
        road["waiting_passenger_count"],
        road["entering_vehicle_count"],
        road["congestion_level"],
    ) == ("1번 진입로", near, 24, 1, "HIGH")


def test_operators_see_the_trend_and_the_error_of_each_model(api, operator):  # noqa: F811
    venue, other = (
        api.sql(
            "insert into event_venues (name) values (%s) returning event_venue_id", name
        )[0][0]
        for name in ("추이 시험", "다른 곳")
    )
    a, b, _ = (
        api.sql(
            "insert into zones (event_venue_id, name, location, status) values (%s, %s,"
            " 'SRID=4326;POINT(127.0731 37.5154)', 'OPEN') returning zone_id",
            place,
            name,
        )[0][0]
        for place, name in ((venue, "가"), (venue, "나"), (other, "다"))
    )
    now = api.sql("select date_trunc('minute', now())")[0][0]

    def count(zone, minutes_ago, waiting):
        api.sql(
            "insert into zone_metrics (zone_id, bucket_at, waiting, inbound,"
            " occupied_bays, boarded) values (%s, %s, %s, 0, 0, 0)",
            zone,
            now - timedelta(minutes=minutes_ago),
            waiting,
        )

    def predict(zone, minutes_ago, model, waiting):
        api.sql(
            "insert into forecasts (zone_id, as_of, horizon_min, model_ver,"
            " waiting_est, wait_min, capacity_left_est) values (%s, %s, 5, %s, %s, 1,"
            " 0)",
            zone,
            now - timedelta(minutes=minutes_ago),
            model,
            waiting,
        )

    for zone, waiting in ((a, 10), (b, 4)):
        count(zone, 6, waiting)
        count(zone, 1, waiting + 6)
    count(a, 3, 99)  # 나 구역이 비어 이 분은 더하지 않는다
    predict(a, 6, "시험-1", 18)  # 실제 16명. 2명 많다
    predict(b, 6, "시험-1", 6)  # 실제 10명. 4명 적다
    predict(a, 6, "시험-2", 16)
    predict(a, 1, "시험-2", 20)  # 아직 5분이 지나지 않아 오차를 모른다
    predict(b, 1, "시험-2", 9)
    token = operator("ADMIN")["access_token"]
    [trend] = api(
        "GET", "/admin/pickup-zones/trends", token, params={"event_venue_id": venue}
    )["items"]
    assert [p["waiting_passenger_count"] for p in trend["actual"]] == [14, 26]
    assert [
        (p["horizon_min"], p["waiting_passenger_count"]) for p in trend["forecast"]
    ] == [(5, 29)]
    found = {
        i["model_ver"]: i
        for i in api("GET", "/admin/forecasts/accuracy", token)["items"]
        if i["model_ver"].startswith("시험")
    }
    first = found["시험-1"]
    assert (
        first["sample_count"],
        first["mean_abs_error"],
        first["mean_error"],
        first["unchanged_abs_error"],
    ) == (2, 3.0, -1.0, 6.0)
    assert (found["시험-2"]["sample_count"], found["시험-2"]["mean_abs_error"]) == (
        1,
        0.0,
    )
    api("GET", "/admin/forecasts/accuracy", token, 400, "INVALID_REQUEST", params={"hours": 0})
    api("GET", "/admin/pickup-zones/trends", None, 401, "UNAUTHORIZED")


def test_drivers_choose_among_venues_with_entrances(api):
    driver = person(api, "driver").token
    with_road, without = (
        api.sql(
            "insert into event_venues (name) values (%s) returning event_venue_id", name
        )[0][0]
        for name in ("진입로 있음", "진입로 없음")
    )
    zone = api.sql(
        "insert into zones (event_venue_id, name, location, status) values (%s, '가',"
        " 'SRID=4326;POINT(127.0731 37.5154)', 'OPEN') returning zone_id",
        with_road,
    )[0][0]
    api.sql("insert into entrances (zone_id, name) values (%s, '1번')", zone)
    seen = {
        i["event_venue_id"] for i in api("GET", "/driver/event-venues", driver)["items"]
    }
    assert with_road in seen and without not in seen


def test_driver_sees_zone_places_and_gets_a_route(api, monkeypatch):
    asked = []

    async def calculate(body, now=None):
        asked.append(body)
        return RouteOut(status="OK", distance_meters=800, duration_seconds=120)

    monkeypatch.setattr("navigation.service.calculate_route", calculate)
    venue = api.sql(
        "insert into event_venues (name) values ('지도 시험') returning event_venue_id"
    )[0][0]
    zones = [
        api.sql(
            "insert into zones (event_venue_id, name, location, status) values (%s, %s,"
            " 'SRID=4326;POINT(127.0731 37.5154)', %s) returning zone_id",
            venue,
            name,
            status,
        )[0][0]
        for name, status in (("지도 가", "OPEN"), ("지도 나", "CLOSED"))
    ]
    token = make_shift(api).token
    items = {
        i["pickup_zone_id"]: i
        for i in api("GET", "/driver/pickup-zones", token)["items"]
    }
    assert items[zones[0]] == {
        "pickup_zone_id": zones[0],
        "name": "지도 가",
        "lat": 37.5154,
        "lng": 127.0731,
        "is_closed": False,
    }
    assert items[zones[1]]["is_closed"] is True
    here = {"lat": 37.5088, "lng": 127.0631, "heading_degrees": 90}
    path = f"/driver/pickup-zones/{zones[0]}/route"
    assert api("POST", path, token, json=here)["status"] == "OK"
    [body] = asked
    assert (body.origin.lat, body.origin.heading_degrees) == (37.5088, 90)
    assert (body.destination.point_id, body.destination.lng) == (zones[0], 127.0731)
    missing = "/driver/pickup-zones/zone_none/route"
    api("POST", missing, token, 404, "PICKUP_ZONE_NOT_FOUND", json=here)
    api("GET", "/driver/pickup-zones", None, 401, "UNAUTHORIZED")
