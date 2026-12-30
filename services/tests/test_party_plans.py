"""P06 일행 경로. 실제 HTTP·Postgres와 작은 도로망의 실제 길찾기로 본다. 초대(P05)는 쓰지 않고 수락한 일행을 바로 넣는다.

도로는 동서로 뻗은 2.2km 한 줄이다. 시속 24km로 1km에 150초이고, 지나친 곳으로 돌아가려면 동쪽 끝(2100m)에서 돌아야 한다.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_call_create import as_dispatch, card, ready
from test_customer_groups import READY, add, add_call, key, make_policy, other_conn, person, wait_blocked
from test_nav_engine import at

TERMS = ("SERVICE", "PRIVACY", "LOCATION")
NEAR, FAR = 1000, 2000


@pytest.fixture(scope="module")
def roads(tmp_path_factory):
    path = tmp_path_factory.mktemp("roads") / "roads.osm"
    nodes = "".join(f'<node id="{i}" lat="{lat}" lon="{lng}"/>' for i, (lat, lng) in enumerate((at(-100, 0), at(2100, 0)), 1))
    path.write_text(f'<osm>{nodes}<way id="1"><nd ref="1"/><nd ref="2"/><tag k="highway" v="residential"/></way></osm>')
    return str(path)


@pytest.fixture(autouse=True)
def real_engine(roads, monkeypatch):
    monkeypatch.setenv("NAV_GRAPH_FILE", roads)


def point(east):
    lat, lng = at(east, 0)
    return f"SRID=4326;POINT({lng} {lat})"


def place(east, name):
    lat, lng = at(east, 0)
    return {"name": name, "address": "서울", "lat": lat, "lng": lng}


def consent(api, who, term, action="AGREED", when=None):
    add(api, "consent_events", member_id=who.id, terms_code=term, terms_version="1.0", action=action, occurred_at=when or datetime.now(timezone.utc))


def make_group(api, *spots, mode="PARTY_ONLY", agreed=True):
    """spots는 대표부터 차례로 내리는 곳(동쪽 m)이다. 모두 수락했고 경로는 아직 없다."""
    group = add(api, "parties", party_status="ACTIVE", mode=mode, origin=point(0), origin_name="출발", origin_address="서울", ready_at=READY)
    people = [person(api) for _ in spots]
    for i, (who, east) in enumerate(zip(people, spots)):
        invited = {"invite_channel": "LINK", "invite_expires_at": datetime.now(timezone.utc) + timedelta(days=1)} if i else {}
        who.participant = add(api, "party_members", party_id=group, member_id=who.id, role="MEMBER" if i else "REPRESENTATIVE", invite_status="ACCEPTED",
                              invite_seq=i + 1, dropoff=point(east), dropoff_name=f"{east}m", dropoff_address="서울", **invited)
        for term in TERMS if agreed else ():
            consent(api, who, term)
    return SimpleNamespace(id=group, people=people, rep=people[0])


def create(api, g, status=201, error=None, who=None, limit=10, headers=None):
    return api("POST", "/customer/route-plans", (who or g.rep).token, status, error, headers=headers or key(),
               json={"group_id": g.id, "taxi_type": "MEDIUM", "detour_limit_minutes": limit})


def edit(api, g, plan, version, order=None, status=200, error=None, who=None, headers=None):
    body = {"route_version": version, **({"is_reset": True} if order is None else {"participant_ids": [p.participant for p in order], "is_reset": False})}
    return api("PATCH", f"/customer/route-plans/{plan}/stops", (who or g.rep).token, status, error, headers=headers or key(), json=body)


def confirm(api, who, plan, version, status=200, error=None, headers=None):
    return api("POST", f"/customer/route-plans/{plan}/confirmations", who.token, status, error, headers=headers or key(), json={"route_version": version})


def latest(api, who, g, status=200, error=None):
    return api("GET", f"/customer/groups/{g.id}/route-plan", who.token, status, error)


def read(api, who, plan, status=200, error=None):
    return api("GET", f"/customer/route-plans/{plan}", who.token, status, error)


def saved(api, g):
    """실패한 요청이 하나도 바꾸지 않아야 하는 것."""
    return (api.sql("select p::text from parties p where party_id = %s", g.id),
            api.sql("select m::text from party_members m where party_id = %s order by participant_id", g.id),
            api.sql("select r::text from route_plans r where party_id = %s order by route_plan_id", g.id))


def confirmed_group(api, *spots):
    g = make_group(api, *(spots or (NEAR, FAR)))
    g.plan = create(api, g)["route_plan_id"]
    for who in g.people:
        confirm(api, who, g.plan, 1)
    return g


def call_body(api, g):
    for who in g.people:
        who.card = card(api, who)
        api.sql("update party_members set method_id = %s where participant_id = %s", who.card, who.participant)
    return {"mode": "PARTY_ONLY", "group_id": g.id, "route_plan_id": g.plan, "origin": place(0, "출발"), "destination": place(NEAR, f"{NEAR}m"),
            "taxi_type": "MEDIUM", "headcount": len(g.people), "ready_at": ready(api), "wait_limit_minutes": 15, "payment_type": "CARD", "method_id": g.rep.card}


def call(api, g, body, status=201, error=None):
    return api("POST", "/customer/calls", g.rep.token, status, error, json=body, headers=key())


# ---- 만들기와 조회


def test_creates_a_route_with_the_real_engine_and_fares(api):
    from core.http import utc_z
    from fares.estimates import FareRule, Leg, Party, quote_alone
    g = make_group(api, NEAR, FAR)
    rep, member = g.people
    made = create(api, g)
    rule = FareRule.model_validate(api.sql("select fare_rule from fare_policies where region = '서울' and fare_rule <> '{}' and valid_from <= now()"
                                           " and (valid_to is null or valid_to > now()) order by valid_from desc, version desc limit 1")[0][0])
    ids = [rep.participant, member.participant]
    quote = quote_alone(Party(g.id, rule, [Leg(1000, 150, tuple(ids)), Leg(1000, 150, (ids[1],))], ids, None), "MEDIUM", READY)["parties"][0]
    share = {s["participant_id"]: s["estimate_krw"] for s in quote["shares"]}
    assert made == {
        "route_plan_id": made["route_plan_id"], "status": "DRAFT", "route_version": 1, "is_recommended": True, "duration_seconds": 300,
        "total_fare_estimate_krw": quote["solo_estimate_krw"], "my_fare_estimate_krw": share[ids[0]],
        "stops": [{"sequence": i, "participant_ids": [who], "name": f"{east}m", "arrive_at": utc_z(READY + timedelta(seconds=seconds)),
                   "detour_seconds": 0, "fare_estimate_krw": share[who]}
                  for i, (who, east, seconds) in enumerate(((ids[0], NEAR, 150), (ids[1], FAR, 300)), 1)]}
    assert read(api, rep, made["route_plan_id"]) == made
    assert latest(api, rep, g) == {**made, "my_confirmed": False, "confirmed_count": 0, "total_count": 2, "can_edit_stops": True}
    assert read(api, member, made["route_plan_id"])["my_fare_estimate_krw"] == share[ids[1]]
    assert sum(share.values()) == made["total_fare_estimate_krw"]


def test_shared_dropoff_gives_each_viewer_only_their_own_share(api):
    """같은 곳에서 내리는 사람의 몫은 정차 합계에서 나눠 보이지 않고, 저장한 답에도 개인별 내역이 없다."""
    g, headers = make_group(api, NEAR, FAR, FAR), key()
    made = create(api, g, headers=headers)
    assert sorted(made["stops"][1]["participant_ids"]) == sorted(p.participant for p in g.people[1:])
    views = [latest(api, who, g) for who in g.people]
    assert sum(v["my_fare_estimate_krw"] for v in views) == made["total_fare_estimate_krw"]
    assert views[1]["my_fare_estimate_krw"] + views[2]["my_fare_estimate_krw"] == made["stops"][1]["fare_estimate_krw"]
    [(response,)] = api.sql("select response::text from idempotency_keys where user_id = %s", g.rep.id)
    assert "_amounts_krw" not in response and "_amounts_krw" not in str([made, views])


def test_access(api):
    g, stranger = make_group(api, NEAR, FAR), person(api)
    member = g.people[1]
    create(api, g, 403, "NOT_GROUP_REPRESENTATIVE", who=member)
    create(api, g, 403, "NOT_GROUP_REPRESENTATIVE", who=stranger)
    latest(api, g.rep, g, 404, "ROUTE_PLAN_NOT_FOUND")
    latest(api, stranger, g, 403, "NOT_GROUP_MEMBER")
    latest(api, stranger, SimpleNamespace(id="pty_none"), 404, "GROUP_NOT_FOUND")
    plan = create(api, g)["route_plan_id"]
    before = saved(api, g)
    read(api, stranger, plan, 403, "NOT_GROUP_MEMBER")
    read(api, stranger, "rtp_none", 404, "ROUTE_PLAN_NOT_FOUND")
    confirm(api, stranger, plan, 1, 403, "NOT_GROUP_MEMBER")
    edit(api, g, plan, 1, g.people[::-1], 403, "NOT_GROUP_REPRESENTATIVE", who=member)
    create(api, g, 409, "ROUTE_VERSION_CONFLICT")  # 같은 버전의 경로를 또 만들지 않는다
    assert saved(api, g) == before


def test_needs_login_and_key(api):
    g = make_group(api, NEAR, FAR)
    body = {"group_id": g.id, "taxi_type": "MEDIUM", "detour_limit_minutes": 10}
    for method, path in [("POST", "/customer/route-plans"), ("GET", "/customer/route-plans/x"), ("PATCH", "/customer/route-plans/x/stops"),
                         ("POST", "/customer/route-plans/x/confirmations"), ("GET", f"/customer/groups/{g.id}/route-plan")]:
        api(method, path, None, 401, "UNAUTHORIZED", headers=key())
    api("POST", "/customer/route-plans", g.rep.token, 400, "INVALID_REQUEST", json=body)
    for change in ({"taxi_type": "LARGE"}, {"detour_limit_minutes": 5}, {"detour_limit_minutes": "10"}, {"group_id": " "}, {"extra": 1}):
        api("POST", "/customer/route-plans", g.rep.token, 400, "INVALID_REQUEST", json={**body, **change}, headers=key())


@pytest.mark.parametrize("mode, size, is_full", [("PARTY_ONLY", 3, False), ("PARTY_ONLY", 4, True), ("EXTERNAL_POOL", 2, False), ("EXTERNAL_POOL", 3, True)])
def test_party_size(api, mode, size, is_full):
    g = make_group(api, *[FAR] * size, mode=mode)
    create(api, g, *((409, "GROUP_FULL") if is_full else ()))


@pytest.mark.parametrize("who", [0, 1])
@pytest.mark.parametrize("history, is_agreed", [
    ([], False), ([("REVOKED", 1)], False), ([("AGREED", 0), ("REVOKED", 1)], False), ([("REVOKED", 0), ("AGREED", 1)], True),
    ([("AGREED", 1), ("REVOKED", 1)], False), ([("REVOKED", 1), ("AGREED", 1)], False)])
def test_everyone_needs_the_latest_consent(api, who, history, is_agreed):
    """마지막 이력만 본다. 같은 시각에 동의와 철회가 함께 있으면 넣은 순서와 상관없이 동의가 아니다."""
    g, start = make_group(api, NEAR, FAR, agreed=False), datetime.now(timezone.utc) - timedelta(hours=1)
    for i, person_ in enumerate(g.people):
        for term in TERMS:
            events = history if (i, term) == (who, "LOCATION") else [("AGREED", 0)]
            for action, minute in events:
                consent(api, person_, term, action, start + timedelta(minutes=minute))
    before = saved(api, g)
    if is_agreed:
        create(api, g)
    else:
        create(api, g, 403, "REQUIRED_TERMS_NOT_AGREED")
        assert saved(api, g) == before


def test_everyone_needs_a_verified_phone(api):
    g = make_group(api, NEAR, FAR)
    api.sql("update members set phone_verified = false where member_id = %s", g.people[1].id)
    create(api, g, 403, "PHONE_VERIFICATION_REQUIRED")


def test_engine_failures(api, monkeypatch):
    g = make_group(api, NEAR, FAR)
    before = saved(api, g)
    with monkeypatch.context() as patch:
        patch.setenv("NAV_GRAPH_FILE", "/none/roads.osm")
        create(api, g, 503, "ROUTE_UNAVAILABLE")
    assert saved(api, g) == before
    api.sql("update party_members set dropoff = 'SRID=4326;POINT(127.0 37.9)' where participant_id = %s", g.people[1].participant)
    create(api, g, 422, "OUT_OF_SERVICE_AREA")


# ---- 순서 변경과 확인


def test_edit_and_reset_keep_the_id_and_clear_confirmations(api):
    g = make_group(api, NEAR, FAR)
    rep, member = g.people
    plan = create(api, g)["route_plan_id"]
    for who in g.people:
        confirm(api, who, plan, 1)
    changed = edit(api, g, plan, 1, [member, rep])
    # 2000m에 먼저 갔다가 동쪽 끝에서 돌아 1000m로 온다
    assert (changed["route_plan_id"], changed["status"], changed["route_version"], changed["is_recommended"], changed["duration_seconds"]) == (
        plan, "DRAFT", 2, False, 480)
    assert [(s["participant_ids"], s["detour_seconds"]) for s in changed["stops"]] == [([member.participant], 0), ([rep.participant], 330)]
    now = latest(api, member, g)
    assert (now["route_version"], now["my_confirmed"], now["confirmed_count"], now["total_count"]) == (2, False, 0, 2)
    before = saved(api, g)
    edit(api, g, plan, 1, [rep, member], 409, "ROUTE_VERSION_CONFLICT")
    confirm(api, member, plan, 1, 409, "ROUTE_VERSION_CONFLICT")
    for wrong in ([rep], [rep, rep], [rep, member, SimpleNamespace(participant="ptc_none")]):
        edit(api, g, plan, 2, wrong, 400, "INVALID_REQUEST")
    assert saved(api, g) == before
    back = edit(api, g, plan, 2)
    assert (back["route_plan_id"], back["route_version"], back["is_recommended"], back["duration_seconds"]) == (plan, 3, True, 300)
    assert api.sql("select route_version from parties where party_id = %s", g.id) == [(3,)]


def test_edit_keeps_the_limit_of_the_route(api):
    g = make_group(api, NEAR, FAR)
    plan = create(api, g, limit=3)["route_plan_id"]
    before = saved(api, g)
    edit(api, g, plan, 1, g.people[::-1], 422, "DETOUR_LIMIT_EXCEEDED")
    assert saved(api, g) == before


@pytest.mark.parametrize("mode, spots", [("EXTERNAL_POOL", (NEAR, FAR)), ("PARTY_ONLY", (FAR, FAR))])
def test_order_that_cannot_change(api, mode, spots):
    g = make_group(api, *spots, mode=mode)
    plan = create(api, g)["route_plan_id"]
    edit(api, g, plan, 1, g.people[::-1], 409, "ROUTE_NOT_EDITABLE")


@pytest.mark.parametrize("mode, spots, is_editable", [
    ("PARTY_ONLY", (NEAR, FAR), True), ("PARTY_ONLY", (NEAR, FAR, FAR), True), ("PARTY_ONLY", (FAR, FAR), False), ("PARTY_ONLY", (FAR,), False),
    ("EXTERNAL_POOL", (NEAR, FAR), False)])
def test_latest_route_tells_only_the_representative_to_edit(api, mode, spots, is_editable):
    """최신 조회의 can_edit_stops는 순서 변경의 결과와 같고, 확정한 뒤에도 바꿀 수 있다. 다른 답에는 이 값이 없다."""
    g = make_group(api, *spots, mode=mode)
    made = create(api, g)
    plan, expected = made["route_plan_id"], [is_editable] + [False] * (len(spots) - 1)

    def flags():
        return [latest(api, who, g)["can_edit_stops"] for who in g.people]
    assert flags() == expected
    answers = [made, read(api, g.rep, plan), *(confirm(api, who, plan, 1) for who in g.people)]
    assert answers[-1]["status"] == "CONFIRMED" and flags() == expected
    if is_editable:
        answers.append(edit(api, g, plan, 1, g.people[::-1]))
        now = latest(api, g.rep, g)
        assert (now["route_version"], now["status"], now["confirmed_count"], now["can_edit_stops"]) == (2, "DRAFT", 0, True)
    else:
        edit(api, g, plan, 1, g.people[::-1], 409, "ROUTE_NOT_EDITABLE")
    assert all("can_edit_stops" not in answer for answer in answers)


@pytest.mark.parametrize("status", ["REQUESTED", "COMPLETED", "CANCELED"])
def test_latest_route_is_not_editable_after_any_call(api, status):
    """끝난 호출도 접수한 이력이다."""
    g = confirmed_group(api)
    assert latest(api, g.rep, g)["can_edit_stops"] is True
    add_call(api, g.id, status)
    before = saved(api, g)
    assert latest(api, g.rep, g)["can_edit_stops"] is False
    edit(api, g, g.plan, 1, g.people[::-1], 409, "ROUTE_NOT_EDITABLE")
    assert saved(api, g) == before


@pytest.mark.parametrize("change, status, error", [
    ("phone", 403, "PHONE_VERIFICATION_REQUIRED"), ("terms", 403, "REQUIRED_TERMS_NOT_AGREED"),
    ("origin", 400, "INVALID_REQUEST"), ("dropoff", 409, "ROUTE_NOT_EDITABLE")])
def test_latest_route_is_not_editable_when_the_edit_would_be_refused(api, change, status, error):
    g = make_group(api, NEAR, FAR)
    plan, member = create(api, g)["route_plan_id"], g.people[1]
    assert latest(api, g.rep, g)["can_edit_stops"] is True
    if change == "phone":
        api.sql("update members set phone_verified = false where member_id = %s", member.id)
    elif change == "terms":
        consent(api, member, "LOCATION", "REVOKED")
    elif change == "origin":
        api.sql("update parties set origin = null where party_id = %s", g.id)
    else:  # 저장된 정차는 두 곳이지만 지금은 같은 곳에서 내린다
        api.sql("update party_members set dropoff = %s where participant_id = %s", point(NEAR), member.participant)
    before = saved(api, g)
    assert latest(api, g.rep, g)["can_edit_stops"] is False
    edit(api, g, plan, 1, g.people[::-1], status, error)
    if change == "dropoff":
        edit(api, g, plan, 1, status=409, error="ROUTE_NOT_EDITABLE")
    assert saved(api, g) == before


def test_everyone_confirms_for_themselves_and_pool_consent_stays_separate(api):
    g = make_group(api, NEAR, FAR, mode="EXTERNAL_POOL")
    rep, member = g.people
    plan = create(api, g)["route_plan_id"]
    assert confirm(api, member, plan, 1)["status"] == "DRAFT"
    assert [(v["my_confirmed"], v["confirmed_count"]) for v in (latest(api, rep, g), latest(api, member, g))] == [(False, 1), (True, 1)]
    assert confirm(api, member, plan, 1)["status"] == "DRAFT"  # 다시 눌러도 한 명이다
    assert confirm(api, rep, plan, 1)["status"] == "CONFIRMED"
    now = latest(api, member, g)
    assert (now["status"], now["confirmed_count"]) == ("CONFIRMED", 2)
    assert api.sql("select count(*) from party_members where party_id = %s and pool_consent_at is not null", g.id) == [(0,)]


def test_two_members_confirm_the_same_version_concurrently(api):
    g = make_group(api, NEAR, FAR)
    plan = create(api, g)["route_plan_id"]
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from parties where party_id = %s for update", g.id)
        pending = [pool.submit(confirm, api, who, plan, 1) for who in g.people]
        wait_blocked(api, side, 2)
        side.conn.rollback()
        assert {result.result(10)["status"] for result in pending} == {"DRAFT", "CONFIRMED"}
    for who in g.people:
        now = latest(api, who, g)
        assert (now["route_version"], now["status"], now["confirmed_count"], now["my_confirmed"]) == (1, "CONFIRMED", 2, True)


# ---- 다시 보내기


def test_same_key_gives_the_first_answer_while_it_is_current(api):
    g, headers = make_group(api, NEAR, FAR), key()
    with ThreadPoolExecutor(3) as pool:
        first, *again = pool.map(lambda _: create(api, g, headers=headers), range(3))
    assert again == [first] * 2 and api.sql("select count(*) from route_plans where party_id = %s", g.id) == [(1,)]
    create(api, g, 409, "IDEMPOTENCY_KEY_REUSED", limit=6, headers=headers)
    plan, member, edited, checked = first["route_plan_id"], g.people[1], key(), key()
    confirm(api, member, plan, 1, headers=checked)
    confirm(api, member, plan, 1, headers=checked)
    changed = edit(api, g, plan, 1, g.people[::-1], headers=edited)
    before = saved(api, g)
    assert edit(api, g, plan, 1, g.people[::-1], headers=edited) == changed
    # 버전이 바뀐 뒤에는 앞의 답을 다시 주지 않고, 확인도 되살리지 않는다
    create(api, g, 409, "ROUTE_VERSION_CONFLICT", headers=headers)
    confirm(api, member, plan, 1, 409, "ROUTE_VERSION_CONFLICT", checked)
    assert saved(api, g) == before


def test_replay_checks_permission_again(api):
    g, made, checked = make_group(api, NEAR, FAR), key(), key()
    rep, member = g.people
    plan = create(api, g, headers=made)["route_plan_id"]
    confirm(api, member, plan, 1, headers=checked)
    api.sql("update party_members set invite_status = 'CANCELED' where participant_id = %s", member.participant)
    confirm(api, member, plan, 1, 403, "NOT_GROUP_MEMBER", checked)
    api.sql("update party_members set invite_status = 'ACCEPTED' where participant_id = %s", member.participant)
    api.sql("update party_members set invite_status = 'CANCELED' where participant_id = %s", rep.participant)
    create(api, g, 403, "NOT_GROUP_REPRESENTATIVE", headers=made)


@pytest.mark.parametrize("change", ["revoked_at = now()", "expires_at = now()"])
@pytest.mark.parametrize("is_replay", [False, True])
def test_session_is_checked_again_after_waiting(api, is_replay, change):
    g, headers = make_group(api, NEAR, FAR), key()
    if is_replay:
        create(api, g, headers=headers)
    before = saved(api, g)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", g.rep.id)
        waiting = pool.submit(create, api, g, 401, "UNAUTHORIZED", headers=headers)
        wait_blocked(api, side)
        side.sql(f"update sessions set {change} where session_id = %s", g.rep.session)
        side.conn.commit()
        waiting.result(10)
    assert saved(api, g) == before


# ---- 경합과 호출 접수


def test_two_creates_leave_one_route(api):
    g = make_group(api, NEAR, FAR)

    def go(_):
        res = api.client.post("/api/v1/customer/route-plans", headers={"Authorization": f"Bearer {g.rep.token}", **key()},
                              json={"group_id": g.id, "taxi_type": "MEDIUM", "detour_limit_minutes": 10})
        return res.status_code, res.json()["error"]
    with ThreadPoolExecutor(3) as pool:
        assert sorted(pool.map(go, range(3)), key=str) == [(201, None)] + [(409, "ROUTE_VERSION_CONFLICT")] * 2
    assert api.sql("select count(*) from route_plans where party_id = %s", g.id) == [(1,)]


def test_group_changed_while_calculating(api):
    g = make_group(api, NEAR, FAR)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("update parties set route_version = route_version + 1 where party_id = %s", g.id)
        waiting = pool.submit(create, api, g, 409, "ROUTE_VERSION_CONFLICT")
        wait_blocked(api, side)
        side.conn.commit()
        waiting.result(10)
    assert api.sql("select 1 from route_plans where party_id = %s", g.id) == []


def test_confirmed_route_is_accepted_by_the_call(api):
    g = confirmed_group(api)
    data = call(api, g, call_body(api, g))
    assert api.sql("select route_plan_id, mode from calls where call_id = %s", data["call_id"]) == [(g.plan, "PARTY_ONLY")]
    before = saved(api, g)
    edit(api, g, g.plan, 1, g.people[::-1], 409, "ROUTE_NOT_EDITABLE")
    confirm(api, g.people[1], g.plan, 1, 409, "ROUTE_NOT_EDITABLE")
    assert saved(api, g) == before


def handoff(api, call_id):
    """접수가 끝난 호출을 배차처럼 다른 연결에서 읽는다."""
    from dispatch import party_inputs
    return as_dispatch(api, lambda conn: party_inputs.read_for_call(conn, call_id))


def is_unchanged(api, found):
    from dispatch import party_inputs
    return as_dispatch(api, lambda conn: party_inputs.is_unchanged(conn, found))


def test_dispatch_reads_the_reordered_route_of_the_call(api):
    """순서를 뒤집어 다시 확인한 최신 버전으로 접수하면, 추천 순서가 아니라 저장된 순서를 그대로 읽는다."""
    g = confirmed_group(api)
    rep, member = g.people
    assert edit(api, g, g.plan, 1, [member, rep])["route_version"] == 2
    for who in g.people:
        confirm(api, who, g.plan, 2)
    call_id = call(api, g, call_body(api, g))["call_id"]
    before = saved(api, g)
    found = handoff(api, call_id)
    assert {k: v for k, v in found.items() if k != "basis"} == {
        "outcome": "READY", "reason": None, "call_id": call_id, "party_id": g.id, "route_plan_id": g.plan, "route_version": 2, "rep_id": rep.participant,
        "stops": [{"sequence": 1, "participant_ids": [member.participant]}, {"sequence": 2, "participant_ids": [rep.participant]}],
        "dropoff_ids": {member.participant: "STOP-1", rep.participant: "STOP-2"}}
    assert is_unchanged(api, found) is True and saved(api, g) == before


def test_dispatch_keeps_riders_who_share_a_dropoff(api):
    g = confirmed_group(api, NEAR, FAR, FAR)
    rep, *others = (p.participant for p in g.people)
    found = handoff(api, call(api, g, call_body(api, g))["call_id"])
    assert (found["outcome"], found["rep_id"], [s["sequence"] for s in found["stops"]]) == ("READY", rep, [1, 2])
    assert [sorted(s["participant_ids"]) for s in found["stops"]] == [[rep], sorted(others)]
    assert found["dropoff_ids"] == {rep: "STOP-1", **dict.fromkeys(others, "STOP-2")}
    assert is_unchanged(api, found) is True


@pytest.mark.parametrize("change, reason", [
    ("update calls set route_plan_id = null where party_id = %s", "DATA_MISSING"),
    ("update parties set route_version = route_version + 1 where party_id = %s", "ROUTE_VERSION_CHANGED"),
    ("update party_members set confirmed_route_version = null where role = 'MEMBER' and party_id = %s", "NOT_CONFIRMED"),
    ("update party_members set invite_status = 'CANCELED' where role = 'MEMBER' and party_id = %s", "HEADCOUNT_MISMATCH"),
    ("update call_conditions set headcount = 3 where call_id = (select call_id from calls where party_id = %s)", "HEADCOUNT_MISMATCH")])
def test_dispatch_holds_a_call_whose_route_no_longer_fits(api, change, reason):
    """접수 뒤에는 API로 바꿀 수 없으므로, 어긋난 자료를 직접 만들어 본다."""
    g = confirmed_group(api)
    call_id = call(api, g, call_body(api, g))["call_id"]
    found = handoff(api, call_id)
    assert found["outcome"] == "READY"
    api.sql(change, g.id)
    held = handoff(api, call_id)
    assert (held["outcome"], held["reason"]) == ("HELD", reason) and "stops" not in held
    assert is_unchanged(api, found) is False


def test_unconfirmed_route_is_refused_by_the_call(api):
    g = make_group(api, NEAR, FAR)
    g.plan = create(api, g)["route_plan_id"]
    confirm(api, g.rep, g.plan, 1)
    call(api, g, call_body(api, g), 409, "ROUTE_VERSION_CONFLICT")


def test_call_comes_first(api):
    """접수가 먼저 일행을 잡으면 순서 변경은 끝나기를 기다렸다가 거절된다."""
    g, policy = confirmed_group(api), make_policy(api)
    before = saved(api, g)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        add_call(side, g.id, policy=policy)
        waiting = pool.submit(edit, api, g, g.plan, 1, g.people[::-1], 409, "ROUTE_NOT_EDITABLE")
        wait_blocked(api, side)
        side.conn.commit()
        waiting.result(10)
    assert saved(api, g) == before


def test_edit_comes_first(api):
    """순서 변경이 일행을 잡고 있으면 접수는 기다리고, 끝난 뒤에는 확인이 풀린 경로라 거절된다. 서로 기다리다 멈추지 않는다."""
    g = confirmed_group(api)
    body = call_body(api, g)
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", g.rep.id)  # 변경을 일행 잠금 뒤에 세워 둔다
        editing = pool.submit(edit, api, g, g.plan, 1, g.people[::-1])
        wait_blocked(api, side)
        calling = pool.submit(call, api, g, body, 409, "ROUTE_VERSION_CONFLICT")
        wait_blocked(api, side, 2)
        side.conn.rollback()
        assert editing.result(10)["route_version"] == 2
        calling.result(10)
    assert api.sql("select 1 from calls where party_id = %s", g.id) == []
