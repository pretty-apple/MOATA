"""시연용 보행·도로 공급으로 끝난 동승 호출이 다시 제안까지 가는지와, 근거나 상대가 없으면 등록하지 않는지. 길찾기 답만 대역이다."""
import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest
from test_dispatch_pipeline import IDS, answer, connect, offer, to_asked, w  # noqa: F401
from test_dispatch_store import dsn  # noqa: F401

import worker_dispatch
from dispatch import cancel, group_rematch, pipeline, planning, reregistration
from dispatch.pool_sources import venue_supply
from dispatch.schemas import CancelIn
from matching import proposals
from navigation import walking
from navigation.schemas import RouteOut

needs_db = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="Postgres 없음")
NEW = "C-3001"


def supplier(w, connect, venue="VENUE-1", walk="OK", route="OK", meanwhile=None):  # noqa: F811
    async def find(here, pickup):
        return None if walk is None else {"status": walk, "walk_seconds": 300 if walk == "OK" else None, "polyline": None}

    async def calculate(req, traffic):
        if meanwhile:
            meanwhile()
        if route != "OK":
            return RouteOut(status=route)
        far = int(walking.meters((req.origin.lat, req.origin.lng), (req.destination.lat, req.destination.lng)))
        return RouteOut(status="OK", distance_meters=far, duration_seconds=far // 5)

    async def current():
        return None
    return venue_supply(connect, venue, w.j["request"]["route_cost_version"], find=find, calculate=calculate, current=current)


def decline(w, connect):  # noqa: F811
    offer(w, connect)
    asyncio.run(proposals.respond(w.member("P2"), w.pid(), "DECLINED", 1, uuid.uuid4(), "hash"))


def newcomer(w):  # noqa: F811
    w.call(NEW, "PA-9", w.at("13:03:30"), w.at("13:18:30"), [("P2-new", 0)])


@needs_db
def test_declined_calls_are_offered_again_with_a_new_partner(w, connect):  # noqa: F811
    decline(w, connect)
    old = w.pid()
    newcomer(w)
    supply = supplier(w, connect)
    for _ in range(2):  # 회차를 되풀이해도 한 번만 등록한다
        asyncio.run(reregistration.run_released(connect, supply))
        resumed, _ = asyncio.run(pipeline.resume(connect, w.j["request"]["route_cost_version"]))
        assert w.count("proposals") == 2 and w.count("dispatch_jobs") == 2, resumed
    asked = {i for i, in w.sql("select call_id from offer_parties where proposal_id <> %s", old)}
    assert len(asked) == 2 and NEW in asked


@needs_db
def test_without_a_partner_the_chance_is_kept_for_later(w, connect):  # noqa: F811
    """방금 거절한 두 호출뿐이면 등록하지 않는다. 상대가 생기면 같은 기록으로 등록한다."""
    decline(w, connect)
    supply = supplier(w, connect)
    assert asyncio.run(supply(IDS)) is None
    assert asyncio.run(reregistration.run_released(connect, supply))[0] == {} and w.count("dispatch_jobs") == 1
    newcomer(w)
    done, = asyncio.run(reregistration.run_released(connect, supply))[0].values()
    assert done["outcome"] == "APPLIED"


def leave(w, who="P2", call="C-1042"):  # noqa: F811
    asked = CancelIn(reason="CHANGE_OF_PLAN", confirmed_fee_krw=0)
    asyncio.run(cancel.cancel_call(w.member(who), call, asked, uuid.uuid4(), "h"))


@needs_db
@pytest.mark.parametrize("step", [offer, to_asked], ids=["대표 응답 전", "기사 요청 뒤"])
def test_the_partner_of_a_canceled_call_is_offered_again_once(w, connect, step):  # noqa: F811
    step(w, connect)
    old = w.pid()
    leave(w)
    supply = supplier(w, connect)
    assert asyncio.run(reregistration.run_released(connect, supply))[0] == {} and w.count("dispatch_jobs") == 1
    newcomer(w)
    for _ in range(2):
        asyncio.run(reregistration.run_released(connect, supply))
        resumed, _ = asyncio.run(pipeline.resume(connect, w.j["request"]["route_cost_version"]))
        assert w.count("proposals") == 2 and w.count("dispatch_jobs") == 2, resumed
    assert w.sql("select call_id from offer_parties where proposal_id <> %s order by call_id", old) == [("C-1043",), (NEW,)]
    assert w.one("select status from calls where call_id = 'C-1042'") == "CANCELED"


@needs_db
def test_nothing_is_registered_after_both_calls_are_canceled(w, connect):  # noqa: F811
    to_asked(w, connect)
    leave(w)
    leave(w, "P3", "C-1043")
    newcomer(w)
    assert asyncio.run(reregistration.run_released(connect, supplier(w, connect)))[0] == {} and w.count("dispatch_jobs") == 1


@needs_db
def test_a_canceled_pair_is_offered_again_without_others(w, connect):  # noqa: F811
    w.driver("V2", zone="B", phase="WAITING", arrived="13:01:00")
    to_asked(w, connect)
    first = w.one("select driver_id from driver_requests")
    trip = answer(w, connect, driver=first)["data"]["trip_id"]
    old, state = w.pid(), w.one("select state_version from shifts where driver_id = %s", first)
    asyncio.run(cancel.cancel_by_driver(first, trip, SimpleNamespace(state_version=state, reason="ETC", detail=None), uuid.uuid4(), "h"))
    w.seen("V2" if first == "D-V1" else "V1", "13:04:25")
    newcomer(w)
    supply = supplier(w, connect)
    assert asyncio.run(supply(IDS))[0] == IDS
    asyncio.run(group_rematch.run_kept(connect, supply))
    resumed, _ = asyncio.run(pipeline.resume(connect, w.j["request"]["route_cost_version"]))
    assert w.sql("select call_id from offer_parties where proposal_id <> %s order by call_id", old) == [(i,) for i in IDS], resumed


@needs_db
@pytest.mark.parametrize("given", [{"walk": None}, {"walk": "NO_ROUTE"}, {"venue": "다른 행사장"}], ids=["보행 계산 실패", "걸어갈 수 없음", "행사장 밖"])
def test_without_a_walk_nothing_is_supplied(w, connect, given):  # noqa: F811
    decline(w, connect)
    newcomer(w)
    assert asyncio.run(supplier(w, connect, **given)(IDS)) is None


@needs_db
@pytest.mark.parametrize("change", [
    "update zones set status = 'CLOSED'",
    "update call_conditions set zone_id = case call_id when 'C-3001' then 'A' else 'B' end",
    "update calls set wait_limit_at = requested_at + interval '3 minutes' where call_id = 'C-3001'",
    "update call_conditions set walk_limit = 4 where call_id = 'C-3001'",
], ids=["구역 닫힘", "고른 구역이 다름", "대기 한도 전에 못 탐", "도보 한도 초과"])
def test_a_partner_who_cannot_share_a_pickup_is_not_used(w, connect, change):  # noqa: F811
    decline(w, connect)
    newcomer(w)
    supply = supplier(w, connect)
    assert asyncio.run(supply(IDS)) is not None
    w.sql(change)
    assert asyncio.run(supply(IDS)) is None


@needs_db
def test_a_failed_route_supplies_nothing(w, connect):  # noqa: F811
    decline(w, connect)
    newcomer(w)
    supply = supplier(w, connect, route="ERROR")
    with pytest.raises(planning.CostsUnavailable):
        asyncio.run(supply(IDS))
    assert asyncio.run(reregistration.run_released(connect, supply))[0] == {} and w.count("dispatch_jobs") == 1


@needs_db
@pytest.mark.parametrize("change", [
    "update calls set version = version + 1 where call_id = 'C-3001'", "update calls set status = 'CANCELED' where call_id = 'C-3001'",
    "update party_members set dropoff = 'SRID=4326;POINT(127.12 37.49)' where participant_id = 'P2-new'"], ids=["조건 변경", "상대 취소", "하차지 변경"])
def test_a_change_while_routes_are_computed_supplies_nothing(w, connect, change):  # noqa: F811
    decline(w, connect)
    newcomer(w)
    assert asyncio.run(supplier(w, connect, meanwhile=lambda: w.sql(change))(IDS)) is None


@pytest.mark.parametrize("venue, version, is_on", [(None, "MAP-2", False), (" ", "MAP-2", False), ("VENUE-1", " ", False), ("VENUE-1", "MAP-2", True)])
def test_worker_supplies_only_when_the_pool_venue_is_configured(monkeypatch, venue, version, is_on):
    monkeypatch.setenv("DISPATCH_SOLO_VENUE_ID", "VENUE-1")  # 혼자 타기만 켠 환경에서 동승이 함께 켜지지 않는다
    monkeypatch.setenv("DISPATCH_ROUTE_COST_VERSION", version)
    monkeypatch.delenv("DISPATCH_POOL_VENUE_ID", raising=False)
    if venue is not None:
        monkeypatch.setenv("DISPATCH_POOL_VENUE_ID", venue)
    assert (worker_dispatch.pool_supply(None) is not None) == is_on
