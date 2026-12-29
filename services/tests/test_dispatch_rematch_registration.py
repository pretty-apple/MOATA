"""해제된 재탐색 호출이 실제 등록 경로(prepare → register_open → register_job)로 원 세대에 한 번만 등록되는지 확인한다 (#294).

register는 03이 연결할 자리를 시험에서 채운 것이다. 승차 후보·이동 비용·하차지 ID는 J17의 값이며 운영 수집의 증거는 아니다.
"""
from test_dispatch_rematch import database, left_alone, linked, rematch_now  # noqa: F401
from test_dispatch_rematch_handoff import connector, generation, pending
from test_dispatch_store import dsn, run, w  # noqa: F401

from dispatch import registration, rematch_handoff, search

CALL, JOB = "C-1042", "J-rematch"


async def prepare(conn, w):  # noqa: F811
    sent = w.j["request"]
    places = {c["call_id"]: c["pickup_candidates"] for c in sent["calls"]}
    costs = {"route_cost_version": sent["route_cost_version"], "route_costs": sent["route_costs"],
             "dropoff_ids": {p["participant_id"]: p["dropoff_id"] for s in sent["party_snapshots"] for p in s["participants"]}}
    return await registration.prepare(conn, JOB, [CALL], places, costs, 5)


def stored(w):  # noqa: F811
    return w.count("dispatch_jobs", f"job_id = '{JOB}'"), w.sql("select dispatch_job_id, dispatch_generation from calls where call_id = %s", CALL)


@database
def test_the_released_call_is_registered_once_at_its_generation(left_alone):
    w = left_alone
    rematch_now(w)
    first, kept = generation(w), []

    async def register(call_id, at):
        async with connector(w)() as conn:
            request, expected = await prepare(conn, w)
            if expected[call_id][2] != at:  # 다시 읽은 세대로 바꿔 넣지 않는다
                return None
            kept.append((request, expected))
            done = await registration.register_open(conn, request, expected, search.waiting_groups)
            return done["outcome"], done["error"]

    async def hand(_):
        return (await rematch_handoff.hand_off(connector(w), register))[0]
    assert run(w, hand) == {CALL: ("APPLIED", None)}
    assert stored(w) == (1, [(JOB, first + 1)])
    assert run(w, hand) == {} and pending(w) == []
    again = run(w, lambda c: registration.register_open(c, *kept[0], search.waiting_groups))
    assert again["outcome"] == "REPLAY" and stored(w) == (1, [(JOB, first + 1)])


@database
def test_a_request_prepared_before_the_generation_moved_is_refused(left_alone):
    w = left_alone
    rematch_now(w)
    first = generation(w)

    async def go(conn):
        request, expected = await prepare(conn, w)
        assert expected[CALL][2] == first
        w.sql("update calls set dispatch_generation = dispatch_generation + 1 where call_id = %s", CALL)
        return await registration.register_open(conn, request, expected, search.waiting_groups)
    done = run(w, go)
    assert (done["outcome"], done["error"]) == ("REJECTED", "CALL_CHANGED")
    assert stored(w) == (0, [(None, first + 1)])
