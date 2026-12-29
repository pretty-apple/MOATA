"""#293 기사가 취소한 원 운행의 저장 근거 읽기와 검증. 단위 테스트는 조회를 대신하고, DB 사례는 Postgres가 있는 CI에서 돈다."""
import asyncio
import copy
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import Rollback
from test_dispatch_cancel import to_confirmed
from test_dispatch_kept_pair import LATEST, NOW as PAIR_NOW, A, B, calls, riding, supply
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import admin, cancel, group_rematch, presence, registration, search
from dispatch import repository as repo
from dispatch.group_rematch import Origin, confirm, match, verify
from dispatch.matching_port import DispatchPort
from matching import proposals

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


class Conn:
    """트랜잭션만 흉내 낸다. Rollback은 psycopg처럼 블록에서 삼키고 되돌렸다고 남긴다."""

    def __init__(self):
        self.rolled_back = False

    def transaction(self):
        conn = self

        class Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, kind, error, trace):
                conn.rolled_back = kind is not None
                return kind is Rollback
        return Tx()


def register(monkeypatch, origin=None, released=RELEASED, now_state=None, request=None, saved=None, owned=None, latest=None,
             clocks=(PAIR_NOW, PAIR_NOW)):
    """(결과, 작업 저장을 부른 횟수, 연결). saved는 이미 저장한 작업 본문이고 그때는 실제 register_job이 본문을 대조한다."""
    applied, times, conn = [], iter(clocks), Conn()
    real = group_rematch.service.register_job
    owned = owned or {A: "J-1", B: "J-1"}
    latest = latest or {A: "trip_1", B: "trip_1"}

    async def read(conn, trip_id):
        return origin or stored_origin()

    async def current(conn, ids):
        assert ids == sorted([A, B])
        return now_state or state()

    async def row(conn, query, *values):
        return {"request_body": saved} if saved else None

    async def rows(conn, query, ids):
        if query == group_rematch.LATEST:
            return [{"call_id": i, "trip_id": latest[i], "cancel_reason": "DRIVER_CANCELED"} for i in ids]
        return [{"call_id": i, "dispatch_job_id": owned[i]} for i in ids]

    async def released_generations(conn, trip_id):
        return released or {}

    async def lock(conn):
        pass

    async def clock(conn):
        return next(times)

    async def register_job(conn, request, expected, *, basis=None):
        applied.append(request["job_id"])
        return await real(conn, request, expected, basis=basis) if saved else {"outcome": "APPLIED", "error": None}
    for owner, name, fake in ((group_rematch, "read", read), (group_rematch, "current", current), (repo, "row", row), (repo, "rows", rows),
                              (group_rematch, "released_generations", released_generations),
                              (repo, "lock", lock), (repo, "clock", clock), (group_rematch.service, "register_job", register_job)):
        monkeypatch.setattr(owner, name, fake)
    done = asyncio.run(group_rematch.register(conn, "trip_1", request or job(), {}))
    return done, len(applied), conn


def job(calls=(A, B), deadline=PAIR_NOW + timedelta(seconds=30)):
    return {"job_id": "J-1", "deadline": deadline.isoformat(), "calls": [{"call_id": c} for c in calls]}


def test_the_kept_pair_is_registered_as_one_job(monkeypatch):
    done, applied, conn = register(monkeypatch)
    assert (done["outcome"], applied, conn.rolled_back) == ("APPLIED", 1, False)


def test_the_same_job_is_replayed_after_a_restart(monkeypatch):
    done, applied, _ = register(monkeypatch, saved=job())
    assert (done["outcome"], applied) == ("REPLAY", 1)


