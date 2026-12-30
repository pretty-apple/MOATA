"""매칭 요청을 만들고 등록하는 사이의 규약. DB 없이 가짜 저장소로 돈다.

A에 보내는 JSON과 등록 근거는 따로 다닌다. 근거가 없거나 다른 요청의 것이면 첫 등록은 아무것도 쓰지 않고 거절한다.
"""
import asyncio
import copy
import json
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from dispatch_world import DROPOFFS, J17

from dispatch import repository as repo
from dispatch import search, service
from dispatch.basis import JobBasis

NOW = datetime.fromisoformat("2026-12-24T13:04:00+00:00")
REQUEST = J17["request"]
IDS = ["C-1042", "C-1043"]
COPIES = {"dict": dict, "얕은 복사": lambda r: r.copy(), "JSON 왕복": lambda r: json.loads(json.dumps(r))}


class Store:
    """호출 두 건과 작업 표. 쓰기는 모두 writes에 남는다."""

    def __init__(self):
        self.jobs, self.writes, self.calls = {}, [], {}
        parties = {p["party_id"]: p for p in REQUEST["party_snapshots"]}
        for c in REQUEST["calls"]:
            p = parties[c["party_id"]]
            self.calls[c["call_id"]] = {
                **{k: c[k] for k in ("call_id", "version", "party_id", "policy_id")}, "route_version": 1, "dispatch_generation": 0, "status": "REQUESTED",
                "mode": p["mode"], "rep_id": p["rep_id"], **{k: datetime.fromisoformat(c[k]) for k in ("requested_at", "wait_limit_at")},
                "limits": {"taxi_type": p["taxi_type"], "gender_rule": "SAME_GENDER", "headcount": p["headcount"], "max_size": p["max_size"],
                           "ready_at": datetime.fromisoformat(p["ready_at"]), "walk_limit": 8, "wait_limit": 15, "detour_limit": 10},
                "people": [{"participant_id": x["participant_id"], "invite_seq": x["invite_seq"], "member_id": f"M-{x['participant_id']}",
                            "status": "ACTIVE", "phone_verified": True, "gender": "FEMALE", "pool_consent_at": NOW,
                            "dropoff": str(DROPOFFS[x["participant_id"]][2:])} for x in p["participants"]]}

    def person(self, participant):
        return next(x for c in self.calls.values() for x in c["people"] if x["participant_id"] == participant)

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query, values=()):
        self.writes.append(query)
        if query.startswith("insert into dispatch_jobs"):
            self.jobs[values[0]] = {"request_body": json.loads(json.dumps(values[1].obj)), "basis": values[2].obj}
        elif query.startswith("update calls set dispatch_job_id"):
            for call_id in values[1]:
                self.calls[call_id]["dispatch_generation"] += 1
        else:
            raise AssertionError(query)


@pytest.fixture
def store(monkeypatch):
    s = Store()

    async def lock(conn):
        pass

    async def row(conn, query, *values):
        assert "from dispatch_jobs where job_id" in query
        return copy.deepcopy(s.jobs.get(values[0]))

    async def rows(conn, query, *values):
        assert "dispatch_exclusions" in query
        return []

    async def load_calls(conn, ids):
        return {i: copy.deepcopy(s.calls[i]) for i in sorted(ids) if i in s.calls}

    async def clock(conn):
        return NOW
    for name, fake in (("lock", lock), ("row", row), ("rows", rows), ("load_calls", load_calls), ("clock", clock)):
        monkeypatch.setattr(repo, name, fake)
    return s


def build(s, job_id="J17"):
    places = {c["call_id"]: copy.deepcopy(c["pickup_candidates"]) for c in REQUEST["calls"]}
    costs = {"route_cost_version": "MAP-2", "route_costs": copy.deepcopy(REQUEST["route_costs"]),
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for x in REQUEST["party_snapshots"] for p in x["participants"]}}
    return asyncio.run(search.new_request(s, job_id, IDS, places, costs, 5))


def versions(s):
    return {i: (c["version"], c["route_version"], c["dispatch_generation"]) for i, c in s.calls.items()}


def register(s, request, expected=None, **basis):
    done = asyncio.run(service.register_job(s, request, versions(s) if expected is None else expected, **basis))
    return done["outcome"], done["error"]


