"""접수된 일행 전용 호출의 연속 경로 비용 근거 (#297). 실제 HTTP·Postgres·길찾기로 본다.

#400(교통 스냅샷과 비용 버전)은 이 브랜치에 없어 FakeSupply가 약속된 모양만 대신한다. 실제 #400과 맞는지는 합본에서 따로 본다.
도로는 test_party_plans의 동서 2.2km 한 줄이다. 1km에 150초이고, 지나친 곳으로 돌아가려면 동쪽 끝(2100m)에서 돌아야 한다.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.pq import TransactionStatus
from test_call_create import as_dispatch
from test_nav_engine import at
from test_party_plans import FAR, NEAR, call, call_body, confirm, confirmed_group, edit, real_engine, roads, saved  # noqa: F401

from dispatch import party_inputs, party_route_costs, planning
from navigation import service as nav
from navigation.schemas import Leg, Pickup, RouteIn, RouteOut, RoutePoint
from navigation.traffic import Traffic

PICKUP = 100  # 승차 지점은 일행이 적은 출발지(0m)와 다른 곳이다


class FakeSupply:
    """#400 traffic_source의 대역. 한 스냅샷으로 방향마다 calculate를 부르고, 방향은 요청에서 붙인다."""

    def __init__(self, is_together=False, change=lambda answers: answers, during=lambda: None, snapshots=None, ask=lambda queries: queries):
        self.is_together, self.change, self.during, self.snapshots, self.ask = is_together, change, during, snapshots, ask
        self.version, self.later, self.made, self.statuses, self.given = "cost-1", timedelta(0), 0, {}, None
        self.looking, self.is_same = lambda: None, None  # 버전을 묻는 동안 일어나는 일과 마지막 답

    def __call__(self, clock, wait_limit_at, *, calculate):
        self.made += 1
        self.clock, self.wait_limit_at, self.calculate = clock, wait_limit_at, calculate
        return self

    async def legs(self, queries, depart_at):
        queries = self.ask(queries)
        snapshots = self.snapshots or [snapshot()] * len(queries)
        self.asked_at = await self.clock()
        until = min(self.asked_at + timedelta(seconds=60), self.wait_limit_at)

        async def ask(query, now):
            start, stop = (RoutePoint(point_id=query[end], **query[where]) for end, where in (("from", "origin"), ("to", "destination")))
            out = await self.calculate(RouteIn(depart_at=depart_at, origin=start, destination=stop), now)
            self.statuses[query["from"], query["to"]] = out.status
            return {"from": query["from"], "to": query["to"], "status": out.status, "distance_m": out.distance_meters,
                    "duration_seconds": out.duration_seconds, "route_cost_version": self.version, "valid_until": until}
        asking = [ask(*pair) for pair in zip(queries, snapshots, strict=True)]
        answers = await asyncio.gather(*asking) if self.is_together else [await one for one in asking]
        self.during()
        if any(a["status"] not in ("OK", "NO_ROUTE") for a in answers):
            raise planning.CostsUnavailable("MISSING")
        self.given = self.change(answers)
        return self.given

    async def is_current(self, version, valid_until):
        self.looking()
        self.is_same = version == self.version and await self.clock() + self.later < valid_until
        return self.is_same


class Stopwatch:
    """party_route_costs만 보는 경과시계. 손으로 돌리지 않으면 멈춰 있다."""
    now = 0.0

    def monotonic(self):
        return self.now

    def spend(self, seconds):
        self.now += seconds


def snapshot():
    graph = nav._graph()
    return Traffic("snapshot", graph.version, graph.edges.seconds, {}, graph.top_speed, datetime.now(timezone.utc))


def pickup(east=PICKUP, name="PICKUP-1"):
    lat, lng = at(east, 0)
    return Pickup(pickup_point_id=name, lat=lat, lng=lng)


def read(api, call_id, supply, where=None):
    return as_dispatch(api, lambda conn: party_route_costs.read(conn, call_id, where or pickup(), supply))


def is_unchanged(api, found):
    return as_dispatch(api, lambda conn: party_route_costs.is_unchanged(conn, found))


def called(api, *spots):
    g = confirmed_group(api, *spots)
    g.call = call(api, g, call_body(api, g))["call_id"]
    return g


