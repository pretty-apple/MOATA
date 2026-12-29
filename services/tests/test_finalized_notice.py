"""분담금이 확정되면 본인에게만 알린다(settlement.finalized)."""

import pytest
from test_drivers import operator  # noqa: F401
from test_hold_decisions import decide
from test_notice_events import NOTICES, publish
from test_payments import fake_pg, receipt, ride, work  # noqa: F401

FINALIZED = "settlement.finalized"
# 두 명 일행과 한 명 일행이 같이 탄다
PARTIES = [{"민지": 1, "윤서": 2}, {"지호": 3}]


def list_notices(api, trip, who):
    publish(api)
    return [
        (n["category"], n["title"], n["target"])
        for n in api("GET", NOTICES, trip.token[who])["items"]
        if n["event_type"] == FINALIZED
    ]


def expected(trip):
    target = {"type": "TRIP", "id": trip.id}
    return [("PAYMENT", "이용 요금이 확정됐어요", target)]


def list_events(api, trip):
    return api.sql(
        "select entity_kind, entity_key, state_version, payload from outbox where"
        " event_type = %s and payload->>'trip_id' = %s",
        FINALIZED,
        trip.id,
    )


def test_everyone_is_told_once_after_settlement(api, ride):  # noqa: F811
    trip = ride(parties=PARTIES)
    for who in trip.people:
        assert list_notices(api, trip, who) == expected(trip)
    # 발행이 겹쳐도 알림은 하나다
    api.sql("update outbox set published_at = null where event_type = %s", FINALIZED)
    for who in trip.people:
        assert list_notices(api, trip, who) == expected(trip)
    pushed = api.sql(
        "select distinct channel from notices join outbox using (outbox_id) where"
        " event_type = %s and payload->>'trip_id' = %s",
        FINALIZED,
        trip.id,
    )
    assert pushed == [("PUSH",)]


def test_only_the_owner_hears_about_a_share(api, ride):  # noqa: F811
    """같은 차나 같은 일행이라도 남의 분담금 이벤트는 받지 않고, 금액도 싣지 않는다."""
    from realtime import READERS

    trip = ride(parties=PARTIES)
    app, readers = READERS["SHARE"]
    events = {
        key: (kind, version, data)
        for kind, key, version, data in list_events(api, trip)
    }
    assert len(events) == len(trip.people)
    for who, person in trip.people.items():
        mine = receipt(api, trip, who)
        share = mine["share_id"]
        assert (app, api.sql(readers, share)) == ("customer", [(person.member,)])
        kind, version, data = events[share]
        assert (kind, version) == ("SHARE", None)
        assert data == {
            "trip_id": trip.id,
            "order_id": mine["order_id"],
            "share_id": share,
        }


@pytest.mark.parametrize("decision, is_told", [("CHARGE", True), ("VOID", False)])
def test_held_share_is_told_when_billing_resumes(
    api, ride, operator, decision, is_told  # noqa: F811
):
    trip = ride(is_interrupted=True)
    mine = {who: receipt(api, trip, who) for who in trip.people}
    held = [who for who, r in mine.items() if r["is_billing_held"]]
    assert held and len(held) < len(mine)
    for who in mine:
        assert list_notices(api, trip, who) == ([] if who in held else expected(trip))
    decide(api, operator("ADMIN"), mine[held[0]]["share_id"], decision)
    assert list_notices(api, trip, held[0]) == (expected(trip) if is_told else [])
    for who in held[1:]:
        assert list_notices(api, trip, who) == []
