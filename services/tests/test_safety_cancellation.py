from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_fare_estimates import road  # noqa: F401
from test_reservations import book, cancel, confirm, me, noon  # noqa: F401
from test_safety import cases, links, panic, report, share, stop, transaction, wait_for


@pytest.fixture
def booked(api, me):  # noqa: F811
    made = book(api, me)
    x = confirm(api, made)
    me.ride = x.ride
    return SimpleNamespace(made=made, id=x.trip.id, calls=[SimpleNamespace(id=made["call_id"])])


def in_order(api, x, *jobs):
    with ThreadPoolExecutor(len(jobs)) as pool:
        with transaction() as conn:
            conn.execute("select 1 from trips where trip_id = %s for update", (x.id,))
            sent = []
            for i, job in enumerate(jobs):
                sent.append(pool.submit(job))
                wait_for(api, i + 1)
        return [s.result(15) for s in sent]


def trip_status(api, x):
    return api.sql("select t.status, c.status from trips t join trip_parties using (trip_id) join calls c using (call_id) where trip_id = %s", x.id)


@pytest.mark.parametrize("name, first, second", [
    ("share", (201,), (409, "SHARE_NOT_ALLOWED")), ("stop", (200,), (200,)), ("panic", (409, "PASSENGER_NOT_ON_BOARD"), (409, "PASSENGER_NOT_ON_BOARD")),
    ("report", (409, "INVALID_TRIP_STATUS"), (409, "ASSIGNMENT_NOT_READY"))])
@pytest.mark.parametrize("is_canceled_first", [False, True])
def test_cancellation_does_not_deadlock(api, me, booked, name, first, second, is_canceled_first):  # noqa: F811
    made = name == "stop" and share(api, booked, me)
    want = second if is_canceled_first else first
    jobs = [{"share": lambda: share(api, booked, me, *want), "stop": lambda: stop(api, made["share_id"], me, *want),
             "panic": lambda: panic(api, booked, me, *want), "report": lambda: report(api, booked, me, *want)}[name],
            lambda: cancel(api, me, booked.made, 2000)]
    done = in_order(api, booked, *(jobs[::-1] if is_canceled_first else jobs))
    assert done[0 if is_canceled_first else 1]["fee_krw"] == 2000
    assert trip_status(api, booked) == [("CANCELED", "CANCELED")] and cases(api, me) == []
    assert [revoked is not None for _, revoked in links(api, me)] == {"share": [] if is_canceled_first else [False], "stop": [True]}.get(name, [])


def test_share_and_stop_and_cancellation_together(api, me):  # noqa: F811
    for _ in range(8):
        made = book(api, me)
        x = confirm(api, made)
        path, headers = f"/api/v1/customer/calls/{made['call_id']}/share-links", {"Authorization": f"Bearer {me.token}"}
        old = api.client.post(path, headers=headers).json()["data"]["share_id"]
        with ThreadPoolExecutor(5) as pool:
            canceled = pool.submit(cancel, api, me, made, 2000)
            starts = [pool.submit(api.client.post, path, headers=headers) for _ in range(2)]
            stops = [pool.submit(api.client.delete, f"/api/v1/customer/share-links/{old}", headers=headers) for _ in range(2)]
            assert canceled.result(15)["fee_krw"] == 2000
            assert {s.result(15).status_code for s in starts} <= {201, 409} and {s.result(15).status_code for s in stops} == {200}
        assert api.sql("select status from trips where trip_id = %s", x.trip.id) == [("CANCELED",)]
        api.sql("update order_shares set status = 'VOIDED' where ride_id = %s", x.ride)
        api.sql("update sanctions set status = 'REVOKED' where member_id = %s", me.id)  # 세 번째부터 걸리는 당일 취소 제한