def held(found):
    assert not {"basis", "route_costs", "route_legs", "valid_until"} & found.keys()
    return found["outcome"], found["reason"]


def usable(api):
    """고치기 전에는 READY인 호출. 다른 까닭으로 보류된 것을 고친 탓으로 보지 않게 한다."""
    g = called(api)
    assert read(api, g.call, FakeSupply())["outcome"] == "READY"
    return g


def fail():
    raise planning.CostsUnavailable("MISSING")


def table(found):
    return {(x["from"], x["to"]): (x["distance_m"], x["duration_seconds"]) for x in found["route_costs"]}


@pytest.fixture
def driven(monkeypatch):
    """실제 길찾기를 그대로 쓰면서 무엇을 물었는지만 적는다."""
    real, asked = nav.calculate_route, []

    async def calculate_route(req, now=None):
        asked.append(([p.point_id for p in (req.origin, *req.waypoints, req.destination)], now, req.depart_at))
        return await real(req, now)
    monkeypatch.setattr(nav, "calculate_route", calculate_route)
    return asked


@pytest.fixture
def numbers(monkeypatch):
    """승차 → 가까운 곳 360초, 이어서 117초. 가까운 곳에서 새로 출발하면 90초다. changes로 답을 바꾼다. P06이 경로를 만들 때는 실제 길찾기를 쓴다."""
    real, changes = nav.calculate_route, {}
    known = {("PICKUP-1", "STOP-1", "STOP-2"): [360, 117], ("PICKUP-1", "STOP-1"): [360], ("PICKUP-1", "STOP-2"): [400], ("STOP-1", "STOP-2"): [90]}

    async def calculate_route(req, now=None):
        ids = tuple(p.point_id for p in (req.origin, *req.waypoints, req.destination))
        if ids not in known:
            return await real(req, now)
        seconds = known[ids]
        out = RouteOut(status="OK", distance_meters=sum(seconds) * 10, duration_seconds=sum(seconds),
                       legs=[Leg(from_=a, to=b, distance_meters=s * 10, duration_seconds=s) for a, b, s in zip(ids, ids[1:], seconds)])
        return changes[ids](out) if ids in changes else out
    monkeypatch.setattr(nav, "calculate_route", calculate_route)
    return changes


WHOLE = ("PICKUP-1", "STOP-1", "STOP-2")


# ---- 정상


@pytest.mark.parametrize("is_together", [False, True])
def test_costs_follow_the_order_everyone_confirmed_again(api, driven, is_together):
    """순서를 뒤집고 전원이 다시 확인한 뒤 접수한 호출. 먼 곳에서 돌아오는 구간은 새로 출발한 150초가 아니라 이어 달린 180초다."""
    g = confirmed_group(api)
    rep, member = (p.participant for p in g.people)
    edit(api, g, g.plan, 1, g.people[::-1])
    for who in g.people:
        confirm(api, who, g.plan, 2)
    call_id = call(api, g, call_body(api, g))["call_id"]
    before, row = saved(api, g), api.sql("select c::text, k::text from calls c join call_conditions k using (call_id) where call_id = %s", call_id)
    driven.clear()
    supply = FakeSupply(is_together)
    found = read(api, call_id, supply)
    assert (found["outcome"], found["reason"], found["call_id"], found["pickup_point_id"]) == ("READY", None, call_id, "PICKUP-1")
    assert found["stops"] == [{"sequence": 1, "participant_ids": [member]}, {"sequence": 2, "participant_ids": [rep]}]
    assert table(found) == {("PICKUP-1", "STOP-1"): (1900, 285), ("PICKUP-1", "STOP-2"): (900, 135), ("STOP-1", "STOP-2"): (1200, 180)}
    assert (found["distance_m"], found["duration_seconds"], found["detour_seconds"]) == (3100, 465, {member: 0, rep: 330})
    [(version, generation, limit_at)] = api.sql("select version, dispatch_generation, wait_limit_at from calls where call_id = %s", call_id)
    assert (found["call_version"], found["dispatch_generation"], found["wait_limit_at"], found["route_version"]) == (version, generation, limit_at, 2)
    assert (found["taxi_type"], found["detour_limit_seconds"], found["route_cost_version"]) == ("MEDIUM", 600, "cost-1")
    # 전체는 한 번, 모두 같은 스냅샷과 출발 시각으로 묻고, 정차 사이를 따로 출발시키지 않는다
    assert sorted(ids for ids, *_ in driven) == [["PICKUP-1", "STOP-1"], ["PICKUP-1", "STOP-1", "STOP-2"], ["PICKUP-1", "STOP-2"]]
    assert len({id(now) for _, now, _ in driven}) == 1 and {when for *_, when in driven} == {found["depart_at"]}
    assert is_unchanged(api, found) is True and is_unchanged(api, found) is True
    assert saved(api, g) == before
    assert api.sql("select c::text, k::text from calls c join call_conditions k using (call_id) where call_id = %s", call_id) == row