@pytest.mark.parametrize("kw, reason", [
    ({"saved": job(calls=(A,)), "request": job(calls=(A,))}, "CALL_CHANGED"),
    ({"saved": job(calls=(A, "C-9")), "request": job(calls=(A, "C-9"))}, "CALL_CHANGED"),
    ({"saved": job(calls=(A,))}, "JOB_ID_REUSED"), ({"saved": job(calls=(A, "C-9"))}, "JOB_ID_REUSED"),
    ({"saved": job(), "owned": {A: "J-1", B: "J-2"}}, "BASIS_CHANGED"),
    ({"saved": job(), "latest": {A: "trip_2", B: "trip_2"}}, "BASIS_CHANGED"),
    ({"saved": job(), "released": None}, "BASIS_INSUFFICIENT"), ({"saved": job(), "released": {A: 4}}, "BASIS_INSUFFICIENT"),
    ({"saved": job(), "origin": Origin("BOARDED", None)}, "BOARDED"),
], ids=["단독 A", "A와 C", "저장은 단독 A", "저장은 A와 C", "한쪽이 다른 작업", "다음 운행이 있음", "세대 없음", "한쪽 세대만", "원 근거 거절"])
def test_an_existing_job_is_not_replayed_without_matching_evidence(monkeypatch, kw, reason):
    done, applied, _ = register(monkeypatch, **kw)
    assert (done["outcome"], done["error"], applied) == ("REJECTED", reason, 0)


def test_the_same_job_id_with_another_body_is_refused(monkeypatch):
    done, _, _ = register(monkeypatch, saved=job(deadline=PAIR_NOW + timedelta(seconds=20)))
    assert done["error"] == "JOB_ID_REUSED"


@pytest.mark.parametrize("kw, reason", [
    ({"released": None}, "BASIS_INSUFFICIENT"), ({"released": {A: 4}}, "BASIS_INSUFFICIENT"),
    ({"now_state": state(calls=calls(a={"dispatch_generation": 9}))}, "BASIS_CHANGED"),
    ({"now_state": state(calls=calls(b={"status": "CANCELED"}))}, "NOT_WAITING"),
    ({"now_state": state(calls=calls(b={"dispatch_job_id": "J-9"}))}, "OWNED"),
    ({"now_state": state(excluded={(A, B)})}, "EXCLUDED_PAIR"), ({"now_state": state(kept=[])}, "NOT_KEPT_PAIR"),
    ({"request": job(calls=(A,))}, "CALL_CHANGED"), ({"request": job(deadline=PAIR_NOW + timedelta(days=1))}, "BASIS_CHANGED"),
    ({"origin": Origin("BOARDED", None)}, "BOARDED"),
], ids=["해제 세대 없음", "한쪽 세대만", "세대 변화", "한쪽 취소", "한쪽 소유", "제외 조합", "조 해제", "한 호출만", "마감 연장", "원 근거 거절"])
def test_one_stale_side_registers_neither(monkeypatch, kw, reason):
    done, applied, _ = register(monkeypatch, **kw)
    assert (done["outcome"], done["error"], applied) == ("REJECTED", reason, 0)


def test_a_job_that_expired_while_saving_is_rolled_back(monkeypatch):
    done, applied, conn = register(monkeypatch, clocks=(PAIR_NOW, PAIR_NOW + timedelta(seconds=30)))
    assert (done["error"], applied, conn.rolled_back) == ("JOB_EXPIRED", 1, True)


def test_a_malformed_request_is_refused(monkeypatch):
    done, applied, _ = register(monkeypatch, request={"job_id": "J-1"})
    assert (done["error"], applied) == ("JOB_BASIS_MISMATCH", 0)


def _canceled_pair(w):  # noqa: F811
    """기사가 취소한 동승 운행과 다시 기다리는 두 호출."""
    old = w.add("proposals", pickup_at=w.at("13:00:00"), expires_at=w.at("13:00:00"), status="CLOSED", close_reason="NO_DRIVER",
                route_plan="{}", entrance="동문")
    trip = w.add("trips", shift_id="S-V1", final_proposal_id=old, status="CANCELED", cancel_reason="DRIVER_CANCELED",
                 ended_at=w.at("13:01:00"), plate_shown="V1")
    for call_id, rep in (("C-1042", "P2"), ("C-1043", "P3")):
        w.add("offer_parties", proposal_id=old, call_id=call_id, rep_id=rep, solo_est=2, pooled_est=1, cap=20000, detour=0, wait=0)
        w.add("trip_parties", trip_id=trip, accepted_proposal_id=old, call_id=call_id, pin_ref="pin", current_rep_id=rep,
              left_at=w.at("13:01:00"))
    return old, trip


