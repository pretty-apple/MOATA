"""승객과 기사가 보는 승차장 현황과 예측 (노션 API 명세)."""

from datetime import timedelta

from test_boarding import assign, make_call, make_shift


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