def refused(s, error, request, expected=None, **basis):
    writes, jobs, calls = list(s.writes), copy.deepcopy(s.jobs), copy.deepcopy(s.calls)
    assert register(s, request, expected, **basis) == ("REJECTED", error)
    assert (s.writes, s.jobs, s.calls) == (writes, jobs, calls)


def change_member(s):
    s.person("P1")["member_id"] = "M-P9"


def move_home(s):
    s.person("P1")["dropoff"] = "(126.9794, 37.5665)"


CHANGES = {"회원": (change_member, "PARTY_CHANGED"), "하차": (move_home, "ROUTE_CHANGED")}


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("copied", COPIES)
def test_copied_request_without_its_basis_is_refused(store, copied, change):
    request = COPIES[copied](build(store))
    CHANGES[change][0](store)
    refused(store, "JOB_BASIS_REQUIRED", request)


@pytest.mark.parametrize("copied", COPIES)
def test_lost_basis_is_not_rebuilt_from_the_present(store, copied):
    """아무것도 바뀌지 않았어도 알 수 없으므로 거절한다."""
    refused(store, "JOB_BASIS_REQUIRED", COPIES[copied](build(store)))


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("copied", COPIES)
def test_copied_request_with_its_basis_sees_the_change(store, copied, change):
    request = build(store)
    CHANGES[change][0](store)
    refused(store, CHANGES[change][1], COPIES[copied](request), basis=request.basis)
    refused(store, CHANGES[change][1], request)


@pytest.mark.parametrize("copied", COPIES)
def test_unchanged_copy_with_its_basis_is_registered(store, copied):
    request = build(store)
    assert register(store, COPIES[copied](request), basis=request.basis) == ("APPLIED", None)
    assert len(store.writes) == 2 and store.jobs["J17"]["request_body"] == REQUEST
    assert store.jobs["J17"]["basis"]["C-1042"]["members"] == {"P1": "M-P1", "P2": "M-P2"}


def test_built_request_is_registered_as_it_is(store):
    assert register(store, build(store)) == ("APPLIED", None)


def test_resending_does_not_need_the_basis(store):
    request = build(store)
    assert register(store, request) == ("APPLIED", None)
    writes, kept = list(store.writes), copy.deepcopy(store.jobs)
    change_member(store)
    for again in (request, *(make(request) for make in COPIES.values())):
        assert register(store, again, {}) == ("REPLAY", None)
    refused(store, "JOB_ID_REUSED", {**request, "deadline": "2026-12-24T13:04:06Z"}, {})
    refused(store, "JOB_ID_REUSED", {**request, "max_candidates_per_bucket": 3.0}, {})
    assert (store.writes, store.jobs) == (writes, kept)


def _set(*path, value):
    def change(request):
        target = request
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return change


TAMPERED = {
    "마감": _set("deadline", value="2026-12-24T13:09:00Z"), "참을 1로": _set("calls", 0, "version", value=True), "소수": _set("max_candidates_per_bucket", value=3.0),
    "경로 비용": _set("route_costs", 0, value={}), "도보": _set("calls", 0, "pickup_candidates", 0, "walk_seconds", value=1),
    "참여자": _set("party_snapshots", 0, "participants", 0, "participant_id", value="P9"), "호출 순서": lambda r: r["calls"].reverse(),
    "호출 빠짐": lambda r: r["calls"].pop(), "작업 ID": _set("job_id", value="J99"), "표시 못 할 값": _set("memo", value=float("nan")),
    "문자 아닌 ID": _set("job_id", value=["J17"]), "저장 못 할 값": _set("memo", value={1, 2})}


@pytest.mark.parametrize("name", TAMPERED)
def test_basis_covers_the_whole_body(store, name):
    """만든 뒤에 본문을 고치면, 같은 객체든 복사본이든 근거와 맞지 않는다."""
    request = build(store)
    copied = copy.deepcopy(dict(request))
    TAMPERED[name](copied)
    refused(store, "JOB_BASIS_MISMATCH", copied, basis=request.basis)
    TAMPERED[name](request)
    refused(store, "JOB_BASIS_MISMATCH", request)