def test_result_shows_no_member_or_dropoff_position(api):
    g = called(api)
    text = repr(read(api, g.call, FakeSupply()))
    assert not any(str(secret) in text for secret in (*(p.id for p in g.people), *(at(east, 0)[1] for east in (PICKUP, NEAR, FAR))))


def test_riders_who_share_a_dropoff(api):
    g = called(api, NEAR, FAR, FAR)
    found = read(api, g.call, FakeSupply())
    assert table(found) == {("PICKUP-1", "STOP-1"): (900, 135), ("PICKUP-1", "STOP-2"): (1900, 285), ("STOP-1", "STOP-2"): (1000, 150)}
    assert found["detour_seconds"] == dict.fromkeys((p.participant for p in g.people), 0)


def test_everyone_gets_off_together(api):
    g = called(api, NEAR, NEAR)
    found = read(api, g.call, FakeSupply())
    assert table(found) == {("PICKUP-1", "STOP-1"): (900, 135)}
    assert (found["duration_seconds"], found["detour_seconds"]) == (135, dict.fromkeys((p.participant for p in g.people), 0))


def test_continuous_leg_is_never_replaced_by_a_fresh_start(api, numbers):
    g = called(api)
    rep, member = (p.participant for p in g.people)
    found = read(api, g.call, FakeSupply())
    assert {pair: seconds for pair, (_, seconds) in table(found).items()} == {
        ("PICKUP-1", "STOP-1"): 360, ("PICKUP-1", "STOP-2"): 400, ("STOP-1", "STOP-2"): 117}
    assert (found["duration_seconds"], found["detour_seconds"]) == (477, {rep: 0, member: 77})


def test_hands_over_what_the_supply_gave_for_each_direction(api, numbers):
    """방향마다의 버전과 기한은 받은 그대로 넘기고, 전체 기한은 가장 이른 것이다. 받은 것을 나중에 고쳐도 결과는 그대로다."""
    def change(answers):
        first, *rest = answers
        return [*rest, {**first, "valid_until": first["valid_until"] - timedelta(seconds=10), "extra": "x"}]
    supply = FakeSupply(change=change)
    found = read(api, called(api).call, supply)
    kept = [{k: v for k, v in answer.items() if k != "extra"} for answer in supply.given]
    assert found["route_legs"] == kept and len(kept) == 3
    assert {tuple(leg) for leg in found["route_legs"]} == {
        ("from", "to", "status", "distance_m", "duration_seconds", "route_cost_version", "valid_until")}
    assert {(leg["from"], leg["to"]): (leg["distance_m"], leg["duration_seconds"]) for leg in found["route_legs"]} == table(found)
    assert found["valid_until"] == kept[-1]["valid_until"] < kept[0]["valid_until"]
    supply.given[0]["duration_seconds"] = 1
    assert found["route_legs"] == kept and is_unchanged(api, found) is True


# ---- 계산 실패와 길 없음


def changed(**values):
    return lambda out: out.model_copy(update=values)


@pytest.mark.parametrize("ids, change", [
    (WHOLE, lambda out: RouteOut(status="TIMEOUT")), (WHOLE, lambda out: RouteOut(status="ERROR")),
    (WHOLE, lambda out: changed(legs=out.legs[:1])(out)), (WHOLE, lambda out: changed(legs=out.legs[::-1])(out)),
    (WHOLE, changed(duration_seconds=450)), (WHOLE, changed(distance_meters=None)),
    (WHOLE, lambda out: changed(legs=[out.legs[0], out.legs[1].model_copy(update={"duration_seconds": 117.0})])(out)),
    (WHOLE[:2], lambda out: RouteOut(status="TIMEOUT")), (WHOLE[:2], lambda out: RouteOut(status="NO_ROUTE")),
    (WHOLE[:2], lambda out: changed(duration_seconds=361, legs=[out.legs[0].model_copy(update={"duration_seconds": 361})])(out)),
    (("PICKUP-1", "STOP-2"), lambda out: RouteOut(status="ERROR")), (("PICKUP-1", "STOP-2"), lambda out: RouteOut(status="NO_ROUTE"))])
