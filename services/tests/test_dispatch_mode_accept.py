"""제품의 _apply는 아직 503이다. linked가 그 자리에 넣는 것이 공개 API에 연결할 방법이다 (#302)."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial

import pytest
from psycopg.types.json import Jsonb
from test_boarding import key
from test_call_conversion import agree, as_dispatch, connect, convert, estimate, refuse, road, saved, searching, send, wait_for  # noqa: F401

from core.http import ApiError
from dispatch import mode_switch, party_inputs, service, solo_resume, supply
from dispatch import repository as repo


@pytest.fixture
def linked(monkeypatch):
    from calls import conversion

    async def apply(conn, plan):
        return await mode_switch.accept(conn, plan.basis, plan.quote_expires_at, partial(conversion._end_original, conn, plan),
                                        partial(conversion._open_successor, conn, plan))
    monkeypatch.setattr(conversion, "_apply", apply)
    monkeypatch.setattr(supply, "source", (None, "MAP-2"))
    return conversion


def own(api, *groups):
    job = f"job-{groups[0].call}"
    api.sql("insert into dispatch_jobs (job_id, request_body) values (%s, %s)", job, Jsonb({"deadline": "2999-01-01T00:00:00Z"}))
    api.sql("update calls set dispatch_job_id = %s, dispatch_generation = dispatch_generation + 1 where call_id = any(%s)", job, [g.call for g in groups])


def owner(api, g):
    return api.sql("select status, dispatch_job_id from calls where call_id = %s", g.call)[0]


@pytest.mark.parametrize("size", [1, 2])
def test_converted_call_leaves_its_job_and_waits_for_the_worker(api, linked, size):
    g, partner = searching(api, size, has_benefits=True), searching(api)
    own(api, g, partner)
    # 접수 시험의 경로에는 제품(party.plans)이 저장하는 순번이 없다
    api.sql("update route_plans set stops = (select jsonb_agg(x.stop || jsonb_build_object('sequence', x.no) order by x.no)"
            " from jsonb_array_elements(stops) with ordinality x(stop, no)) where route_plan_id = %s", g.route)
    body, headers = agree(estimate(api, g)), key()
    data = convert(api, g, body, headers=headers)
    assert data == {"previous_call_id": g.call, "call_id": data["call_id"], "mode": g.mode, "status": "REQUESTED"}
    assert (owner(api, g), owner(api, partner)) == (("CANCELED", None), ("REQUESTED", None))
    assert convert(api, g, body, headers=headers) == data
    assert api.sql("select count(*) from calls where parent_call_id = %s", g.call) == [(1,)]

    async def worker_sees(conn):
        step = await solo_resume.read(conn, data["call_id"])
        async with conn.transaction():
            call = (await repo.load_calls(conn, [data["call_id"]]))[data["call_id"]]
            is_agreed = await service._has_agreed_limit(conn, call)
        return step.action, is_agreed, (await party_inputs.read_for_call(conn, data["call_id"]))["reason"] if size == 2 else None
    assert as_dispatch(api, worker_sees) == ("REGISTER", True, None)


def test_nothing_changes_while_dispatch_is_off(api, linked, monkeypatch):
    g = searching(api, has_benefits=True)
    own(api, g)
    body, headers = agree(estimate(api, g)), key()
    with monkeypatch.context() as off:
        off.setattr(supply, "source", None)
        refuse(api, g, body, 503, "DISPATCH_UNAVAILABLE", headers=headers)
    convert(api, g, body, headers=headers)


@pytest.mark.parametrize("left, is_converted", [(85, False), (110, True)])
def test_too_little_time_to_dispatch_keeps_the_original(api, linked, left, is_converted):
    g = searching(api, has_benefits=True)
    own(api, g)
    api.sql("update calls set requested_at = now() + make_interval(secs => %s) - interval '15 minutes', wait_limit_at = now() + make_interval(secs => %s)"
            " where call_id = %s", left, left, g.call)
    body = agree(estimate(api, g))
    if is_converted:
        convert(api, g, body)
    else:
        refuse(api, g, body, 409, "WAIT_LIMIT_ELAPSED")


@pytest.mark.parametrize("left, is_tried", [(timedelta(seconds=90), False), (timedelta(seconds=90, microseconds=1), True)])
def test_exactly_the_hold_margin_is_too_little(monkeypatch, left, is_tried):
    now, tried = datetime(2026, 12, 24, 13, tzinfo=timezone.utc), []

    async def clock(conn):
        return now

    async def switch(conn, call_id, **_):
        tried.append(call_id)
        return mode_switch.Switched("SWITCH_FAILED", call_id)
    monkeypatch.setattr(supply, "source", (None, "MAP-2"))
    monkeypatch.setattr(repo, "clock", clock)
    monkeypatch.setattr(mode_switch, "switch", switch)
    with pytest.raises(ApiError) as refused:
        asyncio.run(mode_switch.accept(None, {"call_id": "C-1", "wait_limit_at": now + left}, now + left, None, None))
    assert refused.value.error == ("DISPATCH_UNAVAILABLE" if is_tried else "WAIT_LIMIT_ELAPSED") and tried == ["C-1"] * is_tried


@pytest.mark.parametrize("failure, status, error", [
    (RuntimeError("저장"), 503, "DISPATCH_UNAVAILABLE"), (ApiError(409, "PAYMENT_METHOD_INVALID", "카드"), 409, "PAYMENT_METHOD_INVALID"),
], ids=["모르는 실패", "접수의 거절 사유"])
def test_failed_opening_restores_the_call_its_job_and_partner(api, linked, monkeypatch, failure, status, error):
    g, partner = searching(api, has_benefits=True), searching(api)
    own(api, g, partner)
    before = saved(api, partner)
    body, headers = agree(estimate(api, g)), key()

    async def fail(*_, **__):
        raise failure
    with monkeypatch.context() as broken:
        broken.setattr(linked.payments, "prepare_payment", fail)
        refuse(api, g, body, status, error, headers=headers)
    assert saved(api, partner) == before
    convert(api, g, body, headers=headers)


def test_two_consents_at_once_open_one_call(api, linked):
    g = searching(api)
    own(api, g)
    body = agree(estimate(api, g))
    with ThreadPoolExecutor(2) as pool, connect(api) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        asking = [pool.submit(send, api, g, body) for _ in range(2)]
        wait_for(api, 2)
        other.commit()
        answers = sorted((a.result(timeout=10).status_code, a.result().json()["error"]) for a in asking)
    assert answers == [(201, None), (409, "CALL_NOT_SEARCHING")]
    assert api.sql("select count(*) from calls where parent_call_id = %s", g.call) == [(1,)]
