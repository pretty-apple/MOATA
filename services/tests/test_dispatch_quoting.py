import copy
import os

import pytest
from test_dispatch_store import counts, dsn, register, run, select_j17, w  # noqa: F401

from dispatch import quoting, service

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def maker(w, made, **changes):
    async def make_quote(conn, basis):
        made.append(basis["candidate"]["candidate_id"])
        return w.quote(**changes)
    return make_quote


def chosen(w):
    return w.j["selection"]["selected"][0]["candidate_id"]


def quote(w, make_quote):
    return run(w, lambda c: quoting.quote_for(c, w.j["request"]["job_id"], chosen(w), make_quote))


def test_saved_quote_is_reused(w):
    select_j17(w)
    made = []
    first, second = quote(w, maker(w, made)), quote(w, maker(w, made))
    assert (first["outcome"], second["outcome"], len(made)) == ("APPLIED", "REPLAY", 1)
    assert second["data"]["quote_id"] == first["data"]["quote_id"]
    assert second["data"]["quote_request_id"] == first["data"]["quote_request_id"]


def test_transient_failure_can_be_retried(w):
    select_j17(w)

    async def broken(conn, basis):
        raise ConnectionError
    with pytest.raises(ConnectionError):
        quote(w, broken)
    assert quote(w, maker(w, []))["outcome"] == "APPLIED"


@pytest.mark.parametrize("changes", [{"candidate_id": "다른 후보"}, {"route_plan_version": 99}])
def test_mismatched_quote_holds_nothing(w, changes):
    select_j17(w)
    asked = []

    async def propose(*args):
        asked.append(args)
    done = run(w, lambda c: quoting.propose_pool(c, w.j["request"]["job_id"], chosen(w), maker(w, [], **changes), propose, w.supply()))
    assert (done["error"], asked, counts(w)) == ("REQUOTE", [], (0,) * 6)


@pytest.mark.parametrize("valid_until", ["13:04:02", "bad"])
def test_unusable_expiry_is_not_stored_or_proposed(w, valid_until):
    select_j17(w)
    until = valid_until if valid_until == "bad" else w.z(valid_until)
    done = run(w, lambda c: quoting.propose_pool(c, w.j["request"]["job_id"], chosen(w), maker(w, [], valid_until=until), None, w.supply()))
    assert done["error"] == "REQUOTE" and w.count("dispatch_quotes", "quote_body is not null") == 0
    assert quote(w, maker(w, []))["outcome"] == "APPLIED"


def test_reuse_adds_no_empty_request(w):
    select_j17(w)
    for _ in range(3):
        quote(w, maker(w, []))
    assert w.count("dispatch_quotes") == 1


def test_pool_passes_the_recorded_quote(w):
    select_j17(w)
    got = []

    async def propose(conn, *args):
        got.append(args)
        return service.result("APPLIED")
    supply = w.supply()
    run(w, lambda c: quoting.propose_pool(c, w.j["request"]["job_id"], chosen(w), maker(w, []), propose, supply))
    job_id, candidate_id, request_id, quote_id, given = got[0]
    assert (job_id, candidate_id, given) == (w.j["request"]["job_id"], chosen(w), supply)
    assert w.one("select quote_id from dispatch_quotes where quote_request_id = %s", request_id) == quote_id


def party_only(w, mode="PARTY_ONLY"):
    w.sql("update calls set mode = %s where call_id = 'C-1042'", mode)
    whole, fare = w.j["result"]["candidates"][0], w.quote()["parties"][0]
    plan = whole["route_plan"]
    plan = {**plan, "stops": plan["stops"][:2], "passenger_times": plan["passenger_times"][:2],
            "legs": [{**leg, "on_board": [i for i in leg["on_board"] if i != "P3"]} for leg in plan["legs"][:2]]}
    alone = {**copy.deepcopy(whole), "candidate_id": "S1", "calls": whole["calls"][:1], "seat_count": 2, "route_plan": plan}
    fare |= {"solo_estimate_krw": 24000, "pooled_estimate_krw": 24000, "saving_krw": 0, "offered_cap_krw": 24000,
             "shares": [{"participant_id": "P1", "estimate_krw": 12000}, {"participant_id": "P2", "estimate_krw": 12000}]}
    w.j["request"] |= {"job_id": "J40", "calls": w.j["request"]["calls"][:1], "party_snapshots": w.j["request"]["party_snapshots"][:1]}
    w.j["request"]["party_snapshots"][0]["mode"] = mode
    register(w)

    async def build(conn, job_id):
        return alone, "B-3"
    return build, maker(w, [], candidate_id="S1", parties=[fare], leg_fares_krw=[18000, 6000], estimated_income_krw=24000)


def hold(w, build, make_quote):
    return run(w, lambda c: quoting.hold_single(c, "J40", build, make_quote, w.supply()))


def test_party_only_goes_straight_to_drivers_once(w):
    build, make_quote = party_only(w)
    first, second = hold(w, build, make_quote), hold(w, build, make_quote)
    assert (first["outcome"], first["data"]["proposal_status"], second["outcome"]) == ("APPLIED", "DRIVER_PENDING", "REPLAY")
    assert second["data"]["proposal_id"] == first["data"]["proposal_id"]
    assert counts(w) == (1, 1, 1, 2, 1, 0)


def test_no_candidate(w):
    _, make_quote = party_only(w)

    async def build(conn, job_id):
        return None
    assert hold(w, build, make_quote)["error"] == "NO_CANDIDATE" and counts(w) == (0,) * 6


def test_reservation_is_refused(w):
    build, make_quote = party_only(w)
    w.sql("update calls set scheduled_at = %s where call_id = 'C-1042'", w.at("13:30:00"))
    assert hold(w, build, make_quote)["error"] == "RESERVATION_CALL" and counts(w) == (0,) * 6


def test_pool_is_never_held_alone(w):
    select_j17(w)
    assert hold_job(w) == "NOT_ALONE"


def hold_job(w):
    return run(w, lambda c: quoting.hold_single(c, w.j["request"]["job_id"], None, None, {}))["error"]