def test_holds_when_the_route_is_unknown_or_does_not_add_up(api, numbers, ids, change):
    """직행만 길이 없다는 답은 이어 달린 경로와 모순이라 길 없음으로 보지 않는다."""
    g = usable(api)
    numbers[ids] = change
    assert held(read(api, g.call, FakeSupply())) == ("HELD", "COSTS_UNAVAILABLE")


@pytest.mark.parametrize("case", ["ANSWERED", "REPLACED", "FAILED"])
def test_no_route_is_only_an_observation_of_the_whole_route(api, numbers, case):
    """전체에 길이 없다는 것만 봤고 버전과 기한이 없어 확정하지 않는다. 교통이 바뀌거나 공급이 실패해도 같고, 방향의 답으로도 주지 않는다."""
    g, one = usable(api), snapshot()
    numbers[WHOLE] = lambda out: RouteOut(status="NO_ROUTE")
    supply = FakeSupply(snapshots=[one, one, snapshot()] if case == "REPLACED" else None, during=fail if case == "FAILED" else lambda: None)
    found = read(api, g.call, supply)
    assert held(found) == ("HELD", "CONTINUOUS_NO_ROUTE")
    assert list(supply.statuses.values()) == ["ERROR"] * 3
    assert is_unchanged(api, found) is False


def test_a_failed_supply_is_not_a_missing_route(api):
    """길이 있거나 아직 달려 보지 않았으면 공급 실패일 뿐이다."""
    g, driven_first, never_driven = usable(api), FakeSupply(during=fail), FakeSupply(ask=lambda queries: fail())
    for supply in (driven_first, never_driven):
        assert held(read(api, g.call, supply)) == ("HELD", "COSTS_UNAVAILABLE")
    assert list(driven_first.statuses.values()) == ["OK"] * 3 and never_driven.statuses == {}


def test_no_route_of_a_changed_call_is_held(api, numbers):
    g = usable(api)
    numbers[WHOLE] = lambda out: RouteOut(status="NO_ROUTE")
    supply = FakeSupply(during=lambda: api.sql("update calls set version = version + 1 where call_id = %s", g.call))
    assert held(read(api, g.call, supply)) == ("HELD", "NOT_CURRENT")


# ---- #400의 답


def with_first(**values):
    return lambda answers: [{**answers[0], **values}, *answers[1:]]


def without(key):
    return lambda answers: [{k: v for k, v in answers[0].items() if k != key}, *answers[1:]]


@pytest.mark.parametrize("change", [
    lambda answers: None, lambda answers: {}, lambda answers: [], lambda answers: [None, *answers[1:]], lambda answers: ["from", *answers[1:]],
    *map(without, ("from", "to", "status", "distance_m", "duration_seconds", "route_cost_version", "valid_until")),
    with_first(**{"from": ["PICKUP-1"]}), with_first(to=None), with_first(status=None), with_first(route_cost_version=""),
    with_first(valid_until=None), with_first(valid_until="2099-01-01T00:00:00+00:00"), with_first(valid_until=datetime(2099, 1, 1)),
    lambda answers: answers[:-1], lambda answers: [*answers, answers[0]], lambda answers: [*answers[:-1], answers[0]],
    lambda answers: [{**a, "from": a["to"], "to": a["from"]} for a in answers],
    with_first(route_cost_version="cost-0"), with_first(route_cost_version=None), with_first(valid_until=datetime(2020, 1, 1, tzinfo=timezone.utc)),
    with_first(duration_seconds=361), with_first(duration_seconds=360.0), with_first(distance_m=None), with_first(status="NO_ROUTE"),
    lambda answers: [*answers[:-1], {**answers[-1], "duration_seconds": 90}]])
def test_holds_when_the_answers_differ_from_the_calculation(api, numbers, change):
    assert held(read(api, usable(api).call, FakeSupply(change=change))) == ("HELD", "COSTS_UNAVAILABLE")