@needs_db
def test_the_release_record_survives_failed_attempts(w):  # noqa: F811
    old, trip = _canceled_pair(w)
    ids = ["C-1042", "C-1043"]

    async def record(conn):
        async with conn.transaction():
            assert await group_rematch.released_generations(conn, trip) == {}
            await group_rematch.record_release(conn, old, ids)
    run(w, record)
    w.sql("update calls set dispatch_generation = dispatch_generation + 2")  # 시도가 실패해 풀린 만큼 오른다

    async def read(conn):
        async with conn.transaction():
            return await group_rematch.released_generations(conn, trip)
    now = dict(w.sql("select call_id, dispatch_generation from calls where call_id = any(array['C-1042', 'C-1043'])"))
    assert run(w, read) == now


@needs_db
def test_an_expired_job_no_longer_owns_the_pair(w):  # noqa: F811
    _canceled_pair(w)
    w.sql("insert into dispatch_jobs (job_id, request_body) values ('J-old', '{\"deadline\": \"2000-01-01T00:00:00+00:00\"}')")
    w.sql("update calls set dispatch_job_id = 'J-old' where call_id = any(array['C-1042', 'C-1043'])")

    async def read(conn):
        async with conn.transaction():
            await repo.lock(conn)
            return await group_rematch.current(conn, ["C-1042", "C-1043"])
    assert [c["dispatch_job_id"] for c in run(w, read)["calls"].values()] == [None, None]


# 실제 확정 → 기사 취소 거래 → 등록

IDS = ["C-1042", "C-1043"]


@pytest.fixture
def confirmed(w, monkeypatch):  # noqa: F811
    """test_dispatch_proposal의 linked는 autouse라 가져오면 단위 테스트까지 DB를 요구한다."""
    @asynccontextmanager
    async def connection():
        async with await psycopg.AsyncConnection.connect(w.dsn) as conn:
            yield conn
    for owner in (proposals, cancel):
        monkeypatch.setattr(owner, "db", SimpleNamespace(connection=connection))
    proposals.connect_dispatch(DispatchPort())
    w.trip = to_confirmed(w)
    yield w
    proposals.connect_dispatch(None)


def driver_cancels(w, reason="ETC"):  # noqa: F811
    driver, version = w.sql("select s.driver_id, s.state_version from trips t join shifts s using (shift_id) where t.trip_id = %s", w.trip)[0]
    body = SimpleNamespace(state_version=version, reason=reason, detail=None)
    return asyncio.run(cancel.cancel_by_driver(driver, w.trip, body, uuid.uuid4(), "hash"))


def released(w):  # noqa: F811
    return w.sql("select call_id, reason::int from dispatch_events where kind = 'CALL_RELEASED' order by call_id")


def generations(w):  # noqa: F811
    return w.sql("select call_id, dispatch_generation from calls order by call_id")


def owners(w):  # noqa: F811
    return [j for j, in w.sql("select dispatch_job_id from calls order by call_id")]


def prepared(w, job_id="J-293"):  # noqa: F811
    source = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in source["calls"]}
    costs = {"route_cost_version": source["route_cost_version"], "route_costs": source["route_costs"],
             "dropoff_ids": {r["participant_id"]: r["dropoff_id"] for s in source["party_snapshots"] for r in s["participants"]}}
    return run(w, lambda c: registration.prepare(c, job_id, IDS, places, costs, 30))


def register_pair(w, job_id="J-293", ready=None):  # noqa: F811
    request, expected = ready or prepared(w, job_id)
    return run(w, lambda c: group_rematch.register(c, w.trip, request, expected))


def expire_job(w, job_id):  # noqa: F811
    w.sql("update dispatch_jobs set request_body = jsonb_set(request_body, '{deadline}', '\"2000-01-01T00:00:00Z\"') where job_id = %s", job_id)


@needs_db
def test_the_driver_cancellation_records_what_register_needs(confirmed):
    w = confirmed  # noqa: F811
    driver_cancels(w)
    assert released(w) == generations(w) and len(released(w)) == 2

    ready = prepared(w)
    assert register_pair(w, ready=ready)["outcome"] == "APPLIED" and owners(w) == ["J-293"] * 2
    after = generations(w)
    assert register_pair(w, ready=ready)["outcome"] == "REPLAY"
    assert register_pair(w, "J-293-again")["error"] == "NOT_KEPT_PAIR"  # 답을 기다리는 동안은 조 목록에서도 빠진다
    assert generations(w) == after and owners(w) == ["J-293"] * 2


