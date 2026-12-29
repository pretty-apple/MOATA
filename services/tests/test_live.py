import random
from datetime import datetime, timedelta, timezone

import pytest

from prediction import live

T = datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)


def ago(seconds):
    return T - timedelta(seconds=seconds)


def now(*calls):
    return live.count_people(calls, T)["Z"][T]


def test_every_minute_adds_up():
    rows = live.count_people(
        [
            (
                "Z",
                2,
                ago(600),
                [
                    (ago(600), "REQUESTED"),
                    (ago(300), "CONFIRMED"),
                    (ago(120), "BOARDED"),
                    (ago(30), "COMPLETED"),
                ],
            ),
            ("Z", 3, ago(90), []),
            ("Z", 1, ago(400), [(ago(200), "PROVISIONAL")]),
            ("Z", 4, ago(3600), [(ago(45), "CANCELED")]),
            ("Z", 1, ago(500), [(ago(100), "UNMATCHED")]),
        ],
        T,
    )["Z"]
    assert len(rows) == 15
    last = rows[T]
    assert (
        last["waiting_people"],
        last["unassigned_people"],
        last["provisional_people"],
        last["assigned_not_boarded_people"],
    ) == (4, 4, 1, 0)
    # 탄 뒤 운행이 끝난 것은 다시 세지 않는다
    assert (last["canceled_people"], last["boarded_people"]) == (
        4,
        0,
    )
    # 한 시간 전에 온 4명은 새 신청이 아니다
    assert sum(r["new_people"] for r in rows.values()) == 7
    before = 4
    for r in rows.values():
        before += (
            r["new_people"]
            - r["boarded_people"]
            - r["canceled_people"]
            - r["expired_people"]
        )
        assert r["waiting_people"] == before


def test_minute_boundaries():
    assert now(("Z", 1, T, []))["new_people"] == 1  # 기준 시각에 온 신청은 이 분이다
    assert now(("Z", 1, ago(60), []))["new_people"] == 0  # 딱 1분 전은 앞 분이다
    future = now(
        ("Z", 1, ago(90), [(T + timedelta(seconds=1), "BOARDED")]),
        ("Z", 1, T + timedelta(seconds=1), []),
    )
    assert (
        future["waiting_people"],
        future["new_people"],
        future["boarded_people"],
    ) == (1, 0, 0)


def test_reservations_wait_from_the_ride_time():
    assert now(
        ("Z", 2, ago(30), [(ago(9000), "REQUESTED"), (ago(900), "CONFIRMED")])
    ) == {
        **dict.fromkeys(live.PEOPLE, 0),
        "new_people": 2,
        "assigned_not_boarded_people": 2,
        "waiting_people": 2,
    }
    canceled_before = now(
        ("Z", 2, ago(30), [(ago(900), "CANCELED")]), ("Z", 1, ago(3000), [])
    )
    assert (
        canceled_before["new_people"],
        canceled_before["canceled_people"],
        canceled_before["waiting_people"],
    ) == (0, 0, 1)
    boarded_early = now(("Z", 2, T + timedelta(minutes=5), [(ago(20), "BOARDED")]))
    assert (
        boarded_early["new_people"],
        boarded_early["boarded_people"],
        boarded_early["waiting_people"],
    ) == (2, 2, 0)


def test_same_moment_and_rematching():
    assert (
        now(("Z", 1, ago(30), [(ago(20), "CONFIRMED"), (ago(20), "BOARDED")]))[
            "boarded_people"
        ]
        == 1
    )
    again = now(("Z", 1, ago(300), [(ago(100), "CONFIRMED"), (ago(20), "REQUESTED")]))
    assert (
        again["unassigned_people"],
        again["assigned_not_boarded_people"],
        again["new_people"],
    ) == (1, 0, 0)


def test_changing_the_mode_is_not_a_new_request():
    """2명이 부르다 혼자 타기로 바꾸면 한 명은 계속 기다리고 한 명은 떠난 것이다."""
    old = (2, ago(600), [(ago(600), "REQUESTED"), (ago(30), "CANCELED")])
    same = now(("Z", *old, 0, 2), ("Z", 2, ago(30), [], 2, 0))
    assert (same["new_people"], same["canceled_people"], same["waiting_people"]) == (
        0,
        0,
        2,
    )
    alone = now(("Z", *old, 0, 1), ("Z", 1, ago(30), [], 1, 0))
    assert (alone["new_people"], alone["canceled_people"], alone["waiting_people"]) == (
        0,
        1,
        1,
    )


