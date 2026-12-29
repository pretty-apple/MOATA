"""#293 기사가 취소한 원 운행의 저장 근거 읽기와 검증. 단위 테스트는 조회를 대신하고, DB 사례는 Postgres가 있는 CI에서 돈다."""
import asyncio
import copy
import os
from datetime import datetime, timedelta, timezone

import pytest
from test_dispatch_kept_pair import LATEST, NOW as PAIR_NOW, A, B, calls, riding, supply
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import group_rematch
from dispatch import repository as repo
from dispatch.group_rematch import Origin, confirm, match, verify

NOW = datetime(2026, 12, 29, 7, 0, tzinfo=timezone.utc)
needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")


def party(call, rep, *people, **changes):
    return {"call_id": call, "accepted_proposal_id": "P-1", "current_rep_id": rep, "left_at": NOW, "cap": 20000, "agreed_cap": 20000,
            "accepted_participants": list(people)} | changes


def rider(call, who, sequence, **changes):
    return {"call_id": call, "participant_id": who, "status": "WAITING", "boarded_at": None, "alighted_at": None,
            "dropoff_kind": "DROPOFF", "sequence": sequence} | changes


def found(**changes):
    return {"trip": {"trip_id": "T-1", "status": "CANCELED", "cancel_reason": "DRIVER_CANCELED", "final_proposal_id": "P-1", "ended_at": NOW},
            "driver_reasons": ["ETC"],
            "parties": [party("C-1", "A", "A", "B"), party("C-2", "C", "C")],
            "riders": [rider("C-1", "A", 2), rider("C-1", "B", 3), rider("C-2", "C", 2)]} | changes


def changed(where, index=None, **values):
    data = copy.deepcopy(found())
    target = data[where] if index is None else data[where][index]
    target.update(values)
    return data


def test_complete_evidence_gives_only_what_was_stored():
    got = verify(found())
    assert got.reason is None and got.missing == ("released_generation", "wait_limit_at")
    assert got.source == {
        "trip_id": "T-1", "driver_cancel_reason": "ETC", "dropoff_order": [["A", "C"], ["B"]],
        "calls": {"C-1": {"agreed_cap": 20000, "rep_id": "A", "participant_ids": ["A", "B"], "left_at": NOW,
                          "passengers": {"A": "WAITING", "B": "WAITING"}},
                  "C-2": {"agreed_cap": 20000, "rep_id": "C", "participant_ids": ["C"], "left_at": NOW, "passengers": {"C": "WAITING"}}}}


@pytest.mark.parametrize("data, reason", [
    (found(trip=None), "TRIP_NOT_FOUND"),
    (changed("trip", status="ASSIGNED"), "NOT_DRIVER_CANCELED"),
    (changed("trip", cancel_reason="ALL_NO_SHOW"), "NOT_DRIVER_CANCELED"),
    (found(driver_reasons=[]), "CANCEL_REASON_MISSING"),
    (found(driver_reasons=["ETC", "CANNOT_ARRIVE_ON_TIME"]), "CANCEL_REASON_MISSING"),
    (found(parties=found()["parties"][:1]), "NOT_PAIR"),
    (changed("parties", 1, left_at=None), "NOT_RELEASED"),
    (changed("parties", 1, left_at=NOW - timedelta(seconds=1)), "LEFT_SEPARATELY"),
    (changed("parties", 1, accepted_proposal_id="P-0"), "PROPOSAL_MISMATCH"),
    (changed("parties", 0, current_rep_id=None), "REP_MISSING"),
    (changed("parties", 0, current_rep_id="C"), "REP_MISSING"),
    (changed("riders", 0, status="BOARDED"), "BOARDED"),
    (changed("riders", 0, alighted_at=NOW), "BOARDED"),
    (changed("riders", 0, sequence=None), "PASSENGERS_INCOMPLETE"),
    (changed("riders", 0, dropoff_kind="PICKUP"), "PASSENGERS_INCOMPLETE"),
    (found(riders=found()["riders"][:2]), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 0, accepted_participants=None), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 0, accepted_participants=["A"]), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 0, accepted_participants=[1, 2]), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 0, accepted_participants=["A", None]), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 0, accepted_participants=["A", 1]), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 0, accepted_participants={"A": 1, "B": 2}), "PASSENGERS_INCOMPLETE"),
    (changed("parties", 1, accepted_participants="C"), "PASSENGERS_INCOMPLETE"),
    (found(driver_reasons=[None]), "CANCEL_REASON_MISSING"),
    (found(driver_reasons=["  "]), "CANCEL_REASON_MISSING"),
    (changed("parties", 0, cap=None), "CAP_MISSING"),
    (changed("parties", 0, agreed_cap=None), "CAP_MISSING"),
    (changed("parties", 0, agreed_cap=21000), "CAP_CHANGED"),
])
def test_missing_or_contradicting_evidence_gives_no_source(data, reason):
    got = verify(data)
    assert (got.reason, got.source) == (reason, None)