@needs_db
def test_the_release_record_is_not_shown_to_operators(confirmed):
    w = confirmed  # noqa: F811
    driver_cancels(w)

    async def read(conn):
        return await repo.rows(conn, f"select kind {admin.HISTORY}", *["C-1042"] * admin.HISTORY.count("%s"))
    kinds = {r["kind"] for r in run(w, read)}
    assert "CONFIRMED" in kinds and "CALL_RELEASED" not in kinds


@needs_db
def test_a_breakdown_leaves_no_record(confirmed):
    driver_cancels(confirmed, "VEHICLE_BREAKDOWN")
    assert released(confirmed) == [] and set(confirmed.statuses().values()) == {"UNMATCHED"}


@needs_db
def test_the_record_is_undone_with_the_cancellation(confirmed, monkeypatch):
    async def fail(*args):
        raise RuntimeError("중단")
    monkeypatch.setattr(presence, "clear_presence", fail)
    with pytest.raises(RuntimeError):
        driver_cancels(confirmed)
    assert released(confirmed) == [] and confirmed.count("trips", "status = 'ASSIGNED'") == 1


@needs_db
def test_a_side_that_ran_out_of_time_registers_neither(confirmed):
    w = confirmed  # noqa: F811
    w.sql("update calls set wait_limit_at = clock_timestamp() where call_id = 'C-1043'")
    driver_cancels(w)
    assert [c for c, _ in released(w)] == ["C-1042"] and w.statuses()["C-1043"] == "UNMATCHED"
    assert register_pair(w)["outcome"] == "REJECTED" and owners(w) == [None, None]


@needs_db
def test_an_expired_attempt_is_tried_again_and_ends_at_the_wait_limit(confirmed):
    w = confirmed  # noqa: F811
    driver_cancels(w)
    assert register_pair(w)["outcome"] == "APPLIED"
    expire_job(w, "J-293")
    assert register_pair(w, "J-293-2")["outcome"] == "APPLIED" and owners(w) == ["J-293-2"] * 2

    w.sql("update calls set wait_limit_at = clock_timestamp()")
    assert run(w, cancel.close_expired_waiting) == 0  # 답을 기다리는 작업이 맡고 있다
    expire_job(w, "J-293-2")
    assert run(w, cancel.close_expired_waiting) == 2 and set(w.statuses().values()) == {"UNMATCHED"}


@needs_db
@pytest.mark.parametrize("change, error", [
    ("update calls set status = 'CANCELED' where call_id = 'C-1043'", "NOT_KEPT_PAIR"),
    ("update calls set agreed_cap = agreed_cap + 1 where call_id = 'C-1043'", "CAP_CHANGED"),
    ("update calls set wait_limit_at = wait_limit_at + interval '5 minutes' where call_id = 'C-1043'", "NOT_KEPT_PAIR"),
    ("insert into dispatch_exclusions (call_lo, call_hi, proposal_id) select 'C-1042', 'C-1043', final_proposal_id from trips", "NOT_KEPT_PAIR"),
    ("delete from dispatch_events where kind = 'CALL_RELEASED' and call_id = 'C-1043'", "BASIS_INSUFFICIENT"),
], ids=["한쪽 취소", "상한 변경", "마감 연장", "제외 조합", "한쪽 기록 없음"])
def test_the_looser_generation_never_skips_the_other_checks(confirmed, change, error):
    w = confirmed  # noqa: F811
    driver_cancels(w)
    w.sql("update calls set dispatch_generation = dispatch_generation + 2")
    w.sql(change)
    done = register_pair(w)
    assert (done["outcome"], done["error"], owners(w)) == ("REJECTED", error, [None, None])