def test_basis_of_another_request_is_refused(store):
    first, second = build(store, "J17"), build(store, "J32")
    refused(store, "JOB_BASIS_MISMATCH", first, basis=second.basis)
    refused(store, "JOB_BASIS_MISMATCH", dict(second), basis=first.basis)


@pytest.mark.parametrize("basis", [{}, "J17", True, {"C-1042": {"members": {}}}])
def test_anything_but_a_real_basis_is_refused(store, basis):
    refused(store, "JOB_BASIS_MISMATCH", dict(build(store)), basis=basis)


@pytest.mark.parametrize("calls", ["", "[]", "{}", "null", "[1]", '{"C-1042":{}}', '{"C-1042":{"versions":[1,1,0]}}', '{"C-1042": {}, "C-1043": {}}', '{"C-1042": 1, "C-1043": null}', None])
def test_damaged_basis_is_refused_without_an_error(store, calls):
    request = build(store)
    refused(store, "JOB_BASIS_MISMATCH", dict(request), basis=JobBasis(request.basis.job_id, request.basis.body, calls))


@pytest.mark.parametrize("moment", ["lock", "row", "load_calls", "clock", "execute"])
@pytest.mark.parametrize("is_copied", [True, False])
def test_what_was_checked_is_what_is_saved(store, monkeypatch, moment, is_copied):
    """등록을 기다리는 동안 부른 쪽이 요청이나 expected를 고쳐도, 처음 받은 내용으로 검사하고 그대로 저장한다."""
    built = build(store)
    request, expected = copy.deepcopy(dict(built)) if is_copied else built, versions(store)
    owner = store if moment == "execute" else repo
    original = getattr(owner, moment)

    async def meddle(*args):
        request["party_snapshots"][0]["walk_limit_seconds"] = 999
        request["calls"][0]["pickup_candidates"].append({"pickup_point_id": "POINT-09"})
        request["job_id"] = "J99"
        expected["C-1042"] = (9, 9, 9)
        return await original(*args)
    monkeypatch.setattr(owner, moment, meddle)
    assert register(store, request, expected, basis=built.basis) == ("APPLIED", None)
    assert store.jobs.keys() == {"J17"} and store.jobs["J17"]["request_body"] == REQUEST


def test_late_job_does_not_take_the_calls_back(store):
    """J17을 만들어 두고 J32가 먼저 등록되면, 그때 버전을 새로 읽어 와도 늦은 J17은 거절된다."""
    late = build(store, "J17")
    first_seen = versions(store)
    assert register(store, build(store, "J32")) == ("APPLIED", None)
    for expected in (first_seen, versions(store)):
        refused(store, "CALL_CHANGED", late, expected)
        refused(store, "CALL_CHANGED", dict(late), expected, basis=late.basis)


@pytest.mark.parametrize("key", ["version", "route_version", "dispatch_generation"])
def test_version_read_later_does_not_hide_a_change(store, key):
    request, before = build(store), versions(store)
    store.calls["C-1042"][key] += 1
    refused(store, "CALL_CHANGED", request, before)
    refused(store, "CALL_CHANGED", request)


def test_ordinary_refusals_stay_the_same(store):
    request = build(store)
    refused(store, "CALL_CHANGED", request, {"C-1042": (1, 1, 0)})
    saved = store.calls["C-1042"]["wait_limit_at"]
    store.calls["C-1042"]["wait_limit_at"] = None
    refused(store, "MISSING_LIMIT", request)
    store.calls["C-1042"]["wait_limit_at"] = NOW
    refused(store, "WAIT_EXPIRED", request)
    store.calls["C-1042"] |= {"wait_limit_at": saved, "status": "CANCELED"}
    refused(store, "CALL_CHANGED", request)


def test_body_for_a_stays_the_same_and_hides_the_basis(store):
    request = build(store)
    assert request == REQUEST and json.dumps(request, sort_keys=True) == json.dumps(REQUEST, sort_keys=True)
    for shown in (json.dumps(request), repr(request), str(request), repr(request.basis), str(request.basis), f"{request.basis}"):
        assert "M-P" not in shown and "127." not in shown
    with pytest.raises(AttributeError):
        request.basis.calls = "{}"
