"""배차 전 호출 방식 전환의 견적과 접수. 실제 Postgres, Redis, HTTP로 확인하고 길찾기만 대신한다.

제품은 배차(B)의 정리와 소비가 이어질 때까지 새 전환을 503으로 막는다. connected를 쓰는 시험만 그 자리를 A의 접수로 바꿔 A가 맡은 저장을 확인한다.
작업·점유 정리, 새 호출의 배차, 커밋 뒤 소비는 확인하지 않으므로 connected 시험의 통과가 전환 전체의 성공을 뜻하지 않는다.
"""
import asyncio
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb
from redis.exceptions import ConnectionError as RedisDown
from test_boarding import add, events, key, make_shift
from test_call_create import (  # noqa: F401
    HERE,
    THERE,
    VIA,
    as_dispatch,
    benefits,
    connect,
    current_policy,
    customer,
    drop_together,
    group,
    owe,
    person,
    point,
    policy,
    policy_of,
    post,
    together,
)
from test_fare_estimates import RULE

from core.http import ApiError
from fares.estimates import KOREA, FareRule, meter_fare
from navigation.schemas import Leg, RouteOut

FIELDS = {"target_mode", "route_plan_id", "route_version", "total_fare_estimate_krw", "my_fare_estimate_krw", "calculated_at", "quote_id", "expires_at"}
NEAR, FAR = (4000, 600), (6000, 900)  # (미터, 초)
DEARER = {**RULE, "meters": {**RULE["meters"], "MEDIUM": {**RULE["meters"]["MEDIUM"], "base_krw": 5800}}}
HELD_BY = ["활성 제안", "기사 요청", "회원 점유", "승차 칸 점유"]
numbers = count(730_000)  # 기사와 차량의 번호. test_boarding의 것을 함께 쓰면 밀려서 다른 시험과 겹친다


@pytest.fixture(autouse=True)
def road(monkeypatch):
    """구간마다의 거리와 시간은 시험이 정한다. asked에는 물어본 길이 남고, during은 길을 찾는 동안 일어난 일이다."""
    fake = SimpleNamespace(legs=[FAR, NEAR], status="OK", asked=[], during=lambda: None)

    async def calculate_route(q):
        fake.asked.append(q)
        fake.during()
        if fake.status != "OK":
            return RouteOut(status=fake.status)
        stops = [q.origin, *q.waypoints, q.destination]
        return RouteOut(status="OK", legs=[Leg(from_=a.point_id, to=b.point_id, distance_meters=meters, duration_seconds=seconds)
                                           for a, b, (meters, seconds) in zip(stops, stops[1:], fake.legs)])
    monkeypatch.setattr("navigation.service.calculate_route", calculate_route)
    return fake


@pytest.fixture
def connected(monkeypatch):
    from calls import conversion
    monkeypatch.setattr(conversion, "_apply", conversion._accept)


def searching(api, size=1, is_together=False, has_benefits=False):
    """상대를 찾는 중인 외부 동승. is_together면 모두 THERE에서 내리고, has_benefits면 대표가 쿠폰과 1000P를 잡아 둔다."""
    g = group(api, size)
    if is_together:
        drop_together(api, g)
        api.sql("update party_members set dropoff = %s where party_id = %s", point(THERE), g.id)
    g.call = post(api, g.rep, together(api, g, **(benefits(api, g.rep) if has_benefits else {})))["call_id"]
    g.mode = "SOLO" if size == 1 else "PARTY_ONLY"
    return g


def estimate(api, g, status=200, error=None, who=None, call=None, **query):
    return api("GET", f"/customer/calls/{call or g.call}/conversion-estimates", (who or g.rep).token, status, error, params={"target_mode": g.mode, **query})


def agree(quote, **changes):
    body = {"target_mode": quote["target_mode"], "route_plan_id": quote["route_plan_id"], "quote_id": quote["quote_id"],
            "confirmed_fare_estimate_krw": quote["total_fare_estimate_krw"], **changes}
    return {k: v for k, v in body.items() if v is not None}


def send(api, g, body, headers=None, who=None, call=None):
    return api.client.post(f"/api/v1/customer/calls/{call or g.call}/conversions", json=body,
                           headers={"Authorization": f"Bearer {(who or g.rep).token}", **(headers or key())})


def convert(api, g, body, status=201, error=None, headers=None, **kw):
    res = send(api, g, body, headers, **kw)
    assert (res.status_code, res.json()["error"]) == (status, error), res.json()
    return res.json()["data"]


def saved(api, g):
    """이 일행의 전환이 바꿀 수 있는 모든 줄."""
    members = [p.id for p in g.people]
    return [api.sql(query, value) for query, value in (
        ("select c::text from calls c where call_id = %s", g.call), ("select n::text from call_conditions n where call_id = %s", g.call),
        ("select p::text from parties p where party_id = %s", g.id), ("select r::text from route_plans r where party_id = %s", g.id),
        ("select e::text from call_events e where call_id = %s order by event_no", g.call),
        ("select count(*) from calls where parent_call_id = %s", g.call),
        ("select m::text from party_members m where member_id = any(%s) order by participant_id", members),
        ("select b::text from benefit_entries b where member_id = any(%s) order by entry_id", members),
        ("select i.key::text from idempotency_keys i where user_id = any(%s) order by 1", members))]


def refuse(api, g, body, status, error, **kw):
    before = saved(api, g)
    convert(api, g, body, status, error, **kw)
    assert saved(api, g) == before


def quote_of(redis_, quote):
    return json.loads(redis_.get(f"conversion-quote:{quote['quote_id']}"))


def fare(meters, seconds, rule=RULE):
    return meter_fare(FareRule.model_validate(rule).meters["MEDIUM"], meters, seconds, datetime.now(timezone.utc))


def end_in(api, g, seconds):
    """최초 마감이 seconds초 뒤가 되도록 접수 시각과 함께 옮긴다."""
    api.sql("update calls set requested_at = now() + make_interval(secs => %s) - interval '15 minutes', wait_limit_at = now() + make_interval(secs => %s)"
            " where call_id = %s", seconds, seconds, g.call)


def wait_for(api, waiters):
    """요청 waiters개가 모두 잠금을 기다릴 때까지."""
    until = time.monotonic() + 5
    while api.sql("select count(*) from pg_stat_activity where datname = current_database() and wait_event_type = 'Lock'")[0][0] < waiters:
        assert time.monotonic() < until, "잠금을 기다리지 않음"
        time.sleep(0.01)


def is_behind(api, other):
    """바로 other가 쥔 잠금을 기다리는 요청이 있는지."""
    return api.sql("select count(*) from pg_stat_activity where datname = current_database() and %s = any(pg_blocking_pids(pid))",
                   other.info.backend_pid)[0][0] > 0


def wait_behind(api, other):
    until = time.monotonic() + 3
    while not is_behind(api, other):
        assert time.monotonic() < until, "잠금을 기다리지 않음"
        time.sleep(0.01)


# --- 견적

def test_solo_estimate(api, road):
    g = searching(api)
    quote = estimate(api, g)
    assert set(quote) == FIELDS
    assert (quote["target_mode"], quote["route_plan_id"], quote["route_version"]) == ("SOLO", None, None)
    assert quote["total_fare_estimate_krw"] == quote["my_fare_estimate_krw"] == fare(*FAR)
    [asked] = road.asked
    assert ((asked.origin.lat, asked.origin.lng), asked.waypoints, (asked.destination.lat, asked.destination.lng)) == (
        (HERE["lat"], HERE["lng"]), [], (THERE["lat"], THERE["lng"]))