def test_read_takes_one_read_only_snapshot(monkeypatch):
    data, asked = found(), []

    async def rows(conn, query, *args):
        asked.append(args)
        return {group_rematch.TRIP: [data["trip"]], group_rematch.REASONS: [{"reason": "ETC"}],
                group_rematch.PARTIES: data["parties"], group_rematch.RIDERS: data["riders"], group_rematch.JOB: []}[query]
    monkeypatch.setattr(repo, "rows", rows)

    class Conn:
        modes = []

        def transaction(self):
            class Tx:
                async def __aenter__(_):
                    return None

                async def __aexit__(_, *args):
                    return False
            return Tx()

        async def execute(self, query, values=None):
            self.modes.append(query)
    conn = Conn()
    assert asyncio.run(group_rematch.read(conn, "T-1")) == verify(data)
    assert conn.modes == ["set transaction isolation level repeatable read read only"] and asked == [("T-1",)] * 5
    for query in (group_rematch.TRIP, group_rematch.REASONS, group_rematch.PARTIES, group_rematch.RIDERS, group_rematch.JOB):
        assert query.lstrip().startswith("select") and "for update" not in query


@needs_db
def test_the_queries_match_the_stored_shape(w):  # noqa: F811
    """제안 요약(dispatch_context)이 없는 과거 모양의 운행은 승객 완전성을 확인할 수 없다."""
    old = w.add("proposals", pickup_at=w.at("13:00:00"), expires_at=w.at("13:00:00"), status="CLOSED", close_reason="NO_DRIVER",
                route_plan="{}", entrance="동문")
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=old, status="CANCELED", cancel_reason="DRIVER_CANCELED",
                 ended_at=w.at("13:01:00"), plate_shown="서울 배차 V1")
    w.add("trip_events", trip_id=trip, event_type="DRIVER_CANCEL_REASON", reason="ETC", actor="DRIVER")
    stop = w.add("trip_stops", trip_id=trip, sequence=2, kind="DROPOFF", name="하차", location="SRID=4326;POINT(127.1 37.5)")
    for call_id, rep in (("C-1042", "P2"), ("C-1043", "P3")):
        w.add("offer_parties", proposal_id=old, call_id=call_id, rep_id=rep, solo_est=2, pooled_est=1, cap=20000, detour=0, wait=0)
        joined = w.add("trip_parties", trip_id=trip, accepted_proposal_id=old, call_id=call_id, pin_ref="pin", current_rep_id=rep,
                       left_at=w.at("13:01:00"))
        w.add("trip_passengers", trip_party_id=joined, participant_id=rep, dropoff_stop_id=stop)
    got = run(w, lambda c: group_rematch.read(c, trip))
    assert (got.reason, got.source) == ("PASSENGERS_INCOMPLETE", None)
    assert run(w, lambda c: group_rematch.read(c, "T-NONE")).reason == "TRIP_NOT_FOUND"


def job_calls(**limits):
    return [{"call_id": c, "wait_limit_at": limits.get(c[-1], "2026-12-29T07:10:00Z")} for c in ("C-1", "C-2")]


def test_the_first_deadline_comes_only_from_the_stored_job_request():
    got = verify(found(job_calls=job_calls()))
    assert got.missing == ("released_generation",)
    assert {c["wait_limit_at"] for c in got.source["calls"].values()} == {datetime(2026, 12, 29, 7, 10, tzinfo=timezone.utc)}


@pytest.mark.parametrize("stored", [None, [], job_calls()[:1], job_calls(**{"2": None}), job_calls(**{"2": "내일"}),
                                    job_calls(**{"2": "2026-12-29T07:10:00"})],
                         ids=["작업 없음", "빈 목록", "한쪽만", "값 없음", "모양 다름", "시간대 없음"])
def test_an_unreadable_job_request_leaves_the_deadline_missing(stored):
    got = verify(found(job_calls=stored))
    assert got.reason is None and got.missing == ("released_generation", "wait_limit_at")
    assert all("wait_limit_at" not in c for c in got.source["calls"].values())


@pytest.mark.parametrize("again", ["2026-12-29T07:10:00Z", "2026-12-29T07:20:00Z"], ids=["같은 값", "다른 값"])
def test_a_repeated_call_in_the_job_request_leaves_the_deadline_missing(again):
    got = verify(found(job_calls=[*job_calls(), {"call_id": "C-1", "wait_limit_at": again}]))
    assert got.missing == ("released_generation", "wait_limit_at")