@needs_db
def test_changed_conditions_need_a_request_made_from_the_new_ones(confirmed):
    """다시 기다리는 동안 대표가 조건을 바꾸면 세대도 오른다. 옛 조건으로 만든 요청은 등록되지 않는다."""
    w = confirmed  # noqa: F811
    driver_cancels(w)
    stale = prepared(w)
    version = w.one("select state_version from calls where call_id = 'C-1042'")
    asyncio.run(proposals.edit_preferences(w.member("P2"), "C-1042", version, {"detour_limit_minutes": 12}, uuid.uuid4(), "hash"))
    assert register_pair(w, ready=stale)["error"] == "CALL_CHANGED" and owners(w) == [None, None]
    ready = prepared(w)
    assert register_pair(w, ready=ready)["outcome"] == "APPLIED"
    assert [p["detour_limit_seconds"] for p in ready[0]["party_snapshots"]] == [720, 600]


def edits(w, changes):  # noqa: F811
    """혼자인 C-1043이 바꾼다. 최대 인원은 자기 일행보다 커야 해서 두 명인 C-1042는 2로 줄일 수 없다."""
    version = w.one("select state_version from calls where call_id = 'C-1043'")
    asyncio.run(proposals.edit_preferences(w.member("P3"), "C-1043", version, changes, uuid.uuid4(), "hash"))


def groups(w):  # noqa: F811
    return run(w, lambda c: search.waiting_groups(c))


@needs_db
@pytest.mark.parametrize("changes", [
    {"wait_limit_minutes": 12}, {"wait_limit_minutes": 30}, {"max_size": 2}, {"walk_limit_minutes": 7}, {"detour_limit_minutes": 1},
], ids=["한도 줄임", "한도 늘림", "인원", "도보", "우회"])
def test_a_changed_limit_lets_both_search_freely(confirmed, changes):
    """조로는 다시 배차하지 못할 수 있으므로, 묶어 두면 한도까지 배차되지 않는다. 바꾸지 않은 상대도 함께 풀린다."""
    w = confirmed  # noqa: F811
    driver_cancels(w)
    assert groups(w) == {"open": [], "kept": [IDS]}
    edits(w, changes)
    assert groups(w) == {"open": IDS, "kept": []}
    assert register_pair(w)["error"] == "NOT_KEPT_PAIR" and owners(w) == [None, None]

    request, expected = prepared(w, "J-open")
    assert run(w, lambda c: registration.register_open(c, request, expected, search.waiting_groups))["outcome"] == "APPLIED"


@needs_db
@pytest.mark.parametrize("changes", [{"max_size": 4}, {"walk_limit_minutes": 9}, {"detour_limit_minutes": 12}], ids=["인원", "도보", "우회"])
def test_a_wider_condition_keeps_the_pair(confirmed, changes):
    w = confirmed  # noqa: F811
    driver_cancels(w)
    edits(w, changes)
    assert groups(w) == {"open": [], "kept": [IDS]}


@needs_db
def test_the_old_trip_is_closed_once_the_pair_got_another_trip(confirmed):
    w = confirmed  # noqa: F811
    driver_cancels(w)
    ready = prepared(w)
    assert register_pair(w, ready=ready)["outcome"] == "APPLIED"
    old = w.one("select final_proposal_id from trips")
    later = w.add("trips", shift_id="S-V1", final_proposal_id=w.add(
        "proposals", pickup_at=w.at("13:20:00"), expires_at=w.at("13:20:00"), status="CLOSED", close_reason="NO_DRIVER", route_plan="{}",
        entrance="동문"), status="CANCELED", cancel_reason="DRIVER_CANCELED", assigned_at=w.at("13:10:00"), ended_at=w.at("13:11:00"),
        plate_shown="V1")
    for call_id in IDS:
        w.add("trip_parties", trip_id=later, accepted_proposal_id=old, call_id=call_id, pin_ref="pin", left_at=w.at("13:11:00"))
    assert register_pair(w, ready=ready)["error"] == "BASIS_CHANGED"
    w.sql("update calls set dispatch_job_id = null")
    assert register_pair(w, "J-293-2")["error"] == "NOT_KEPT_PAIR"


# 워커가 도는 등록 회차

COSTS = {"route_cost_version": "V", "dropoff_ids": {"a": "S1", "b": "S2", "c": "S2"},
         "route_costs": [{"from": f, "to": t} for f, t in (("P", "S1"), ("P", "S2"), ("S1", "S2"), ("S2", "S1"))]}


