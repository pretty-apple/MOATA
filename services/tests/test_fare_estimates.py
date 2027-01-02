import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_boarding import add, person
from test_dispatch_store import dsn, hold, pytestmark as needs_db, record, register, run, w  # noqa: F401

from core.http import ApiError
from dispatch import service
from fares import quotes
from fares.estimates import FareRule, Leg, Party, allocate, cancel_fee, leg_fares, meter_fare, pick_level, quote_alone, quote_pool, surcharge_percent
from fares.rules import Passenger, PoolParty, Segment, split_pool

RULE = importlib.import_module("migrations.versions.0015_seoul_fare").RULE
DAY = datetime(2026, 12, 24, 5, tzinfo=timezone.utc)
NIGHT = datetime(2026, 12, 24, 14, 30, tzinfo=timezone.utc)


def rule(**pool):
    return FareRule.model_validate({**RULE, "pool": {**RULE["pool"], **pool}})


def korea(clock):
    return datetime.fromisoformat(f"2026-12-24T{clock}+09:00")


def party(name, meters, seconds, people=1, agreed_cap=None, **pool):
    riders = [f"{name}{i}" for i in range(people)]
    return Party(name, rule(**pool), [Leg(meters, seconds, tuple(riders))], riders, agreed_cap)


def pooled(level=0, agreed_cap=None, meters=7000, **pool):
    parties = [party("A", 8000, 1152, agreed_cap=agreed_cap, **pool), party("B", 14000, 2016, people=2, **pool)]
    legs = [Leg(8000, 1152, ("A0", "B0", "B1")), Leg(meters, meters * 1008 // 7000, ("B0", "B1"))]
    return quote_pool(parties, "MEDIUM", legs, NIGHT, parties[0].rule.pool.levels[level])


@pytest.mark.parametrize("taxi_type, meters, seconds, at, won", [
    ("MEDIUM", 0, 0, DAY, 4800), ("MEDIUM", 1600, 0, DAY, 4800), ("MEDIUM", 1730, 0, DAY, 4800), ("MEDIUM", 1731, 0, DAY, 4900),
    ("MEDIUM", 1600, 119, DAY, 4800), ("MEDIUM", 1600, 120, DAY, 4900), ("MEDIUM", 8000, 1152, NIGHT, 14800),
    ("DELUXE", 3000, 0, DAY, 7000), ("DELUXE", 3151, 0, DAY, 7200)])
def test_meter_fare(taxi_type, meters, seconds, at, won):
    assert meter_fare(rule().meters[taxi_type], meters, seconds, at) == won


@pytest.mark.parametrize("clock, won", [("21:59:59", 4800), ("22:00:00", 5800), ("22:59:59", 5800), ("23:00:00", 6700), ("00:00:00", 6700),
                                        ("01:59:59", 6700), ("02:00:00", 5800), ("03:59:59", 5800), ("04:00:00", 4800)])
def test_night_surcharge(clock, won):
    assert meter_fare(rule().meters["MEDIUM"], 1000, 0, korea(clock)) == won


@pytest.mark.parametrize("total, weights, shares", [(10, [1, 1, 1], [4, 3, 3]), (0, [1, 2], [0, 0]), (7, [0, 1, 1], [0, 4, 3]), (100, [1, 3], [25, 75])])
def test_leftover_won_goes_in_order(total, weights, shares):
    assert allocate(total, weights) == shares


@pytest.mark.parametrize("clock", ["21:00:00", "22:30:00", "23:12:00"])
@pytest.mark.parametrize("agreed_cap", [None, 7000])
def test_settlement_matches_the_quote(clock, agreed_cap):
    """미터가 예상과 같으면 정산이 제안에서 본 1인 금액과 1원도 다르지 않다."""
    parties = [party("A", 5372, 535, agreed_cap=agreed_cap), party("B", 11500, 1119, people=2)]
    legs = [Leg(5372, 535, ("A0", "B0", "B1")), Leg(6275, 599, ("B0", "B1"))]
    found = 0
    for level in parties[0].rule.pool.levels:
        quote = quote_pool(parties, "MEDIUM", legs, korea(clock), level)
        if quote is None:
            continue
        found += 1
        segments = [Segment(str(i), i, i + 1, won, len(leg.on_board)) for i, (won, leg) in enumerate(zip(quote["leg_fares_krw"], legs))]
        riders = [Passenger("A0", "A", 0, 1), Passenger("B0", "B", 0, 2), Passenger("B1", "B", 0, 2)]
        seen = [{s["participant_id"]: s["estimate_krw"] for s in p["shares"]} for p in quote["parties"]]
        pool = [PoolParty(p["solo_estimate_krw"], p["offered_cap_krw"], people) for p, people in zip(quote["parties"], seen)]
        assert split_pool(segments, riders, quote["pool_fee_krw"], pool)[2] == seen[0] | seen[1]
    assert found


def test_both_sides_gain():
    quote = pooled()
    assert [p["solo_estimate_krw"] for p in quote["parties"]] == [14800, 22300]
    assert quote["estimated_income_krw"] == quote["metered_krw"] + quote["pool_fee_krw"] == sum(p["pooled_estimate_krw"] for p in quote["parties"])
    assert sum(quote["leg_fares_krw"]) == quote["metered_krw"] < quote["estimated_income_krw"] > 22300
    for p in quote["parties"]:
        assert p["pooled_estimate_krw"] <= p["offered_cap_krw"] <= p["solo_estimate_krw"] * 0.9
        assert p["saving_krw"] == p["solo_estimate_krw"] - p["pooled_estimate_krw"]
        assert sum(s["estimate_krw"] for s in p["shares"]) == p["pooled_estimate_krw"]


def quoted_at(clock):
    """한 명인 첫 팀을 먼저 내려 주고 두 명인 둘째 팀이 더 간다."""
    parties = [party("A", 5372, 535), party("B", 11500, 1119, people=2)]
    legs = [Leg(5372, 535, ("A0", "B0", "B1")), Leg(6275, 599, ("B0", "B1"))]
    return quote_pool(parties, "MEDIUM", legs, korea(clock), parties[0].rule.pool.levels[2])


@pytest.mark.parametrize("clock, income, paid", [
    ("21:00:00", 18536, [7049, 11487]), ("22:30:00", 22197, [8444, 13753]), ("23:12:00", 25859, [9806, 16053]), ("02:30:00", 22197, [8444, 13753])])
def test_pool_is_offered_at_night_too(clock, income, paid):
    quote = quoted_at(clock)
    assert quote["estimated_income_krw"] == income
    assert [p["pooled_estimate_krw"] for p in quote["parties"]] == paid
    assert all(p["pooled_estimate_krw"] <= p["solo_estimate_krw"] * 0.9 for p in quote["parties"])


@pytest.mark.parametrize("taxi_type, clock, percent", [
    ("MEDIUM", "21:59:59", 0), ("MEDIUM", "22:00:00", 20), ("MEDIUM", "22:59:59", 20), ("MEDIUM", "23:00:00", 40), ("MEDIUM", "01:59:59", 40),
    ("MEDIUM", "02:00:00", 20), ("MEDIUM", "03:59:59", 20), ("MEDIUM", "04:00:00", 0),
    ("DELUXE", "21:59:59", 0), ("DELUXE", "23:30:00", 20), ("DELUXE", "04:00:00", 0)])
def test_fee_cap_rises_with_the_night_surcharge(taxi_type, clock, percent):
    # 두 팀이 같은 곳에 가면 많이 아껴서 호출료가 늘 상한에 걸린다
    level = {"waiting_per_taxi": 0, "driver_percent": 60, "idle_seconds": 180, "extra_seconds": 0}
    parties = [party(name, 11500, 1119, fee_cap_krw=1000, levels=[level]) for name in "AB"]
    quote = quote_pool(parties, taxi_type, [Leg(11500, 1119, ("A0", "B0"))], korea(clock), parties[0].rule.pool.levels[0])
    assert surcharge_percent(rule().meters[taxi_type], korea(clock)) == percent
    assert quote["pool_fee_krw"] == 2 * (1000 + percent * 10)


def test_driver_gets_more_when_taxis_are_short():
    calm, crowded = pooled(0), pooled(2, fee_cap_krw=None)
    assert (calm["driver_percent"], crowded["driver_percent"]) == (30, 60)
    assert calm["pool_fee_krw"] < crowded["pool_fee_krw"]
    limited = pooled(2, fee_cap_krw=3000)
    assert limited["pool_fee_krw"] < crowded["pool_fee_krw"]
    assert max(limited["pool_fee_krw"] * p["solo_estimate_krw"] / 37100 for p in limited["parties"]) <= 4200  # 23:30은 할증 40%


@pytest.mark.parametrize("changes", [{"meters": 30000}, {"min_discount_percent": 40}, {"min_driver_gain_percent": 200}, {"fee_cap_krw": 0}])
def test_ride_that_does_not_pay_off_is_not_offered(changes):
    assert pooled(**changes) is None


def test_parties_under_different_fares_do_not_ride_together():
    parties = [party("A", 8000, 1152), party("B", 14000, 2016)]
    legs = [Leg(8000, 1152, ("A0", "B0")), Leg(7000, 1008, ("B0",))]
    raised = FareRule.model_validate({**RULE, "meters": {**RULE["meters"], "MEDIUM": {**RULE["meters"]["MEDIUM"], "base_krw": 5800}}})
    level = parties[0].rule.pool.levels[0]
    assert quote_pool(parties, "MEDIUM", legs, NIGHT, level)
    for changed in ([parties[0]._replace(rule=raised), parties[1]], [parties[0], parties[1]._replace(rule=raised)]):
        assert quote_pool(changed, "MEDIUM", legs, NIGHT, level) is None


def test_agreed_cap_never_rises():
    before, after = pooled(), pooled(agreed_cap=9000)
    assert after["parties"][0]["offered_cap_krw"] == after["parties"][0]["pooled_estimate_krw"] == 9000
    assert after["estimated_income_krw"] == before["estimated_income_krw"]


@pytest.mark.parametrize("waiting, taxis, percent", [(0, 5, 30), (4, 5, 30), (5, 5, 45), (9, 5, 45), (10, 5, 60), (1, 0, 60)])
def test_level_follows_waiting_per_taxi(waiting, taxis, percent):
    assert pick_level(rule().pool, waiting, taxis).driver_percent == percent


def test_party_riding_alone_splits_each_leg():
    legs = [Leg(5000, 600, ("P0", "P1")), Leg(5000, 600, ("P1",))]
    alone = Party("A", rule(), legs, ["P0", "P1"], None)
    quote, fares = quote_alone(alone, "MEDIUM", DAY), leg_fares(alone.rule.meters["MEDIUM"], legs, DAY)
    fare = quote["parties"][0]
    assert (quote["leg_fares_krw"], quote["pool_fee_krw"], fare["saving_krw"]) == (fares, 0, 0)
    assert [s["estimate_krw"] for s in fare["shares"]] == [fares[0] // 2, fares[0] // 2 + fares[1]]


@pytest.mark.parametrize("mode, taxi_type, is_reserved, is_assigned, is_by_customer, won", [
    ("SOLO", "MEDIUM", True, True, True, 2000), ("SOLO", "DELUXE", False, True, True, 2000), ("SOLO", "MEDIUM", False, True, True, 0),
    ("SOLO", "DELUXE", True, False, True, 0), ("SOLO", "DELUXE", True, True, False, 0), ("EXTERNAL_POOL", "MEDIUM", True, True, True, 0)])
def test_cancel_fee(mode, taxi_type, is_reserved, is_assigned, is_by_customer, won):
    assert cancel_fee(rule(), mode, taxi_type, is_reserved=is_reserved, is_assigned=is_assigned, is_by_customer=is_by_customer) == won


def test_polyline_matches_the_published_example():
    assert quotes.encode_polyline([(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]) == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"


@pytest.fixture
def priced(w):  # noqa: F811
    w.sql("update fare_policies set fare_rule = %s where policy_id = 'FARE-12'", Jsonb(RULE))
    register(w)
    record(w)
    return w


def ask(w, candidate_id="K7", alone=None):  # noqa: F811
    async def go(c):
        asked = await service.request_quote(c, w.j["request"]["job_id"], candidate_id, alone)
        return asked["data"], await quotes.make_quote(c, asked["data"]["basis"])
    return run(w, go)


@needs_db
def test_dispatch_holds_with_our_quote(priced, monkeypatch):
    asked, quote = ask(priced)
    assert (quote["metered_krw"], quote["pool_fee_krw"], quote["driver_percent"]) == (13300, 6900, 60)
    assert [(p["solo_estimate_krw"], p["pooled_estimate_krw"], p["offered_cap_krw"]) for p in quote["parties"]] == [(12100, 9856, 10656), (12700, 10344, 11144)]
    assert quote["valid_until"] == priced.z("13:07:02")
    priced.j["quote"] = quote
    assert run(priced, lambda c: service.record_quote(c, asked["quote_request_id"], quote))["outcome"] == "APPLIED"
    assert hold(priced, quote=quote, is_asked=False)["outcome"] == "APPLIED"

    monkeypatch.setattr(quotes, "db", SimpleNamespace(connection=lambda: Connection(priced.dsn)))
    seen = {p: run(priced, lambda c, p=p: quotes.read_proposal_fares(f"M-{p}", priced.pid())) for p in ("P1", "P2", "P3")}
    version, = priced.sql("select version from proposals where proposal_id = %s", priced.pid())[0]
    first, second = (p["call_id"] for p in quote["parties"])
    assert {p: (x["proposal_id"], x["version"], x["call_id"], x["quote_id"]) for p, x in seen.items()} == {
        p: (priced.pid(), version, call_id, quote["quote_id"]) for p, call_id in (("P1", first), ("P2", first), ("P3", second))}
    assert seen["P1"]["my_fare_estimate_krw"] + seen["P2"]["my_fare_estimate_krw"] == seen["P1"]["party_fare_estimate_krw"] == 9856
    assert seen["P1"]["my_fare_estimate_krw"] < seen["P2"]["my_fare_estimate_krw"]
    assert [[s["sequence"] for s in x["segments"]] for x in seen.values()] == [[1], [1, 2], [1, 2, 3]]
    assert [s["rider_count"] for s in seen["P3"]["segments"]] == [3, 2, 1]
    for x in seen.values():
        assert sum(s["my_amount_krw"] for s in x["segments"]) == x["my_fare_estimate_krw"]
    priced.person("P1-new", "PA-1", 5)
    for member, proposal, error in (("M-P1-new", priced.pid(), "NOT_PROPOSAL_MEMBER"), ("M-other", priced.pid(), "NOT_PROPOSAL_MEMBER"), ("M-P1", "prop_none", "PROPOSAL_NOT_FOUND")):
        with pytest.raises(ApiError, match=error):
            run(priced, lambda c, m=member, p=proposal: quotes.read_proposal_fares(m, p))


class Connection:
    def __init__(self, dsn):  # noqa: F811
        self.dsn = dsn

    async def __aenter__(self):
        self.conn = await psycopg.AsyncConnection.connect(self.dsn)
        return self.conn

    async def __aexit__(self, *_):
        await self.conn.close()


@needs_db
def test_more_taxis_lower_the_driver_share(priced):
    for i in range(2, 4):
        priced.driver(f"V{i}", zone="B", phase="WAITING", arrived="13:00:00")
    assert ask(priced)[1]["driver_percent"] == 30
    priced.sql("update drivers set is_pool_dispatch_enabled = false where driver_id <> 'D-V1'")
    assert ask(priced)[1]["driver_percent"] == 60


@needs_db
def test_service_pays_what_the_agreed_cap_leaves(priced):
    priced.sql("update calls set agreed_cap = 9000 where call_id = 'C-1042'")
    quote = ask(priced)[1]
    assert (quote["estimated_income_krw"], quote["subsidy_krw"]) == (20200, 856)


@needs_db
@pytest.mark.parametrize("cancel_fee_krw, is_offered", [(2000, True), (3000, False)])
def test_other_policy_is_offered_only_with_the_same_fares(priced, cancel_fee_krw, is_offered):
    priced.sql("insert into fare_policies (policy_id, policy_name, version, region, valid_from, eligibility, fare_rule)"
               " values ('FARE-13', '서울 기본', 13, '서울', now(), '{}', %s)", Jsonb({**RULE, "cancel_fee_krw": cancel_fee_krw}))

    async def go(c):
        basis = (await service.request_quote(c, priced.j["request"]["job_id"], "K7", None))["data"]["basis"]
        basis["parties"]["C-1043"]["policy_id"] = "FARE-13"
        return await quotes.make_quote(c, basis)
    assert bool(run(priced, go)) == is_offered


@needs_db
def test_quote_needs_a_usable_policy(priced):
    priced.sql("update fare_policies set fare_rule = '{}'")
    with pytest.raises(ValueError):
        ask(priced)


@pytest.fixture
def road(monkeypatch):
    found = SimpleNamespace(status="OK", distance_meters=8000, duration_seconds=1152, polyline=[SimpleNamespace(lat=37.5154, lng=127.0731)], asked=[])

    async def calculate_route(req):
        found.asked.append(req)
        return found
    monkeypatch.setattr(quotes, "calculate_route", calculate_route)
    return found


WAY = {"origin_lat": 37.5154, "origin_lng": 127.0731, "dest_lat": 37.4952, "dest_lng": 127.1144}


def test_route_estimates(api, road):
    token = person(api, "customer").token
    data = api("GET", "/customer/route-estimates", token, params={**WAY, "via_lat": 37.5, "via_lng": 127.1, "passenger_count": 4})
    assert (data["distance_meters"], data["duration_seconds"], len(road.asked[0].waypoints)) == (8000, 1152, 1)
    at = datetime.fromisoformat(data["calculated_at"])
    assert [(o["mode"], o["taxi_type"], o["fare_estimate_krw"]) for o in data["options"]] == [
        ("SOLO", t, meter_fare(rule().meters[t], 8000, 1152, at)) for t in ("MEDIUM", "DELUXE")]


@pytest.mark.parametrize("changes, status, error", [
    ({"dest_lat": 37.5154, "dest_lng": 127.0731}, 422, "SAME_ORIGIN_DESTINATION"), ({"via_lat": 37.5}, 400, "INVALID_REQUEST"),
    ({"passenger_count": 5}, 400, "INVALID_REQUEST"), ({"origin_lat": "nan"}, 400, "INVALID_REQUEST"), ({"dest_lng": 181}, 400, "INVALID_REQUEST")])
def test_route_estimates_refuses(api, road, changes, status, error):
    api("GET", "/customer/route-estimates", person(api, "customer").token, status, error, params={**WAY, **changes})
    assert not road.asked


@pytest.fixture
def pool(api, road):
    token = person(api, "customer").token
    api.sql("delete from forecasts")

    def ask(status=200, error=None, **changes):
        return api("GET", "/customer/pool-estimates", token, status, error, params={**WAY, "passenger_count": 1, **changes})
    return ask


@pytest.mark.parametrize("size, modes", [(1, ["EXTERNAL_POOL"]), (2, ["EXTERNAL_POOL", "PARTY_ONLY"]), (3, ["PARTY_ONLY"]), (4, ["PARTY_ONLY"])])
def test_pool_estimates_per_person(pool, size, modes):
    data = pool(passenger_count=size)
    solo, options = data["solo_fare_estimate_krw"], {o["mode"]: o for o in data["options"]}
    assert (list(options), data["delay_notice"]) == (modes, None)
    for option in options.values():
        assert option["min_fare_estimate_krw"] + option["max_saving_krw"] == solo
        assert (option["duration_seconds"], option["wait_seconds"]) == (1152, None)
    if "PARTY_ONLY" in options:
        assert options["PARTY_ONLY"]["min_fare_estimate_krw"] == solo // size
    if "EXTERNAL_POOL" in options:
        assert solo // 2 // size < options["EXTERNAL_POOL"]["min_fare_estimate_krw"] <= solo * 9 // 10 // size


@pytest.mark.parametrize("changes, status, error", [
    ({"passenger_count": 5}, 422, "INVALID_PARTY_SIZE"), ({"taxi_type": "LARGE"}, 422, "INVALID_PARTY_SIZE"), ({"passenger_count": 0}, 400, "INVALID_REQUEST"),
    ({"taxi_type": "DELUXE"}, 400, "INVALID_REQUEST"), ({"dest_lat": 37.5154, "dest_lng": 127.0731}, 422, "SAME_ORIGIN_DESTINATION")])
def test_pool_estimates_refuses(pool, road, changes, status, error):
    pool(status, error, **changes)
    assert not road.asked


@pytest.fixture
def zone(api, pool):
    venue = add(api, "event_venues", name="잠실종합운동장")
    made = add(api, "zones", event_venue_id=venue, name="동문", location="SRID=4326;POINT(127.0731 37.6005)", status="OPEN")
    yield made
    api.sql("delete from forecasts where zone_id = %s", made)
    api.sql("delete from zones where zone_id = %s", made)


def predict(api, zone, minutes, wait, ago=0):
    add(api, "forecasts", zone_id=zone, as_of=datetime.now(timezone.utc) - timedelta(minutes=ago), horizon_min=minutes, model_ver="t", waiting_est=1,
        wait_min=wait, capacity_left_est=1)


def test_pool_estimates_warn_about_a_long_wait(api, pool, zone):
    predict(api, zone, 5, 20, ago=2)
    predict(api, zone, 5, 8, ago=1)
    predict(api, zone, 10, 12, ago=1)
    data = pool(passenger_count=2, origin_lat=37.6)
    assert {o["mode"]: o["wait_seconds"] for o in data["options"]} == {"EXTERNAL_POOL": None, "PARTY_ONLY": 480}
    assert (data["delay_notice"]["is_delayed"], data["delay_notice"]["wait_min_seconds"], data["delay_notice"]["wait_max_seconds"]) == (True, 480, 720)
    assert pool(origin_lat=37.61)["delay_notice"] is None


@pytest.mark.parametrize("minutes, wait, ago, seconds", [(5, 5, 1, 300), (5, 20, 6, None), (10, 4, 1, None)])
def test_pool_estimates_stay_quiet(api, pool, zone, minutes, wait, ago, seconds):
    predict(api, zone, minutes, wait, ago)
    data = pool(passenger_count=3, origin_lat=37.6)
    assert (data["options"][0]["wait_seconds"], data["delay_notice"]) == (seconds, None)


@pytest.mark.parametrize("found, status, error", [("NO_ROUTE", 422, "OUT_OF_SERVICE_AREA"), ("TIMEOUT", 503, "ROUTE_UNAVAILABLE"), ("ERROR", 503, "ROUTE_UNAVAILABLE")])
def test_route_not_found(api, road, found, status, error):
    road.status = found
    api("GET", "/customer/route-estimates", person(api, "customer").token, status, error, params=WAY)


def test_estimates_need_a_customer(api, road):
    for path in ("/customer/route-estimates", "/customer/pool-estimates", "/customer/dispatch-proposals/prop_1/fare-estimates"):
        api("GET", path, None, 401, "UNAUTHORIZED", params=WAY)
    api("GET", "/customer/dispatch-proposals/prop_1/fare-estimates", person(api, "customer").token, 404, "PROPOSAL_NOT_FOUND")