@pytest.mark.parametrize("change, status", [
    ({}, "OK"), ({"to": "STOP-2"}, "ERROR"), ({"from": "STOP-1"}, "ERROR"), ({"to": "OTHER"}, "ERROR"), ({"from": "STOP-1", "to": "PICKUP-1"}, "ERROR")])
def test_a_direction_is_known_by_its_ids_and_not_only_its_position(api, change, status):
    """좌표는 승차 → 첫 하차 그대로 두고 ID만 바꿔 묻는다. 하나만 물었으므로 결과는 언제나 보류다."""
    supply = FakeSupply(ask=lambda queries: [{**queries[0], **change}])
    assert held(read(api, usable(api).call, supply)) == ("HELD", "COSTS_UNAVAILABLE")
    assert list(supply.statuses.values()) == [status]


def test_holds_when_the_snapshot_is_missing_or_replaced(api):
    g, one = usable(api), snapshot()
    for snapshots in ([None] * 3, [one, one, snapshot()]):
        assert held(read(api, g.call, FakeSupply(snapshots=snapshots))) == ("HELD", "COSTS_UNAVAILABLE")


def test_one_pickup_point_does_not_affect_another(api):
    g = called(api)
    good, bad = FakeSupply(), FakeSupply(change=lambda answers: answers[:-1])
    found = [read(api, g.call, supply, pickup(east, name)) for supply, east, name in ((bad, 100, "PICKUP-1"), (good, 200, "PICKUP-2"))]
    assert [(f["outcome"], f["pickup_point_id"]) for f in found] == [("HELD", "PICKUP-1"), ("READY", "PICKUP-2")]
    assert table(found[1])["PICKUP-2", "STOP-1"] == (800, 120)


# ---- 호출과 조건


@pytest.mark.parametrize("change, reason", [
    ("update calls set status = 'CANCELED' where call_id = %s", "NOT_REQUESTED"),
    ("update calls set wait_limit_at = clock_timestamp() where call_id = %s", "WAIT_EXPIRED"),
    ("update calls set wait_limit_at = null where call_id = %s", "DATA_MISSING"),
    ("update call_conditions set detour_limit = null where call_id = %s", "DATA_MISSING"),
    ("update call_conditions set detour_limit = 3 where call_id = %s", "CONDITION_MISMATCH"),
    ("update call_conditions set taxi_type = 'DELUXE' where call_id = %s", "CONDITION_MISMATCH")])
def test_holds_a_call_that_cannot_be_used_without_calculating(api, driven, change, reason):
    g, supply = called(api), FakeSupply()
    api.sql(change, g.call)
    driven.clear()
    assert held(read(api, g.call, supply)) == ("HELD", reason)
    assert (supply.made, driven) == (0, [])


def test_holds_an_unknown_call_and_a_pickup_at_a_dropoff(api):
    assert held(read(api, "call_none", FakeSupply())) == ("HELD", "DATA_MISSING")
    assert held(read(api, called(api).call, FakeSupply(), pickup(NEAR))) == ("HELD", "PICKUP_CONFLICT")


@pytest.mark.parametrize("name, reason", [("", "DATA_MISSING"), (" ", "DATA_MISSING"), (None, "DATA_MISSING"), ("STOP-1", "PICKUP_CONFLICT")])
def test_holds_a_pickup_whose_id_cannot_name_a_direction(api, name, reason):
    """스키마가 막더라도 검증 없이 만든 값이 올 수 있어 여기서도 본다."""
    g, supply = usable(api), FakeSupply()
    assert held(read(api, g.call, supply, pickup().model_copy(update={"pickup_point_id": name}))) == ("HELD", reason)
    assert supply.made == 0


CHANGES = [
    "update calls set version = version + 1 where call_id = %s", "update calls set dispatch_generation = dispatch_generation + 1 where call_id = %s",
    "update calls set status = 'CANCELED' where call_id = %s", "update calls set wait_limit_at = clock_timestamp() where call_id = %s",
    "update call_conditions set detour_limit = 3 where call_id = %s",
    "update party_members set confirmed_route_version = null where party_id = (select party_id from calls where call_id = %s)"]