def test_only_the_legs_of_the_original_order_are_left():
    got = group_rematch.in_order(COSTS, [["a"], ["b", "c"]])
    assert [(c["from"], c["to"]) for c in got["route_costs"]] == [("P", "S1"), ("P", "S2"), ("S1", "S2")]
    assert len(COSTS["route_costs"]) == 4 and got["dropoff_ids"] == COSTS["dropoff_ids"]


@pytest.mark.parametrize("order", [[["a", "b"], ["c"]], [["a"], ["b"], ["c"]], [["a"], ["b", "x"]]], ids=["다른 곳을 한 정차로", "한 곳을 두 정차로", "하차지 모름"])
def test_other_dropoffs_cannot_keep_the_order(order):
    assert group_rematch.in_order(COSTS, order) is None


@pytest.mark.parametrize("ids, job_id, is_allowed", [
    (["C"], "J-1", True), ([B, A], "JOB-KP-T-1", True), ([A, B], "J-1", False), ([A], "JOB-KP-T-1", False), ([A, "C"], "JOB-KP-T-1", False),
], ids=["일반", "유지할 조", "조가 되기 전의 작업", "조의 한쪽", "조와 다른 호출"])
def test_a_kept_pair_is_proposed_only_by_its_own_job(ids, job_id, is_allowed):
    assert group_rematch.can_propose({"open": ["C"], "kept": [sorted([A, B])]}, ids, job_id) is is_allowed


def supplier(w, seconds=30, extra=(), asked=None):  # noqa: F811
    source = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in source["calls"]}
    costs = {"route_cost_version": source["route_cost_version"], "route_costs": source["route_costs"],
             "dropoff_ids": {r["participant_id"]: r["dropoff_id"] for s in source["party_snapshots"] for r in s["participants"]}}

    async def supply(ids):
        if asked is not None:
            asked.append(ids)
        return [*ids, *extra], places, costs, seconds
    return supply


def round_once(w, supply, after=""):  # noqa: F811
    return asyncio.run(group_rematch.run_kept(proposals.db.connection, supply, after))


@needs_db
def test_a_restarted_round_registers_the_pair_once(confirmed):
    w, asked = confirmed, []  # noqa: F811
    assert round_once(w, supplier(w, asked=asked)) == ({}, "") and asked == []
    driver_cancels(w)
    done, after = round_once(w, supplier(w, extra=["C-9"], asked=asked))
    assert done[w.trip]["outcome"] == "APPLIED" and asked == [IDS]
    first = owners(w)
    assert first[0] == first[1] and first[0].startswith(f"JOB-KP-{w.trip}-")
    assert round_once(w, supplier(w, asked=asked), after) == ({}, "") and owners(w) == first and asked == [IDS]

    expire_job(w, first[0])
    assert round_once(w, supplier(w))[0][w.trip]["outcome"] == "APPLIED"
    assert owners(w)[0] == owners(w)[1] != first[0]


@needs_db
def test_a_breakdown_is_never_picked_up(confirmed):
    w, asked = confirmed, []  # noqa: F811
    driver_cancels(w, "VEHICLE_BREAKDOWN")
    assert round_once(w, supplier(w, asked=asked))[0] == {} and asked == []


@needs_db
def test_a_failed_supply_is_tried_again_next_round(confirmed):
    w = confirmed  # noqa: F811
    driver_cancels(w)

    async def missing(ids):
        return None
    assert round_once(w, missing)[0] == {} and owners(w) == [None, None]
    assert round_once(w, supplier(w))[0][w.trip]["outcome"] == "APPLIED"


@needs_db
def test_a_call_canceled_while_costs_are_collected_registers_neither(confirmed):
    w = confirmed  # noqa: F811
    driver_cancels(w)
    inner = supplier(w)

    async def supply(ids):
        w.sql("update calls set status = 'CANCELED' where call_id = 'C-1043'")
        return await inner(ids)
    done = round_once(w, supply)[0].get(w.trip)
    assert (done is None or done["outcome"] == "REJECTED") and owners(w) == [None, None]
