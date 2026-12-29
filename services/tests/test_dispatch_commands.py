import os
from uuid import uuid4

import pytest
from test_dispatch_views import ask, dsn, run, w  # noqa: F401

from dispatch import commands

pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


class Stale(Exception):
    pass


def respond(w, decision="ACCEPTED", driver="D-V1", key=None, fails=0, reply=None):
    log = {"eta": [], "reply": []}

    async def reply_driver(conn, *args):
        log["reply"].append(args)
        if len(log["reply"]) <= fails:
            raise Stale
        return reply or {"data": {"result": "CONFIRMED"}, "error": None}

    async def collect_supply(proposal_id, driver_id):
        log["eta"].append(driver_id)
        return {"route_cost_version": "V", "etas": {}}

    async def go(conn):
        return await commands.respond(conn, driver, w.proposal, {"version": 1, "attempt_no": 1, "decision": decision}, key or uuid4(),
                                      "원문지문", reply_driver=reply_driver, collect_supply=collect_supply, stale=Stale, started=1.0)
    return run(w, go), log


def test_new_acceptance_asks_eta_once(w):
    ask(w)
    out, log = respond(w)
    driver, proposal, body, _, request_hash, supply, started = log["reply"][0]
    assert (driver, proposal, body["decision"], request_hash, started) == ("D-V1", w.proposal, "ACCEPTED", "원문지문", 1.0)
    assert (log["eta"], supply["route_cost_version"], out["data"]["result"]) == (["D-V1"], "V", "CONFIRMED")


def test_decline_is_translated_without_eta(w):
    ask(w)
    _, log = respond(w, "DECLINED")
    assert (log["eta"], log["reply"][0][2]["decision"], log["reply"][0][5]) == ([], "REJECTED", commands.NO_SUPPLY)


def test_missing_decline_reason_is_filled_without_touching_the_original(w):
    ask(w)
    body, seen = {"version": 1, "attempt_no": 1, "decision": "DECLINED"}, []

    async def reply_driver(conn, *args):
        seen.append(args[2])

    run(w, lambda c: commands.respond(c, "D-V1", w.proposal, body, uuid4(), "지문", reply_driver=reply_driver, collect_supply=None,
                                      stale=Stale, started=1.0))
    assert seen[0]["decline_reason"] is None and body == {"version": 1, "attempt_no": 1, "decision": "DECLINED"}


@pytest.mark.parametrize("change", ["update driver_requests set decision = 'ACCEPTED', replied_at = '2026-12-24T13:04:01Z',"
                                    " closed_at = '2026-12-24T13:04:01Z', close_reason = 'ACCEPTED'",
                                    "update driver_requests set closed_at = '2026-12-24T13:04:01Z', close_reason = 'TIMEOUT'"])
def test_answered_or_closed_request_needs_no_eta(w, change):
    ask(w)
    w.sql(change)
    assert respond(w)[1]["eta"] == []


def test_stored_key_needs_no_eta(w):
    ask(w)
    key = uuid4()
    w.add("idempotency_keys", user_id="D-V1", key=key, request_hash="원문지문")
    assert respond(w, key=key)[1]["eta"] == []


def test_other_driver_gets_no_eta_and_the_error_passes_through(w):
    ask(w)
    refused = {"data": None, "error": "NOT_REQUESTED_DRIVER"}
    out, log = respond(w, driver="D-X", reply=refused)
    assert (out, log["eta"]) == (refused, [])


def test_stale_evidence_is_refetched_with_a_limit(w):
    ask(w)
    _, log = respond(w, fails=1)
    assert (len(log["eta"]), len(log["reply"])) == (2, 2)
    with pytest.raises(Stale):
        respond(w, fails=3)


def test_public_word_only(w):
    with pytest.raises(ValueError):
        respond(w, "REJECTED")