@pytest.mark.parametrize("change", CHANGES)
def test_holds_when_the_call_changes_while_calculating(api, change):
    g = called(api)
    assert held(read(api, g.call, FakeSupply(during=lambda: api.sql(change, g.call)))) == ("HELD", "NOT_CURRENT")


@pytest.mark.parametrize("change", CHANGES)
def test_cannot_be_reused_after_the_call_changes(api, change):
    g = called(api)
    found = read(api, g.call, FakeSupply())
    assert is_unchanged(api, found) is True
    api.sql(change, g.call)
    assert is_unchanged(api, found) is False


def test_cannot_be_reused_after_the_costs_change(api):
    g, replaced, expired = called(api), FakeSupply(), FakeSupply()
    by_version, by_time = read(api, g.call, replaced), read(api, g.call, expired)
    assert (is_unchanged(api, by_version), is_unchanged(api, by_time)) == (True, True)
    replaced.version, expired.later = "cost-2", timedelta(seconds=61)
    assert (is_unchanged(api, by_version), is_unchanged(api, by_time)) == (False, False)


@pytest.mark.parametrize("change", [
    lambda found: found["route_costs"][0].update(duration_seconds=1), lambda found: found["stops"].reverse(),
    lambda found: found.update(pickup_point_id="PICKUP-2"), lambda found: found.update(valid_until=found["valid_until"] + timedelta(hours=1)),
    lambda found: found["detour_seconds"].clear(), lambda found: found.update(extra=object()),
    lambda found: found["route_legs"].pop(), lambda found: found["route_legs"][0].update(route_cost_version="cost-2"),
    lambda found: found["route_legs"][0].update(valid_until=found["valid_until"] + timedelta(hours=1)),
    lambda found: found["route_legs"][0].update(valid_until=found["valid_until"].isoformat()),
    lambda found: found["route_legs"][0].update(duration_seconds=float(found["route_legs"][0]["duration_seconds"])),
    lambda found: found.update(valid_until=found["valid_until"].isoformat()), lambda found: found.update(depart_at=found["depart_at"].isoformat())])
def test_cannot_be_reused_after_the_result_is_edited(api, change):
    found = read(api, called(api).call, FakeSupply())
    assert is_unchanged(api, found) is True
    change(found)
    assert party_route_costs._seal(found) != found["basis"].body
    assert is_unchanged(api, found) is False


LIMITS = [("valid_until", timedelta(seconds=-30)), ("wait_limit_at", timedelta(days=1))]  # 먼저 닿는 기한과, 그렇게 만들려고 비용 기한에 더하는 시간


@pytest.fixture
def watch(monkeypatch):
    stopwatch = Stopwatch()
    monkeypatch.setattr(party_route_costs, "time", stopwatch)
    return stopwatch


@pytest.fixture
def db_at(monkeypatch):
    """조건과 함께 읽는 DB 시각을 정한다."""
    terms = party_route_costs.TERMS
    assert terms.count("clock_timestamp()") == 1
    return lambda now: monkeypatch.setattr(party_route_costs, "TERMS", terms.replace("clock_timestamp()", f"'{now.isoformat()}'::timestamptz"))


@pytest.mark.parametrize("limit, longer", LIMITS)
def test_cannot_be_reused_once_the_database_reaches_a_limit(api, watch, db_at, limit, longer):
    """비용 쪽 시계가 뒤처져 아직 쓸 수 있다고 해도 DB 시각이 기한이나 마감에 닿으면 끝이다. 경과시계는 멈춰 두어 1μs 전이 흔들리지 않는다."""
    supply = FakeSupply(change=lambda answers: [{**a, "valid_until": a["valid_until"] + longer} for a in answers])
    found = read(api, called(api).call, supply)
    other = {"valid_until": "wait_limit_at", "wait_limit_at": "valid_until"}[limit]
    assert found[limit] < found[other]

    def reuse_at(now):
        db_at(now)
        return is_unchanged(api, found)
    assert reuse_at(found[limit] - timedelta(microseconds=1)) is True
    assert as_dispatch(api, lambda conn: supply.is_current(found["route_cost_version"], found["valid_until"])) is True
    assert reuse_at(found[limit]) is False