@pytest.fixture
def places(api):
    from tools import fake_calls

    policy, places = fake_calls.prepare(api.conn)
    # 다시 켜도 구역이 늘지 않는다
    assert fake_calls.prepare(api.conn) == (
        policy,
        places,
    )
    yield fake_calls, policy, places
    for table in ("call_events", "call_conditions", "calls"):
        api.sql(
            f"delete from {table} where call_id in (select call_id from calls where"
            " policy_id = %s)",
            policy,
        )
    for table in ("forecasts", "zone_metrics"):
        api.sql(f"delete from {table} where zone_id = any(%s)", list(places))


def wrong(api):
    """(이력이 틀린 호출, 구역이 없는 호출).

    다른 테스트가 넣은 호출도 있어 늘어난 만큼만 본다.
    """
    return api.sql(live.WRONG.replace("%(waiting)s", "%s"), list(live.WAITING))[0]


def mine(seen):
    return {
        name: (given, row)
        for name, given, row in seen
        if name.endswith(" 승차장") and name[0] in "ABC"
    }


def test_fake_calls_become_forecasts(api, places, monkeypatch):
    fake, policy, zones = places
    monkeypatch.setattr(fake, "WAVE", float("inf"))  # 몇 시에 돌려도 같은 흐름
    before = wrong(api)
    as_of = api.sql("select date_trunc('minute', now())")[0][0]
    fake.fill_past(api.conn, policy, zones, as_of, random.Random(1))
    _, seen, saved, _ = live.run_forecast(api.conn, as_of)
    rows = mine(seen)
    assert sorted(rows) == ["A 승차장", "B 승차장", "C 승차장"] and wrong(api) == before

    # 워커와 다른 방법(DB에서 바로 세기)으로 맞춰 본다
    for name, zone in api.sql(
        "select name, zone_id from zones where zone_id = any(%s)", list(zones)
    ):
        given, row = rows[name]
        waiting = api.sql(
            "select coalesce(sum(headcount), 0) from calls join call_conditions using"
            " (call_id) where zone_id = %s and status in ('REQUESTED', 'PROVISIONAL',"
            " 'CONFIRMED')",
            zone,
        )[0][0]
        (new,) = api.sql(
            "select coalesce(sum(headcount), 0) from calls join call_conditions using"
            " (call_id) where zone_id = %s and requested_at > %s and requested_at"
            " <= %s",
            zone,
            as_of - timedelta(minutes=5),
            as_of,
        )[0]
        (boarded,) = api.sql(
            "select coalesce(sum(headcount), 0) from call_events join call_conditions"
            " using (call_id) where zone_id = %s and after_status = 'BOARDED' and"
            " occurred_at > %s and occurred_at <= %s",
            zone,
            as_of - timedelta(minutes=5),
            as_of,
        )[0]
        five, ten = row["forecasts"]
        assert given["waiting_people"] == waiting > 0
        assert (five["new_request_people"], ten["new_request_people"]) == (new, 2 * new)
        (left,) = api.sql(
            "select coalesce(sum(headcount), 0) from call_events join call_conditions"
            " using (call_id) where zone_id = %s and after_status in ('BOARDED',"
            " 'CANCELED') and occurred_at > %s and occurred_at <= %s",
            zone,
            as_of - timedelta(minutes=5),
            as_of,
        )[0]
        assert [f["waiting_people"] for f in (five, ten)] == [
            max(0, waiting + live.contract.round_half_up(k * (new - left) / 2))
            for k in (1, 2)
        ]
        assert five["capacity_people_per_min"] == pytest.approx(boarded / 5)
        assert (row["source"], row["as_of"]) == (
            "OBSERVED",
            live.contract.format_utc(as_of),
        )
        assert api.sql(
            "select waiting from zone_metrics where zone_id = %s and bucket_at = %s",
            zone,
            as_of,
        ) == [(waiting,)]
    assert (
        saved
        >= 6
        == api.sql(
            "select count(*) from forecasts where as_of = %s and zone_id = any(%s)",
            as_of,
            list(zones),
        )[0][0]
    )

    # 운영자 승차장 조회에 보이고, 다시 돌리거나 워커가 꺼졌다 켜져도 늘거나 달라지지
    # 않는다
    from backoffice.field import ZONES

    venue = api.sql(
        "select event_venue_id from event_venues where name = %s", fake.VENUE
    )[0][0]
    shown = {
        r[1]: (r[5], r[10]["5"]["waiting_passenger_count"])
        for r in api.sql(ZONES, venue, venue)
    }
    assert shown == {
        name: (given["waiting_people"], row["forecasts"][0]["waiting_people"])
        for name, (given, row) in rows.items()
    }
    _, again, more, _ = live.run_forecast(api.conn, as_of)
    assert more == 0 and mine(again) == rows