def stored_origin():
    """저장 근거가 다 있는 원 운행. 해제 직후 세대만 따로 받는다."""
    people = {A: ("ptc_1", 1), B: ("ptc_2", 2)}
    return Origin(None, {
        "trip_id": "trip_1", "driver_cancel_reason": "CANNOT_ARRIVE_ON_TIME", "dropoff_order": [["ptc_2"], ["ptc_1"]],
        "calls": {c: {"wait_limit_at": datetime(2026, 12, 29, 14, 10 + n, tzinfo=timezone.utc), "agreed_cap": 10000 + n, "rep_id": who,
                      "participant_ids": [who], "left_at": PAIR_NOW - timedelta(minutes=1), "passengers": {who: "WAITING"}}
                  for c, (who, n) in people.items()}}, ("released_generation",))


RELEASED = {A: 4, B: 5}


def state(**changes):
    return {"calls": calls(), "kept": [[A, B]], "latest": LATEST, "excluded": set()} | changes


def matched(released=RELEASED, now_state=None):
    return match(stored_origin(), released, now_state or state(), riding(), supply(), PAIR_NOW)


def test_stored_evidence_gives_the_same_candidate_after_a_restart():
    first = matched()
    assert first.reason is None and matched().basis["candidate_id"] == first.basis["candidate_id"]


@pytest.mark.parametrize("released", [None, {}, {A: 4}], ids=["없음", "빈 값", "한쪽만"])
def test_the_current_generation_never_stands_in_for_the_released_one(released):
    assert matched(released).reason == "BASIS_INSUFFICIENT"


def test_refused_evidence_is_passed_through():
    got = match(Origin("BOARDED", None), RELEASED, state(), riding(), supply(), PAIR_NOW)
    assert (got.reason, got.basis) == ("BOARDED", None)


def test_an_already_held_pair_is_not_matched_twice():
    held = state(calls=calls(a={"active_proposal_id": "P-9"}))
    assert matched(now_state=held).reason == "OWNED"


@pytest.mark.parametrize("changes, reason", [
    ({"calls": calls(a={"dispatch_generation": 5})}, "BASIS_CHANGED"), ({"calls": calls(b={"version": 6})}, "BASIS_CHANGED"),
    ({"calls": calls(a={"status": "CANCELED"})}, "NOT_WAITING"), ({"excluded": {(A, B)}}, "EXCLUDED_PAIR"),
    ({"kept": []}, "NOT_KEPT_PAIR"),
], ids=["세대", "조건 버전", "취소", "제외", "조 해제"])
def test_the_recheck_under_lock_drops_a_stale_candidate(changes, reason):
    assert confirm(matched().basis, stored_origin(), RELEASED, state(**changes), riding(), None, PAIR_NOW) == reason


@needs_db
def test_the_current_state_is_read_in_the_shape_the_judge_takes(w):  # noqa: F811
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=w.add(
        "proposals", pickup_at=w.at("13:00:00"), expires_at=w.at("13:00:00"), status="CLOSED", close_reason="NO_DRIVER",
        route_plan="{}", entrance="동문"), status="CANCELED", cancel_reason="DRIVER_CANCELED", ended_at=w.at("13:01:00"), plate_shown="V1")
    ids = ["C-1042", "C-1043"]
    old = w.one("select final_proposal_id from trips where trip_id = %s", trip)
    for call_id, rep in zip(ids, ("P2", "P3")):
        w.add("offer_parties", proposal_id=old, call_id=call_id, rep_id=rep, solo_est=2, pooled_est=1, cap=20000, detour=0, wait=0)
        w.add("trip_parties", trip_id=trip, accepted_proposal_id=old, call_id=call_id, pin_ref="pin", current_rep_id=rep,
              left_at=w.at("13:01:00"))

    async def read(conn):
        async with conn.transaction():
            await repo.lock(conn)
            return await group_rematch.current(conn, ids)
    got = run(w, read)
    assert set(got) == {"calls", "kept", "latest", "excluded"} and sorted(got["calls"]) == ids
    assert got["latest"] == {i: (trip, "DRIVER_CANCELED") for i in ids} and got["excluded"] == set()
    assert set(got["calls"]["C-1042"]) == {"status", "mode", "version", "dispatch_generation", "wait_limit_at", "agreed_cap", "rep_id",
                                           "participant_ids", "active_proposal_id", "dispatch_job_id", "has_hold"}
    assert got["calls"]["C-1042"]["wait_limit_at"].microsecond == 0 and got["calls"]["C-1042"]["has_hold"] is False