@pytest.mark.parametrize("took, is_usable", [(0, True), (49_999, True), (50_000, False), (100_000, False)])
@pytest.mark.parametrize("is_first", [True, False])
@pytest.mark.parametrize("limit, longer", LIMITS)
def test_the_last_version_check_may_not_run_into_a_limit(api, watch, db_at, limit, longer, is_first, took, is_usable):
    """DB로는 기한 50ms 전이고 비용 쪽 시계는 그보다 1초 뒤처졌다. 버전을 묻는 데 걸린 took(μs)을 더해 기한에 닿으면 처음이든 다시 쓰든 끝이다."""
    def approach(valid_until):
        ends = {"valid_until": valid_until, "wait_limit_at": supply.wait_limit_at}
        assert min(ends, key=ends.get) == limit
        now = ends[limit] - timedelta(milliseconds=50)
        db_at(now)
        watch.spend((now - timedelta(seconds=1) - supply.asked_at).total_seconds())
        supply.looking, supply.is_same = lambda: watch.spend(took / 1_000_000), None

    def change(answers):
        answers = [{**a, "valid_until": a["valid_until"] + longer} for a in answers]
        if is_first:
            approach(answers[0]["valid_until"])
        return answers
    supply = FakeSupply(change=change)
    found = read(api, called(api).call, supply)
    if is_first:
        assert (found["outcome"], found["reason"]) == (("READY", None) if is_usable else ("HELD", "NOT_CURRENT"))
    else:
        assert found["outcome"] == "READY"
        approach(found["valid_until"])
        assert is_unchanged(api, found) is is_usable
    assert supply.is_same is True  # 비용 쪽은 언제나 쓸 수 있다고 답했다


@pytest.mark.parametrize("limit, longer", LIMITS)
def test_time_spent_after_the_database_answers_counts_too(api, monkeypatch, watch, db_at, limit, longer):
    """DB 시각을 읽은 뒤 그 답을 받기까지 걸린 시간도 더한다. 이미 기한에 닿았으면 버전은 묻지 않는다."""
    supply = FakeSupply(change=lambda answers: [{**a, "valid_until": a["valid_until"] + longer} for a in answers])
    found, real = read(api, called(api).call, supply), party_route_costs._same_call_at

    async def same_call_at(*args):
        now = await real(*args)
        watch.spend(0.05)
        return now
    monkeypatch.setattr(party_route_costs, "_same_call_at", same_call_at)
    for left, is_usable in ((50_001, True), (50_000, False)):
        db_at(found[limit] - timedelta(microseconds=left))
        supply.is_same = None
        assert is_unchanged(api, found) is is_usable
        assert supply.is_same is (True if is_usable else None)


def test_cost_clock_outlives_the_connection_and_never_trails_the_database(api):
    supply = FakeSupply()
    assert read(api, called(api).call, supply)["outcome"] == "READY"
    [(now,)] = api.sql("select clock_timestamp()")
    assert as_dispatch(api, lambda conn: supply.clock()) >= now


# ---- 읽는 시점


def test_conditions_come_from_the_same_moment_as_the_route(api, monkeypatch):
    """경로와 조건을 읽는 사이에 바뀐 한도는 보이지 않아야 한다. 보였다면 CONDITION_MISMATCH다. 바뀐 것은 마지막 대조에서 걸린다."""
    g, real, supply = called(api), party_inputs.read_for_call, FakeSupply()

    async def read_for_call(conn, call_id):
        found = await real(conn, call_id)
        api.sql("update call_conditions set detour_limit = 3 where call_id = %s", g.call)
        return found
    monkeypatch.setattr(party_inputs, "read_for_call", read_for_call)
    assert held(read(api, g.call, supply)) == ("HELD", "NOT_CURRENT")
    assert supply.made == 1


def test_calculates_outside_a_transaction_and_refuses_an_open_one(api):
    g, seen = called(api), []

    async def work(conn):
        found = await party_route_costs.read(conn, g.call, pickup(), FakeSupply(during=lambda: seen.append(conn.info.transaction_status)))
        after = conn.info.transaction_status
        async with conn.transaction():
            for ask in (party_route_costs.read(conn, g.call, pickup(), FakeSupply()), party_route_costs.is_unchanged(conn, found)):
                with pytest.raises(ValueError):
                    await ask
        return found["outcome"], after
    assert as_dispatch(api, work) == ("READY", TransactionStatus.IDLE) and seen == [TransactionStatus.IDLE]