@pytest.mark.parametrize(
    "reason, is_linked, is_same_zone, expected",
    [
        ("MODE_CHANGED", True, True, (0, 0)),
        ("MODE_CHANGED", True, False, (2, 2)),  # 다른 승차장으로 가면 그곳엔 신규다
        ("MODE_CHANGED", False, True, (2, 2)),
        ("CHANGE_OF_PLAN", True, True, (2, 2)),  # 취소하고 다시 부른 것이다
    ],
)
def test_only_linked_mode_changes_are_carried(
    api, places, reason, is_linked, is_same_zone, expected
):
    fake, policy, zones = places
    here, there, *_ = zones
    as_of = api.sql("select date_trunc('minute', now())")[0][0]
    fake.create_calls(api.conn, policy, here, as_of - timedelta(minutes=30), 2)
    [(old,)] = api.sql("select call_id from calls where policy_id = %s", policy)
    at = as_of - timedelta(seconds=30)
    fake.move_calls(api.conn, here, "REQUESTED", "CANCELED", at, 1)
    api.sql(
        "update call_events set reason = %s where call_id = %s and after_status ="
        " 'CANCELED'",
        reason,
        old,
    )
    fake.create_calls(api.conn, policy, here if is_same_zone else there, at, 2)
    if is_linked:
        api.sql(
            "update calls set parent_call_id = %s where policy_id = %s and call_id <>"
            " %s",
            old,
            policy,
            old,
        )
    counted = live.count_people(live.list_calls(api.conn, as_of), as_of)
    rows = [counted[zone][as_of] for zone in (here, there)]
    assert (
        sum(r["new_people"] for r in rows),
        sum(r["canceled_people"] for r in rows),
    ) == expected
    assert sum(r["waiting_people"] for r in rows) == 2


def test_missing_history_and_zone_are_reported(api, places):
    fake, policy, zones = places
    zone = next(iter(zones))
    as_of = api.sql("select date_trunc('minute', now())")[0][0]
    for _ in range(2):
        fake.create_calls(api.conn, policy, zone, as_of - timedelta(minutes=2), 1)
    one, two = [
        r[0] for r in api.sql("select call_id from calls where policy_id = %s", policy)
    ]
    before = wrong(api)
    api.sql("update calls set status = 'CONFIRMED' where call_id = %s", one)
    api.sql("update call_conditions set zone_id = null where call_id = %s", two)
    *_, warnings = live.run_forecast(api.conn, as_of)
    assert (
        wrong(api) == (before[0] + 1, before[1] + 1)
        and f"{before[0] + 1}건" in warnings[0]
        and f"{before[1] + 1}건" in warnings[1]
    )


def test_vehicles_bays_and_closed_zone(api, places):
    from tools.demo import create

    made = create(api.conn)
    api.sql(
        "update zones set name = '차량 시험 승차장' where zone_id = %s", made["zone_id"]
    )
    now_ = api.sql("select now()")[0][0]
    api.sql(
        "insert into call_conditions (call_id, zone_id, ready_at, headcount, taxi_type)"
        " values (%s, %s, now(), 2, 'MEDIUM')",
        made["call_id"],
        made["zone_id"],
    )
    api.sql(
        "update reservations set status = 'OCCUPIED' where bay_id in (select bay_id"
        " from bays where zone_id = %s)",
        made["zone_id"],
    )

    def look():
        return next(
            g
            for n, g, _ in live.run_forecast(
                api.conn, now_.replace(second=0, microsecond=0)
            )[1]
            if n == "차량 시험 승차장"
        )

    assert (
        look()["inbound_vehicles"],
        look()["occupied_bays"],
        look()["free_bays"],
    ) == (1, 1, 0)
    api.sql("update zones set status = 'CLOSED' where zone_id = %s", made["zone_id"])
    api.sql(
        "update reservations set status = 'RELEASED' where bay_id in (select bay_id"
        " from bays where zone_id = %s)",
        made["zone_id"],
    )
    assert (look()["is_closed"], look()["free_bays"]) == (True, 0)


def test_more_than_three_zones_are_split():
    zones = [("V", str(n), "") for n in range(4)] + [("W", "9", "")]
    assert [[z[1] for z in g.values()] for g in live.group_zones(zones)] == [
        ["0", "1", "2"],
        ["3"],
        ["9"],
    ]


def test_worker_survives_a_dead_database(monkeypatch, capsys):
    import worker_predict

    class Stop(Exception):
        pass

    def sleep(seconds):
        assert 0 < seconds <= worker_predict.INTERVAL
        raise Stop

    monkeypatch.setattr(
        worker_predict, "database_url", lambda: "postgresql://nmm:x@127.0.0.1:1/nmm"
    )
    monkeypatch.setattr(worker_predict.time, "sleep", sleep)
    with pytest.raises(Stop):
        worker_predict.main()
    assert "다음 차례에 다시" in capsys.readouterr().out