def test_party_estimate_follows_the_confirmed_stops(api, road):
    """동행자는 먼저 내린다. 대표는 함께 탄 구간의 절반과 혼자 탄 구간 전부를 낸다."""
    g = searching(api, 2)
    quote = estimate(api, g)
    total = fare(FAR[0] + NEAR[0], FAR[1] + NEAR[1])
    assert set(quote) == FIELDS and (quote["route_plan_id"], quote["route_version"]) == (g.route, 2)
    assert (quote["total_fare_estimate_krw"], quote["my_fare_estimate_krw"]) == (total, total - fare(*FAR) // 2)
    assert quote["my_fare_estimate_krw"] != total // 2
    [asked] = road.asked
    assert [(p.lat, p.lng) for p in (*asked.waypoints, asked.destination)] == [(VIA["lat"], VIA["lng"]), (THERE["lat"], THERE["lng"])]


def test_people_dropped_together_are_one_stop(api, road):
    quote = estimate(api, searching(api, 2, is_together=True))
    assert (quote["total_fare_estimate_krw"], quote["my_fare_estimate_krw"]) == (fare(*FAR), fare(*FAR) // 2)
    assert road.asked[0].waypoints == []


@pytest.mark.parametrize("size, is_together, stops", [(1, False, 1), (2, False, 2), (2, True, 1)], ids=["단독", "일행", "함께 내리는 일행"])
def test_issued_quote_is_the_answer_the_record_and_the_road(api, road, redis_, monkeypatch, size, is_together, stops):
    """안에서 쓰는 견적은 앱에 준 답과 Redis에 남긴 근거 그대로이고, 시간은 그 금액을 계산한 구간의 합이다. 길이 바뀌면 새 견적은 새 길을 따른다."""
    from calls import conversion
    g, issue, issued = searching(api, size, is_together), conversion._issue, []

    async def watch(*args):
        issued.append(await issue(*args))
        return issued[-1]
    monkeypatch.setattr(conversion, "_issue", watch)
    for legs in ([FAR, NEAR], [(5000, 750), (3000, 450)]):
        road.legs = legs
        quote = estimate(api, g)
        latest, driven = issued[-1], legs[:stops]
        assert set(quote) == FIELDS and latest.data == quote  # 시간은 앱에 주지 않는다
        assert latest.saved == quote_of(redis_, quote)
        assert latest.duration_seconds == sum(seconds for _, seconds in driven)
        assert quote["total_fare_estimate_krw"] == latest.saved["total"] == fare(sum(meters for meters, _ in driven), latest.duration_seconds)
    assert len(issued) == 2


def test_fare_is_for_the_time_the_party_is_ready(api, road):
    g = searching(api)
    [(ready_at,)] = api.sql("update call_conditions set ready_at = now() + interval '5 minutes' where call_id = %s returning ready_at", g.call)
    estimate(api, g)
    assert road.asked[0].depart_at == ready_at


def test_estimate_changes_nothing_and_waits_for_no_one(api):
    g = searching(api, 2, has_benefits=True)
    before = saved(api, g)
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute("select 1 from calls join parties using (party_id) where call_id = %s for update", (g.call,))
        other.execute("select pg_advisory_xact_lock(2, 1)")
        pool.submit(estimate, api, g).result(timeout=5)
    assert saved(api, g) == before


def test_quote_lives_for_a_minute(api, redis_):
    quote = estimate(api, searching(api))
    kept = quote_of(redis_, quote)
    issued_at, expires_at = (datetime.fromisoformat(kept[name]) for name in ("issued_at", "expires_at"))
    assert expires_at - issued_at == timedelta(seconds=60)
    assert 50_000 < redis_.pttl(f"conversion-quote:{quote['quote_id']}") <= 60_000


def test_quote_does_not_outlive_the_first_deadline(api, redis_):
    g = searching(api)
    end_in(api, g, 20)
    quote = estimate(api, g)
    [(deadline,)] = api.sql("select wait_limit_at from calls where call_id = %s", g.call)
    assert datetime.fromisoformat(quote_of(redis_, quote)["expires_at"]) == deadline  # 초 아래도 잃지 않는다
    assert 0 < redis_.pttl(f"conversion-quote:{quote['quote_id']}") <= 20_000


@pytest.mark.parametrize("when", ["길찾기 전", "길찾기 중"])
def test_quote_uses_the_policy_of_the_moment_it_is_issued(api, connected, road, redis_, policy, when):  # noqa: F811
    """금액과 Redis에 남긴 근거가 모두 새 정책이어야 그 견적으로 바로 전환할 수 있다."""
    g, made = searching(api), []

    def start():
        made.append(policy(fare_rule=json.dumps(DEARER), version=7))
        road.during = lambda: None
    if when == "길찾기 중":
        road.during = start
    else:
        start()
    quote = estimate(api, g)
    assert quote["total_fare_estimate_krw"] == quote["my_fare_estimate_krw"] == fare(*FAR, DEARER) > fare(*FAR)
    kept = quote_of(redis_, quote)
    assert (kept["total"], kept["mine"], kept["basis"]["policy_id"], kept["basis"]["policy_version"]) == (
        quote["total_fare_estimate_krw"], quote["my_fare_estimate_krw"], made[0], 7)
    assert policy_of(api, convert(api, g, agree(quote))["call_id"]) == made[0]


def test_policy_that_ends_on_the_way_is_not_quoted(api, road, redis_, policy):  # noqa: F811
    g, older = searching(api), current_policy(api)
    ending = policy(fare_rule=json.dumps(DEARER))
    road.during = lambda: api.sql("update fare_policies set valid_to = clock_timestamp() where policy_id = %s", ending)
    quote = estimate(api, g)
    assert quote["total_fare_estimate_krw"] == fare(*FAR) and quote_of(redis_, quote)["basis"]["policy_id"] == older


# 견적을 내는 동안 다른 연결이 고른 정책에 하는 일. 마지막 값은 정책 ID다
POLICY_CHANGES = {
    "요금 변경": ("update fare_policies set fare_rule = %s, version = 8 where policy_id = %s", json.dumps(RULE)),
    "요금 변경과 종료": ("update fare_policies set fare_rule = %s, version = 8, valid_to = clock_timestamp() where policy_id = %s", json.dumps(RULE)),
    "요금 비움": ("update fare_policies set fare_rule = '{}' where policy_id = %s",),
    "삭제": ("delete from fare_policies where policy_id = %s",)}


def commit(api, query, *values):
    """따로 연 연결에서 한 줄을 바꾸고 커밋한다. 잠금에 걸리면 3초 뒤 실패하고, 연결은 어느 경우에도 닫힌다."""
    with connect(api) as other:
        other.execute("set local statement_timeout = '3s'")
        assert other.execute(query, values).rowcount == 1


def left_by(api, g):
    """견적이 남기면 안 되는 것. 업무 표의 줄과 앱에 보낼 이벤트."""
    return saved(api, g), events(api, g.call, g.id, *(p.id for p in g.people))


def quotes_in(redis_):
    found = {name: redis_.get(name) for name in redis_.scan_iter("conversion-quote:*")}
    return {name: value for name, value in found.items() if value}  # 훑는 사이 기한이 지난 것은 뺀다


@pytest.fixture
def between(road, monkeypatch):
    """길을 한 번이라도 찾은 뒤, 정책을 고르고 그 요금을 읽기 전에 change를 한 번 실행한다. chosen은 그때 고른 정책이다."""
    from calls import create
    find, gap = create._find_policy, SimpleNamespace(change=None, chosen=None)

    async def find_policy(conn, now):
        policy_id = await find(conn, now)
        if gap.change and road.asked:
            change, gap.change, gap.chosen = gap.change, None, policy_id
            change()
        return policy_id
    monkeypatch.setattr(create, "_find_policy", find_policy)
    return gap


@pytest.fixture
def only(api):
    """지금 쓸 수 있는 요금 정책을 하나만 남긴다. 끝나면 나머지의 기한을 되돌린다."""
    ended = []

    def keep(policy_id):
        ended.extend(api.sql("select policy_id, valid_to from fare_policies where region = '서울' and fare_rule <> '{}' and policy_id <> %s"
                             " and valid_from <= clock_timestamp() and (valid_to is null or valid_to > clock_timestamp())", policy_id))
        api.sql("update fare_policies set valid_to = clock_timestamp() where policy_id = any(%s)", [i for i, _ in ended])
    yield keep
    for policy_id, valid_to in ended:
        api.sql("update fare_policies set valid_to = %s where policy_id = %s", valid_to, policy_id)


@pytest.mark.parametrize("name", POLICY_CHANGES)
def test_quote_keeps_the_policy_it_chose(api, redis_, policy, between, name):  # noqa: F811
    """고른 뒤에 커밋된 변경은 섞이지 않는다. 그 견적으로 하는 접수는 다시 확인할 때 거절된다."""
    g, chosen = searching(api), policy(fare_rule=json.dumps(DEARER), version=7)
    before = left_by(api, g)
    between.change = lambda: commit(api, *POLICY_CHANGES[name], chosen)
    quote = estimate(api, g)
    assert between.change is None and between.chosen == chosen
    assert quote["total_fare_estimate_krw"] == quote["my_fare_estimate_krw"] == fare(*FAR, DEARER) > fare(*FAR)
    kept = quote_of(redis_, quote)
    assert (kept["total"], kept["mine"], kept["basis"]["policy_id"], kept["basis"]["policy_version"]) == (
        quote["total_fare_estimate_krw"], quote["my_fare_estimate_krw"], chosen, 7)
    assert left_by(api, g) == before
    refuse(api, g, agree(quote), 409, "FARE_ESTIMATE_CHANGED")


@pytest.mark.parametrize("name", POLICY_CHANGES)
def test_policy_changed_on_the_way_is_quoted_as_it_is_now(api, connected, road, redis_, policy, name):  # noqa: F811
    """견적을 내기 전에 커밋된 변경은 모두 반영한다. 쓸 수 없게 됐으면 그다음 정책을 쓴다."""
    g, older = searching(api), current_policy(api)
    changed = policy(fare_rule=json.dumps(DEARER), version=7)
    before = left_by(api, g)

    def change():
        road.during = lambda: None
        commit(api, *POLICY_CHANGES[name], changed)
    road.during = change
    quote = estimate(api, g)
    latest = (changed, 8) if name == "요금 변경" else api.sql("select policy_id, version from fare_policies where policy_id = %s", older)[0]
    assert quote["total_fare_estimate_krw"] == quote["my_fare_estimate_krw"] == fare(*FAR)
    kept = quote_of(redis_, quote)
    assert (kept["total"], kept["mine"], kept["basis"]["policy_id"], kept["basis"]["policy_version"]) == (
        quote["total_fare_estimate_krw"], quote["my_fare_estimate_krw"], *latest)
    assert left_by(api, g) == before
    assert policy_of(api, convert(api, g, agree(quote))["call_id"]) == latest[0]


@pytest.mark.parametrize("name", ["삭제", "요금 비움", "동률"])
def test_no_policy_left_when_the_road_is_found(api, road, redis_, policy, only, name):  # noqa: F811
    g, at = searching(api), api.sql("select clock_timestamp()")[0][0]
    last = policy(valid_from=at)
    only(last)
    quote = estimate(api, g)
    road.during = (lambda: policy(valid_from=at)) if name == "동률" else (lambda: commit(api, *POLICY_CHANGES[name], last))
    before, quotes = left_by(api, g), quotes_in(redis_)
    estimate(api, g, 503, "FARE_ESTIMATE_UNAVAILABLE")
    after = quotes_in(redis_)
    assert len(road.asked) == 2  # 길을 찾기 전에는 쓸 정책이 있었다
    assert f"conversion-quote:{quote['quote_id']}" in after and after.items() <= quotes.items()  # 다른 시험의 견적은 그사이 사라질 수 있다
    assert left_by(api, g) == before


def test_policy_deleted_while_accepting_is_refused(api, connected, policy, between):  # noqa: F811
    """접수가 고른 정책이 요금을 읽기 전에 지워져도 500이 아니라 거절이고, 다시 보내면 바뀐 견적으로 본다."""
    g, chosen = searching(api), policy()
    body = agree(estimate(api, g))
    between.change = lambda: commit(api, *POLICY_CHANGES["삭제"], chosen)
    refuse(api, g, body, 503, "FARE_ESTIMATE_UNAVAILABLE")
    assert between.change is None and between.chosen == chosen
    refuse(api, g, body, 409, "FARE_ESTIMATE_CHANGED")


def test_quote_starts_when_the_road_is_found(api, road, redis_):
    g, found = searching(api), []
    road.during = lambda: found.append(api.sql("select clock_timestamp()")[0][0])
    kept = quote_of(redis_, estimate(api, g))
    issued_at, expires_at = (datetime.fromisoformat(kept[name]) for name in ("issued_at", "expires_at"))
    assert issued_at >= found[0] and kept["calculated_at"] == kept["issued_at"] and expires_at - issued_at == timedelta(seconds=60)


def test_deadline_that_passes_on_the_way(api, road):
    g = searching(api)
    end_in(api, g, 2)
    road.during = lambda: api.sql("select pg_sleep_until(wait_limit_at) from calls where call_id = %s", g.call)
    estimate(api, g, 409, "WAIT_LIMIT_ELAPSED")
    assert len(road.asked) == 1


def test_estimate_tells_strangers_nothing(api):
    g, stranger = searching(api, 2), customer(api)
    answers = []
    for call in (g.call, "call_none"):
        path = f"/api/v1/customer/calls/{call}/conversion-estimates"
        res = api.client.get(path, params={"target_mode": "PARTY_ONLY"}, headers={"Authorization": f"Bearer {stranger.token}"})
        assert res.json()["path"] == path  # 보낸 주소를 그대로 돌려줄 뿐이라 호출이 있는지는 드러나지 않는다
        answers.append((res.status_code, {k: v for k, v in res.json().items() if k not in ("timestamp", "path")}))
    assert answers[0] == answers[1] and (answers[0][0], answers[0][1]["error"]) == (404, "CALL_NOT_FOUND")
    estimate(api, g, 403, "NOT_CALL_REPRESENTATIVE", who=g.people[1])
    estimate(api, g, 401, "UNAUTHORIZED", who=SimpleNamespace(token=None))
    estimate(api, g, 401, "UNAUTHORIZED", who=person(api, "driver"))


def test_only_one_representative_may_ask(api):
    g = searching(api, 2)
    body = agree(estimate(api, g))
    api.sql("update party_members set role = 'REPRESENTATIVE' where participant_id = %s", g.people[1].participant)
    for who in g.people:
        estimate(api, g, 403, "NOT_CALL_REPRESENTATIVE", who=who)
        refuse(api, g, body, 403, "NOT_CALL_REPRESENTATIVE", who=who)


@pytest.mark.parametrize("query", [{"target_mode": "EXTERNAL_POOL"}, {"target_mode": ""}, {"target_mode": "SOLO", "route_plan_id": "rtp_1"}, {"who": "me"}])
def test_malformed_query(api, query):
    g = searching(api)
    api("GET", f"/customer/calls/{g.call}/conversion-estimates", g.rep.token, 400, "INVALID_REQUEST", params={"target_mode": "SOLO", **query})


def test_estimate_only_for_the_agreed_conversions(api, road):
    one, two = searching(api), searching(api, 2)
    estimate(api, one, 422, "INVALID_CALL_CONDITION", target_mode="PARTY_ONLY")
    estimate(api, two, 422, "INVALID_CALL_CONDITION", target_mode="SOLO")
    assert road.asked == []


def test_route_is_the_one_the_call_was_made_with(api):
    g, other = searching(api, 2), group(api, 2)
    assert estimate(api, g, route_plan_id=g.route)["route_plan_id"] == g.route
    for route in (other.route, "rtp_none"):
        estimate(api, g, 409, "ROUTE_VERSION_CONFLICT", route_plan_id=route)
    api.sql("update party_members set confirmed_route_version = null where participant_id = %s", g.people[1].participant)
    estimate(api, g, 409, "ROUTE_VERSION_CONFLICT")
    api.sql("update party_members set confirmed_route_version = 2 where participant_id = %s", g.people[1].participant)
    estimate(api, g)
    api.sql("update parties set route_version = 3 where party_id = %s", g.id)
    estimate(api, g, 409, "ROUTE_VERSION_CONFLICT")


@pytest.mark.parametrize("change", [*(f"update calls set status = '{status}' where call_id = %s" for status in ("CONFIRMED", "CANCELED", "UNMATCHED")),
                                    "update call_conditions set headcount = 2 where call_id = %s"])
def test_call_that_is_not_waiting(api, change):
    g = searching(api)
    body = agree(estimate(api, g))
    api.sql(change, g.call)
    estimate(api, g, 409, "CALL_NOT_SEARCHING")
    refuse(api, g, body, 409, "CALL_NOT_SEARCHING")


def test_wait_that_is_over(api):
    g = searching(api)
    end_in(api, g, -1)
    estimate(api, g, 409, "WAIT_LIMIT_ELAPSED")


@pytest.mark.parametrize("road_status, status, error", [("NO_ROUTE", 422, "OUT_OF_SERVICE_AREA"), ("TIMEOUT", 503, "ROUTE_UNAVAILABLE"), ("ERROR", 503, "ROUTE_UNAVAILABLE")])
def test_road_that_cannot_be_found(api, road, road_status, status, error):
    g = searching(api)
    body, road.status = agree(estimate(api, g)), road_status
    estimate(api, g, status, error)
    refuse(api, g, body, status, error)


def test_quote_store_that_is_down(api, monkeypatch):
    from calls import conversion
    g = searching(api)
    body = agree(estimate(api, g))

    async def down(*_, **__):
        raise RedisDown("끊김")
    monkeypatch.setattr(conversion, "r", SimpleNamespace(get=down, set=down))
    estimate(api, g, 503, "FARE_ESTIMATE_UNAVAILABLE")
    refuse(api, g, body, 503, "FARE_ESTIMATE_UNAVAILABLE")


# --- 배차가 이어지기 전의 제품

@pytest.mark.parametrize("size", [1, 2])
def test_product_accepts_nothing_until_dispatch_is_connected(api, size, monkeypatch):
    from calls import conversion
    g = searching(api, size, has_benefits=True)
    body, headers = agree(estimate(api, g)), key()
    refuse(api, g, body, 503, "DISPATCH_UNAVAILABLE", headers=headers)
    refuse(api, g, body, 503, "DISPATCH_UNAVAILABLE", headers=headers)
    monkeypatch.setattr(conversion, "_apply", conversion._accept)
    convert(api, g, body, headers=headers)  # 막힌 요청의 키는 남지 않아 그대로 다시 보낼 수 있다


@pytest.mark.parametrize("size", [1, 2])
def test_checked_consent_reaches_the_dispatch_side(api, road, redis_, monkeypatch, size):
    """배차가 이어받을 자리까지 동의와 마지막 판정의 근거가 그대로 온다. 그 자리는 아직 닫혀 있어 앱에는 503만 가고 아무것도 남지 않는다."""
    from calls import conversion
    g, closed, judge, reached, judged = searching(api, size), conversion._apply, conversion.judge, [], []

    async def apply(conn, plan):
        reached.append(plan)
        return await closed(conn, plan)

    def watch(facts, member_id, target_mode, now):
        judged.append((now, judge(facts, member_id, target_mode, now)))
        return judged[-1][1]
    monkeypatch.setattr(conversion, "_apply", apply)
    monkeypatch.setattr(conversion, "judge", watch)
    quote = estimate(api, g)
    kept = quote_of(redis_, quote)
    road.legs = [(5000, 750), (3000, 450)]  # 동의한 뒤 싸졌다. 동의한 금액과 지금 금액이 섞이면 드러난다
    first, total = fare(5000, 750), fare(5000, 750) if size == 1 else fare(8000, 1200)
    refuse(api, g, agree(quote), 503, "DISPATCH_UNAVAILABLE")

    [plan] = reached
    assert (plan.quote_id, plan.confirmed_total) == (quote["quote_id"], quote["total_fare_estimate_krw"])
    assert (plan.total, plan.mine) == (total, total if size == 1 else total - first // 2)
    assert plan.total < plan.confirmed_total and plan.mine < quote["my_fare_estimate_krw"]
    assert plan.duration_seconds == (750 if size == 1 else 750 + 450)  # 견적 때가 아니라 지금 금액을 계산한 길의 시간
    assert (plan.policy_id, plan.policy_version) == (kept["basis"]["policy_id"], kept["basis"]["policy_version"])
    issued_at, expires_at = (datetime.fromisoformat(kept[name]) for name in ("issued_at", "expires_at"))
    assert plan.quote_expires_at == expires_at and issued_at <= plan.at < expires_at
    assert plan.at == judged[-1][0] and plan.basis is judged[-1][1].basis  # 잠근 뒤 마지막 판정이고, 그 시각이 동의와 접수의 시각이다
    [stored] = api.sql("select version, state_version, dispatch_generation, wait_limit_at from calls where call_id = %s", g.call)
    assert tuple(plan.basis[name] for name in ("version", "state_version", "dispatch_generation", "wait_limit_at")) == stored
    assert (plan.basis["call_id"], plan.basis["target_mode"], plan.deadline) == (g.call, g.mode, stored[3])
    assert plan.basis["participant_ids"] == sorted(p.participant for p in g.people)


# --- A의 접수. 배차의 정리와 소비는 들어 있지 않다

def deadline_of(api, call_id):
    """전환한 호출을 다시 판정할 때 쓰는 최초 마감."""
    from calls import conversion
    from dispatch.conversion_rules import original_deadline

    async def read(conn):
        call = await conversion._read_call(conn, call_id)
        return original_deadline(call, await conversion._read_history(conn, call))
    return as_dispatch(api, read)


def test_solo_call_follows_the_pool_call(api, connected):
    g = searching(api, has_benefits=True)
    [(state, generation, deadline)] = api.sql("select state_version, dispatch_generation, wait_limit_at from calls where call_id = %s", g.call)
    quote = estimate(api, g)
    data = convert(api, g, agree(quote))
    assert data == {"previous_call_id": g.call, "call_id": data["call_id"], "mode": "SOLO", "status": "REQUESTED"} and data["call_id"] != g.call
    assert api.sql("select parent_call_id, status, version, state_version from calls where call_id = %s", data["call_id"]) == [(g.call, "REQUESTED", 1, 1)]

    assert api.sql("select status, state_version, dispatch_generation, wait_limit_at from calls where call_id = %s", g.call) == [
        ("CANCELED", state + 1, generation + 1, deadline)]
    [(*event, ended_at)] = api.sql("select before_status, after_status, reason, detail, actor, occurred_at from call_events where call_id = %s", g.call)
    assert event == ["REQUESTED", "CANCELED", "MODE_CHANGED", None, "CUSTOMER"]
    [(party, *new)] = api.sql("select c.party_id, requested_at, wait_limit_at, route_plan_id, fare_est, c.mode, p.mode, p.route_version from calls c"
                              " join parties p using (party_id) where call_id = %s", data["call_id"])
    assert party != g.id and new == [ended_at, deadline, None, quote["total_fare_estimate_krw"], "SOLO", "SOLO", 2]
    assert deadline_of(api, data["call_id"]) == deadline
    assert api.sql("select headcount, wait_limit, gender_rule, max_size, walk_limit, detour_limit from call_conditions where call_id = %s", data["call_id"]) == [
        (1, 15, None, None, None, None)]

    [(rider, member, method)] = api.sql("select participant_id, member_id, method_id from party_members where party_id = %s", party)
    assert (member, method) == (g.rep.id, g.rep.card) and rider != g.rep.participant
    # 잡아 둔 혜택은 돌아오고 새 호출은 아무것도 잡지 않는다
    assert api.sql("select coalesce(sum(amount), 0)::int from benefit_entries where member_id = %s and kind = 'POINT'", g.rep.id) == [(1000,)]
    assert sorted(api.sql("select kind, action from benefit_entries where participant_id = %s", g.rep.participant)) == [
        ("COUPON", "RELEASE"), ("COUPON", "RESERVE"), ("POINT", "RELEASE"), ("POINT", "RESERVE")]
    assert api.sql("select count(*) from benefit_entries where participant_id = %s", rider) == [(0,)]
    assert api("GET", "/customer/calls/current", g.rep.token)["call"]["call_id"] == data["call_id"]


def test_party_keeps_its_people_and_route(api, connected):
    g = searching(api, 2)
    people = ("select member_id, role, invite_status, invite_seq, invite_channel, invite_expires_at, confirmed_route_version, method_id, dropoff::text,"
              " dropoff_name, dropoff_address from party_members where party_id = %s order by invite_seq")
    route = "select status, route_version, taxi_type, detour_limit, duration_seconds, total_fare_est from route_plans where party_id = %s"
    [(old_stops,)] = api.sql("select stops from route_plans where party_id = %s", g.id)
    data = convert(api, g, agree(estimate(api, g)))
    assert data == {"previous_call_id": g.call, "call_id": data["call_id"], "mode": "PARTY_ONLY", "status": "REQUESTED"}
    [(party, new_route)] = api.sql("select party_id, route_plan_id from calls where call_id = %s", data["call_id"])
    assert api.sql(people, party) == api.sql(people, g.id) and api.sql(route, party) == api.sql(route, g.id)
    new_ids = dict(zip([p.participant for p in g.people], [i for i, in api.sql("select participant_id from party_members where party_id = %s order by invite_seq", party)]))
    [(route_id, stops)] = api.sql("select route_plan_id, stops from route_plans where party_id = %s", party)
    assert route_id == new_route != g.route and set(new_ids) & set(new_ids.values()) == set()
    assert [s["participant_ids"] for s in stops] == [[new_ids[i] for i in s["participant_ids"]] for s in old_stops]
    assert api.sql("select stops from route_plans where party_id = %s", g.id) == [(old_stops,)]
    assert deadline_of(api, data["call_id"]) == api.sql("select wait_limit_at from calls where call_id = %s", g.call)[0][0]


@pytest.mark.parametrize("size", [1, 2])
def test_ending_and_opening_share_one_transaction_and_moment(api, connected, road, monkeypatch, size):
    """원호출의 종료와 새 호출의 접수는 따로 부를 수 있는 두 단계지만, 같은 연결과 트랜잭션에서 같은 시각으로 저장한다."""
    from calls import conversion
    g, steps = searching(api, size), []

    def watch(name):
        step = getattr(conversion, name)

        async def run(conn, plan):
            result = await step(conn, plan)
            steps.append(SimpleNamespace(
                name=name, conn=conn, plan=plan, transaction=await conversion.row(conn, "select txid_current() as id"),
                original=await conversion.row(conn, "select status from calls where call_id = %s", g.call),
                ended=await conversion.rows(conn, "select after_status, reason, occurred_at from call_events where call_id = %s", g.call),
                followed=await conversion.rows(conn, "select call_id, requested_at, wait_limit_at, fare_est from calls where parent_call_id = %s", g.call)))
            return result
        monkeypatch.setattr(conversion, name, run)
    watch("_end_original")
    watch("_open_successor")
    body = agree(estimate(api, g))
    road.legs = [(5000, 750), (3000, 450)]  # 동의한 뒤 싸졌다. 저장한 금액과 시간은 모두 지금 길의 것이다
    data = convert(api, g, body)

    ending, opening = steps
    assert (ending.name, opening.name) == ("_end_original", "_open_successor")
    assert ending.conn is opening.conn and ending.plan is opening.plan and ending.transaction == opening.transaction
    plan, driven = ending.plan, road.legs[:size]
    assert ending.original == opening.original == {"status": "CANCELED"}
    assert ending.ended == opening.ended == [{"after_status": "CANCELED", "reason": "MODE_CHANGED", "occurred_at": plan.at}]
    assert ending.followed == []  # 종료만으로는 새 호출이 생기지 않는다
    assert plan.duration_seconds == sum(seconds for _, seconds in driven)
    total = fare(sum(meters for meters, _ in driven), plan.duration_seconds)
    assert opening.followed == [{"call_id": data["call_id"], "requested_at": plan.at, "wait_limit_at": plan.deadline, "fare_est": total}]
    # 커밋한 뒤에도 두 시각은 같다
    assert api.sql("select occurred_at from call_events where call_id = %s", g.call) == [(plan.at,)]
    assert api.sql("select requested_at from calls where call_id = %s", data["call_id"]) == [(plan.at,)]


@pytest.mark.parametrize("step", ["prepare_payment", "ok"])
def test_failure_undoes_the_whole_conversion(api, connected, monkeypatch, step):
    """원호출을 끝내고 혜택을 돌려준 뒤에 실패해도 처음 그대로다."""
    from calls import conversion
    g = searching(api, has_benefits=True)
    body, headers = agree(estimate(api, g)), key()
    reached = []

    def fail(*_, **__):
        reached.append(step)
        raise RuntimeError("저장")
    with monkeypatch.context() as broken:
        broken.setattr(conversion.payments if step == "prepare_payment" else conversion, step, fail)
        refuse(api, g, body, 500, "INTERNAL_SERVER_ERROR", headers=headers)
    assert reached == [step]
    convert(api, g, body, headers=headers)


# --- 동의한 금액

@pytest.mark.parametrize("legs, is_accepted", [
    ([FAR, NEAR], True), ([FAR, (3000, 450)], True), ([FAR, (5000, 750)], False),
    ([NEAR, FAR], False),  # 총액은 같지만 대표가 혼자 타는 구간이 길어졌다
], ids=["같음", "총액 하락", "총액 상승", "대표 부담만 상승"])
def test_neither_fare_may_rise(api, connected, road, legs, is_accepted):
    g = searching(api, 2)
    quote = estimate(api, g)
    road.legs = legs
    if not is_accepted:
        return refuse(api, g, agree(quote), 409, "FARE_ESTIMATE_CHANGED")
    data, total = convert(api, g, agree(quote)), fare(sum(m for m, _ in legs), sum(s for _, s in legs))
    assert api.sql("select fare_est from calls where call_id = %s", data["call_id"]) == [(total,)]


def test_new_price_needs_a_new_quote_and_consent(api, connected, road):
    g = searching(api)
    old = agree(estimate(api, g))
    road.legs = [(9000, 1300)]
    refuse(api, g, old, 409, "FARE_ESTIMATE_CHANGED")
    quote = estimate(api, g)
    assert quote["total_fare_estimate_krw"] > old["confirmed_fare_estimate_krw"]
    refuse(api, g, {**old, "quote_id": quote["quote_id"]}, 409, "FARE_ESTIMATE_CHANGED")  # 새 견적에 옛 금액으로 동의할 수 없다
    refuse(api, g, {**old, "confirmed_fare_estimate_krw": quote["total_fare_estimate_krw"]}, 409, "FARE_ESTIMATE_CHANGED")
    convert(api, g, agree(quote))


@pytest.mark.parametrize("change", ["state_version = state_version + 1", "version = version + 1", "dispatch_generation = dispatch_generation + 1"])
def test_quote_of_an_older_state(api, connected, change):
    g = searching(api)
    body = agree(estimate(api, g))
    api.sql(f"update calls set {change} where call_id = %s", g.call)
    refuse(api, g, body, 409, "FARE_ESTIMATE_CHANGED")
    convert(api, g, agree(estimate(api, g)))


def test_quote_of_an_older_policy(api, connected, policy):  # noqa: F811
    g = searching(api)
    body = agree(estimate(api, g))
    policy()  # 요금은 같고 정책만 다르다
    refuse(api, g, body, 409, "FARE_ESTIMATE_CHANGED")


def test_policy_that_starts_while_accepting(api, connected, road, policy):  # noqa: F811
    g = searching(api)
    body = agree(estimate(api, g))
    road.during = policy
    refuse(api, g, body, 409, "FARE_ESTIMATE_CHANGED")


def test_quote_belongs_to_one_call_and_one_member(api, connected):
    g, other = searching(api), searching(api)
    quote, others = estimate(api, g), estimate(api, other)
    refuse(api, g, agree(quote, quote_id=others["quote_id"]), 409, "FARE_ESTIMATE_CHANGED")
    refuse(api, g, agree(quote, quote_id=f"cq_{uuid.uuid4().hex}"), 409, "FARE_ESTIMATE_CHANGED")
    for call in (g.call, "call_none"):
        refuse(api, g, agree(quote), 404, "CALL_NOT_FOUND", who=other.rep, call=call)


@pytest.fixture
def at(monkeypatch):
    """전환이 읽는 DB 시각을 정한다."""
    from calls import conversion

    def fix(moment):
        async def clock(_):
            return moment
        monkeypatch.setattr(conversion, "clock", clock)
    return fix


@pytest.mark.parametrize("seconds", [None, 20], ids=["60초", "최초 마감"])
def test_last_instant_of_the_quote(api, connected, redis_, at, seconds):
    g = searching(api)
    if seconds:
        end_in(api, g, seconds)
    quote = estimate(api, g)
    expires_at = datetime.fromisoformat(quote_of(redis_, quote)["expires_at"])
    at(expires_at)
    refuse(api, g, agree(quote), 409, "FARE_ESTIMATE_CHANGED")
    at(expires_at - timedelta(microseconds=1))
    convert(api, g, agree(quote))


def test_waiting_for_a_lock_uses_up_the_quote(api, connected):
    g = searching(api)
    end_in(api, g, 3)
    body = agree(estimate(api, g))
    before = saved(api, g)
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute("select 1 from members where member_id = %s for update", (g.rep.id,))
        asking = pool.submit(convert, api, g, body, 409, "FARE_ESTIMATE_CHANGED")
        wait_behind(api, other)
        other.execute("select pg_sleep_until(wait_limit_at) from calls where call_id = %s", (g.call,))
        other.commit()
        asking.result(timeout=10)
    assert saved(api, g) == before


# --- 형식과 자격

@pytest.mark.parametrize("changes", [
    {"quote_id": None}, {"quote_id": "q_1"}, {"confirmed_fare_estimate_krw": None}, {"confirmed_fare_estimate_krw": "9000"}, {"confirmed_fare_estimate_krw": -1},
    {"confirmed_fare_estimate_krw": True}, {"target_mode": None}, {"target_mode": "EXTERNAL_POOL"}, {"target_mode": "PARTY_ONLY"}, {"route_plan_id": "rtp_1"},
    {"my_fare_estimate_krw": 1}])
def test_malformed_request(api, connected, changes):
    g = searching(api)
    refuse(api, g, agree(estimate(api, g), **changes), 400, "INVALID_REQUEST")


def test_key_is_required(api, connected):
    g = searching(api)
    body = agree(estimate(api, g))
    for headers in ({"Idempotency-Key": ""}, {"Idempotency-Key": "1"}):
        refuse(api, g, body, 400, "INVALID_REQUEST", headers=headers)


@pytest.mark.parametrize("who", [0, 1])
@pytest.mark.parametrize("make, status, error", [
    (lambda api, p: add(api, "sanctions", member_id=p.id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="반복 취소"), 403, "CALL_RESTRICTED"),
    (owe, 409, "UNPAID_SHARE_EXISTS"),
    (lambda api, p: group(api, people=[customer(api), SimpleNamespace(**vars(p))]), 409, "ACTIVE_CALL_EXISTS"),
    (lambda api, p: api.sql("update payment_methods set disabled_at = now() where method_id = %s", p.card), 404, "PAYMENT_METHOD_NOT_FOUND"),
], ids=["제재", "미납", "다른 일행", "카드"])
def test_everyone_is_checked_again(api, connected, who, make, status, error):
    g = searching(api, 2)
    body = agree(estimate(api, g))
    make(api, g.people[who])
    refuse(api, g, body, status, error)


def test_own_self_cancel_limit_tells_when_it_ends(api, connected):
    g = searching(api)
    body, ends_at = agree(estimate(api, g)), datetime.now(timezone.utc) + timedelta(hours=1)
    add(api, "sanctions", member_id=g.rep.id, source_type="AUTO", action="CALL_LIMIT", status="ACTIVE", reason="당일 자진 취소 3회", ends_at=ends_at)
    told = send(api, g, body, key()).json()
    assert told["error"] == "CALL_RESTRICTED" and f"{ends_at + timedelta(hours=9):%H:%M}까지" in told["message"]


# --- 다시 보내기와 경합

def test_same_key_gives_the_first_answer(api, connected, redis_):
    g, headers = searching(api), key()
    body = agree(estimate(api, g))
    first = send(api, g, body, headers)
    redis_.delete(f"conversion-quote:{body['quote_id']}")
    api.sql("update calls set status = 'UNMATCHED' where call_id = %s", first.json()["data"]["call_id"])
    again = send(api, g, body, headers)
    assert (first.status_code, again.status_code) == (201, 201) and first.json() == again.json()
    changed = {**body, "confirmed_fare_estimate_krw": body["confirmed_fare_estimate_krw"] + 1}
    convert(api, g, changed, 409, "IDEMPOTENCY_KEY_REUSED", headers=headers)
    convert(api, g, body, 409, "FARE_ESTIMATE_CHANGED")  # 처음 답을 주는 것은 같은 키뿐이다. 새 키는 지금의 견적이 있어야 한다
    convert(api, g, body, 404, "CALL_NOT_FOUND", headers=headers, who=customer(api))
    assert api.sql("select count(*) from calls where parent_call_id = %s", g.call) == [(1,)]


def test_saved_answer_needs_a_valid_login(api, connected):
    g, headers = searching(api), key()
    body = agree(estimate(api, g))
    convert(api, g, body, headers=headers)
    api.sql("update sessions set revoked_at = now() where member_id = %s", g.rep.id)
    convert(api, g, body, 401, "UNAUTHORIZED", headers=headers)


@pytest.mark.parametrize("is_same_key", [True, False])
def test_only_one_call_follows(api, connected, is_same_key):
    g, headers = searching(api, 2), key()
    body = agree(estimate(api, g))
    with ThreadPoolExecutor(3) as pool:
        replies = list(pool.map(lambda _: send(api, g, body, headers if is_same_key else key()), range(3)))
    refused = [(r.status_code, r.json()["error"]) for r in replies if r.status_code != 201]
    assert refused == ([] if is_same_key else [(409, "CALL_NOT_SEARCHING")] * 2)
    assert api.sql("select count(*) from calls where parent_call_id = %s", g.call) == [(1,)]
    assert api.sql("select count(*) from call_events where call_id = %s and reason = 'MODE_CHANGED'", g.call) == [(1,)]


@pytest.fixture
def rebook(api, monkeypatch):
    """끝난 호출을 이어 다시 예약하는 실제 endpoint. 하루 중 언제 돌려도 같게, 예약이 보는 지금만 오늘 정오(한국 시간)로 둔다."""
    noon = datetime.now(KOREA).replace(hour=12, minute=0, second=0, microsecond=0)

    async def clock(_):
        return noon

    async def calculate_route(_):
        return RouteOut(status="OK", distance_meters=8000, duration_seconds=1152)
    monkeypatch.setattr("reservations.service.clock", clock)
    monkeypatch.setattr("fares.quotes.calculate_route", calculate_route)

    def go(g):
        return api.client.post("/api/v1/customer/reservations", headers={"Authorization": f"Bearer {g.rep.token}", **key()}, json={
            "origin": HERE, "destination": THERE, "scheduled_at": (noon + timedelta(hours=3)).isoformat(), "taxi_type": "MEDIUM", "headcount": 1,
            "method_id": g.rep.card, "parent_call_id": g.call})
    return go


def traces_of(api, g):
    """대표에게 남은 (참여한 일행, 호출, 멱등 키)의 수."""
    return api.sql("select (select count(*) from party_members where member_id = %s),"
                   " (select count(*) from calls join party_members using (party_id) where member_id = %s),"
                   " (select count(*) from idempotency_keys where user_id = %s)", g.rep.id, g.rep.id, g.rep.id)[0]


def is_follow_up_found_first():
    """재예약이 회원을 잠그기 전에 이미 이어진 호출부터 찾는지. 아니면 회원을 잠근 뒤 _check_parent로만 확인한다. 둘 다 없으면 모르는 계약이므로 실패한다."""
    from reservations import service
    is_found_first = hasattr(service, "find_follow_up")
    assert is_found_first or hasattr(service, "_check_parent"), "재예약이 이어진 호출을 확인하는 방식을 알 수 없음"
    return is_found_first


def race_in_line(api, g, body, rebook, is_conversion_first):
    """재예약도 회원 줄을 기다리는 계약. 대표의 회원 줄을 쥔 동안 둘을 차례로 줄 세우고 놓는다."""
    steps = [lambda: send(api, g, body), lambda: rebook(g)]
    with ThreadPoolExecutor(2) as pool, connect(api) as other:
        other.execute("select 1 from members where member_id = %s for update", (g.rep.id,))
        jobs = []
        for step in steps if is_conversion_first else steps[::-1]:
            jobs.append(pool.submit(step))
            wait_for(api, len(jobs))
        other.commit()
        converted, rebooked = [job.result(timeout=10) for job in (jobs if is_conversion_first else jobs[::-1])]
    assert (rebooked.status_code, rebooked.json()["error"]) == ((409, "FOLLOW_UP_CALL_EXISTS") if is_conversion_first else (400, "INVALID_REQUEST"))
    return converted


def race_past_the_lookup(api, g, body, rebook, is_conversion_first, monkeypatch):
    """재예약이 회원을 잠그기 전에 거절되는 계약. 전환이 회원 줄을 기다리는 동안 재예약은 기다리지 않고 거절되고, 그때까지 아무것도 바뀌지 않는다.

    두 순서는 실제 선조회가 끝난 때를 기준으로 나눈다. is_asked는 선조회가 INVALID_REQUEST로 판정한 뒤, 그 오류가 나가기 전에 켜진다.
    """
    from reservations import service
    find, is_asked, may_go = service.find_follow_up, threading.Event(), threading.Event()

    async def find_follow_up(*args, **kwargs):
        try:
            return await find(*args, **kwargs)
        except ApiError as e:
            if e.error == "INVALID_REQUEST":
                is_asked.set()
                await asyncio.to_thread(may_go.wait, 10)  # 그동안 서버는 전환 요청을 처리한다
            raise
    monkeypatch.setattr(service, "find_follow_up", find_follow_up)
    before = saved(api, g)
    # 중간에 실패해도 선조회를 먼저 놓고, 회원 줄을 놓고, 요청이 끝나기를 기다린다
    with ThreadPoolExecutor(2) as pool, connect(api) as other:
        try:
            other.execute("select 1 from members where member_id = %s for update", (g.rep.id,))
            if is_conversion_first:
                converting = pool.submit(send, api, g, body)
                wait_behind(api, other)
            rebooking = pool.submit(rebook, g)
            assert is_asked.wait(5), "선조회가 INVALID_REQUEST로 판정하지 않음"
            if not is_conversion_first:
                converting = pool.submit(send, api, g, body)
                wait_behind(api, other)
            may_go.set()
            rebooked = rebooking.result(timeout=5)
            assert (rebooked.status_code, rebooked.json()["error"]) == (400, "INVALID_REQUEST")
            assert is_behind(api, other) and not converting.done()  # 회원 줄은 아직 other가 쥐고 있다
            assert saved(api, g) == before
            other.commit()
            return converting.result(timeout=10)
        finally:
            may_go.set()


@pytest.mark.parametrize("is_conversion_first", [True, False], ids=["전환 먼저", "재예약 먼저"])
def test_conversion_and_rebooking_at_once(api, connected, rebook, monkeypatch, is_conversion_first):
    """어느 쪽이 먼저여도 바로 이어진 호출은 전환 하나이고, 거절된 예약은 아무것도 남기지 않는다. 전환이 끝난 뒤의 재예약도 새 호출을 만들지 않는다."""
    g, is_found_first = searching(api), is_follow_up_found_first()
    body = agree(estimate(api, g))
    assert traces_of(api, g) == (1, 1, 1)
    if is_found_first:
        converted = race_past_the_lookup(api, g, body, rebook, is_conversion_first, monkeypatch)
    else:
        converted = race_in_line(api, g, body, rebook, is_conversion_first)
    assert converted.status_code == 201, converted.json()
    new_id = converted.json()["data"]["call_id"]
    assert api.sql("select call_id, mode, scheduled_at from calls where parent_call_id = %s", g.call) == [(new_id, "SOLO", None)]
    assert api.sql("select count(*) from call_events where call_id = %s and reason = 'MODE_CHANGED'", g.call) == [(1,)]
    assert traces_of(api, g) == (2, 2, 2)

    follow_up = "select c::text from calls c where parent_call_id = %s"
    before, followed = saved(api, g), api.sql(follow_up, g.call)
    again = rebook(g)
    if is_found_first:
        assert again.status_code == 201, again.json()
        assert again.json()["data"]["call_id"] == new_id
        assert saved(api, g)[:-1] == before[:-1] and traces_of(api, g)[:2] == (2, 2)  # 성공한 요청의 멱등 키만 남을 수 있다
    else:
        assert (again.status_code, again.json()["error"]) == (409, "FOLLOW_UP_CALL_EXISTS")
        assert saved(api, g) == before and traces_of(api, g) == (2, 2, 2)
    assert api.sql(follow_up, g.call) == followed


def test_rebooking_after_the_conversion_gets_the_converted_call(api, connected, rebook):
    """경합 없이 전환이 끝난 뒤의 재예약. 이어진 호출부터 찾는 계약이면 전환한 호출을 그대로 받고, 아니면 거절된다. 어느 쪽도 새 호출을 만들지 않는다."""
    g, is_found_first = searching(api), is_follow_up_found_first()
    body = agree(estimate(api, g))
    call_id = convert(api, g, body)["call_id"]
    assert traces_of(api, g) == (2, 2, 2)

    follow_up = "select c::text from calls c where parent_call_id = %s"
    before, followed = saved(api, g), api.sql(follow_up, g.call)
    rebooked = rebook(g)
    if is_found_first:
        assert rebooked.status_code == 201, rebooked.json()
        data = rebooked.json()["data"]
        assert [data[name] for name in ("call_id", "status", "reservation_id", "scheduled_at", "fare_estimate_krw", "booking_fee_krw")] == [
            call_id, "REQUESTED", None, None, body["confirmed_fare_estimate_krw"], 0]
        assert saved(api, g)[:-1] == before[:-1] and traces_of(api, g) == (2, 2, 3)  # 재예약의 멱등 키만 늘었다
    else:
        assert (rebooked.status_code, rebooked.json()["error"]) == (409, "FOLLOW_UP_CALL_EXISTS")
        assert saved(api, g) == before and traces_of(api, g) == (2, 2, 2)
    assert api.sql("select call_id, mode, scheduled_at from calls where parent_call_id = %s", g.call) == [(call_id, "SOLO", None)]
    assert api.sql(follow_up, g.call) == followed


def test_canceled_call_is_followed_by_the_rebooking_only(api, connected, rebook):
    g = searching(api)
    body = agree(estimate(api, g))
    api("POST", f"/customer/calls/{g.call}/cancellations", g.rep.token, headers=key(), json={"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": 0})
    with ThreadPoolExecutor(2) as pool:
        converted, rebooked = pool.map(lambda step: step(), [lambda: send(api, g, body), lambda: rebook(g)])
    assert (converted.status_code, converted.json()["error"]) == (409, "CALL_NOT_SEARCHING")
    assert rebooked.status_code == 201, rebooked.json()
    assert api.sql("select call_id from calls where parent_call_id = %s", g.call) == [(rebooked.json()["data"]["call_id"],)]
    assert traces_of(api, g) == (2, 2, 3)  # 접수, 취소, 재예약의 키. 거절된 전환의 키는 없다


def test_call_canceled_on_the_way_is_refused_without_waiting_for_its_member(api, connected, rebook, monkeypatch):
    """길을 찾는 동안 원호출이 취소되고 다른 트랜잭션이 재예약처럼 회원 줄을 먼저 쥐었다. 전환은 그 줄을 기다리지 않고 거절된다."""
    from calls import conversion
    g = searching(api)
    body = agree(estimate(api, g))
    found, is_asked, may_go = conversion.nav.calculate_route, threading.Event(), threading.Event()

    async def calculate_route(q):
        is_asked.set()
        await asyncio.to_thread(may_go.wait, 10)  # 그동안 서버는 취소 요청을 처리한다
        return await found(q)
    monkeypatch.setattr(conversion.nav, "calculate_route", calculate_route)
    # 중간에 실패해도 길찾기를 먼저 놓고, 회원 줄을 놓고, 요청이 끝나기를 기다린다
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        try:
            asking = pool.submit(convert, api, g, body, 409, "CALL_NOT_SEARCHING")
            assert is_asked.wait(5), "길찾기까지 가지 않음"
            api("POST", f"/customer/calls/{g.call}/cancellations", g.rep.token, headers=key(), json={"reason": "CHANGE_OF_PLAN", "confirmed_fee_krw": 0})
            before = saved(api, g)
            other.execute("set local lock_timeout = '3s'")
            other.execute("select 1 from members where member_id = %s for update", (g.rep.id,))
            may_go.set()
            asking.result(timeout=5)  # 회원 줄은 아직 other가 쥐고 있다
            other.execute("select 1 from calls where call_id = %s for key share", (g.call,))  # 재예약의 외래 키가 원호출에 거는 잠금
        finally:
            may_go.set()
    assert saved(api, g) == before
    rebooked = rebook(g)
    assert rebooked.status_code == 201, rebooked.json()
    assert api.sql("select call_id from calls where parent_call_id = %s", g.call) == [(rebooked.json()["data"]["call_id"],)]
    assert traces_of(api, g) == (2, 2, 3)


# --- 배차(B)가 쥔 호출

@pytest.fixture
def occupy(api, monkeypatch):
    """배차가 남기는 줄을 직접 넣는다. 제안이 아닌 것을 볼 때는 제안을 끝내 두어, 그 한 가지만으로 거절되는지 본다. 끝나면 모두 푼다."""
    monkeypatch.setattr("test_boarding.numbers", numbers)
    made = []

    def make(g, held_by):
        now, is_open = datetime.now(timezone.utc), held_by == "활성 제안"
        until = now + timedelta(minutes=5)
        zone = add(api, "zones", event_venue_id=add(api, "event_venues", name="잠실종합운동장"), name="A구역", location=point(HERE), status="OPEN")
        bay = add(api, "bays", zone_id=zone, bay_no="1", status="OPEN")
        add(api, "dispatch_pickup_policy", zone_id=zone, pickup_point_id=zone, stop_seconds=60, cutoff_lead_seconds=0, revision=1)
        proposal = add(api, "proposals", pickup_at=until, expires_at=until, status="DRIVER_PENDING" if is_open else "CLOSED",
                       close_reason=None if is_open else "CALL_CANCELED", route_plan=Jsonb({}), entrance="동문")
        made.append(proposal)
        add(api, "offer_parties", proposal_id=proposal, call_id=g.call, solo_est=15000, pooled_est=15000, detour=0, wait=0)
        job = add(api, "dispatch_jobs", job_id=f"job-{g.call}", request_body=Jsonb({}))
        add(api, "dispatch_context", proposal_id=proposal, job_id=job, candidate_id="1", zone_id=zone, held_at=now, secure_by=until, quote_id="q",
            quote_until=until, snapshot=Jsonb({"route_plan": {}, "bay_id": bay}))
        if held_by == "기사 요청":
            driver = make_shift(api)
            [(vehicle,)] = api.sql("select vehicle_id from shifts where shift_id = %s", driver.shift)
            add(api, "driver_requests", proposal_id=proposal, shift_id=driver.shift, driver_id=driver.id, vehicle_id=vehicle, attempt_no=1,
                requested_at=now, expires_at=until)
        elif held_by == "회원 점유":
            add(api, "dispatch_member_holds", member_id=g.rep.id, proposal_id=proposal, call_id=g.call)
        elif held_by == "승차 칸 점유":
            add(api, "reservations", bay_id=bay, proposal_id=proposal, start_at=until, end_at=until + timedelta(minutes=1), seat_count=2, status="HELD",
                expires_at=until)
    yield make
    api.sql("update driver_requests set closed_at = now(), close_reason = 'CALL_CANCELED' where proposal_id = any(%s) and closed_at is null", made)
    api.sql("delete from dispatch_member_holds where proposal_id = any(%s)", made)
    api.sql("update reservations set status = 'RELEASED' where proposal_id = any(%s)", made)
    api.sql("update proposals set status = 'CLOSED', close_reason = 'CALL_CANCELED' where proposal_id = any(%s) and status <> 'CLOSED'", made)


def held(api, g):
    """전환이 건드리면 안 되는 배차의 줄."""
    return [api.sql(f"select t::text from {table} t where proposal_id in (select proposal_id from offer_parties where call_id = %s) order by 1", g.call)
            for table in ("proposals", "offer_parties", "dispatch_context", "driver_requests", "dispatch_member_holds", "reservations")]


@pytest.mark.parametrize("held_by", HELD_BY)
def test_held_call_is_not_converted(api, connected, road, occupy, held_by):
    g = searching(api, 2, has_benefits=True)
    body = agree(estimate(api, g))
    occupy(g, held_by)
    before, asked = (saved(api, g), held(api, g)), len(road.asked)
    estimate(api, g, 409, "CALL_NOT_SEARCHING")
    convert(api, g, body, 409, "CALL_NOT_SEARCHING")
    assert (saved(api, g), held(api, g)) == before and len(road.asked) == asked


@pytest.mark.parametrize("held_by", HELD_BY)
def test_call_held_while_waiting_is_not_converted(api, connected, road, occupy, held_by):
    """처음 확인과 길찾기까지 지난 뒤 배차가 먼저 쥐었다. 잠근 뒤의 판정이 걸러야 한다."""
    g = searching(api, 2, has_benefits=True)
    body = agree(estimate(api, g))
    before, asked = saved(api, g), len(road.asked)
    with ThreadPoolExecutor(1) as pool, connect(api) as other:
        other.execute("select pg_advisory_xact_lock(2, 1)")
        asking = pool.submit(convert, api, g, body, 409, "CALL_NOT_SEARCHING")
        wait_for(api, 1)
        occupy(g, held_by)
        taken = held(api, g)
        other.commit()
        asking.result(timeout=10)
    assert (saved(api, g), held(api, g)) == (before, taken) and len(road.asked) == asked + 1
