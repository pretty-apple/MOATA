from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_call_create import post, ready, together
from test_customer_groups import (
    acceptance, create, invite, key, leave, members, other_conn, person, qualify,
    state, wait_blocked,
)
from test_party_plans import (
    FAR, NEAR, confirm, consent, create as create_plan, edit, latest,
    make_group as make_accepted_group, place, real_engine as real_engine, roads as roads,
)

ORIGIN = place(0, "출발")
DESTINATION = place(NEAR, "대표 하차지")


def make_group(api, mode="EXTERNAL_POOL"):
    rep = qualify(api, person(api))
    group = create(api, rep, body={
        "mode": mode, "origin": ORIGIN, "dropoff": DESTINATION,
        "ready_at": ready(api, minutes=5),
    })
    rep.participant = group["members"][0]["participant_id"]
    return SimpleNamespace(id=group["group_id"], rep=rep, people=[rep])


def invite_guest(api, group):
    guest = qualify(api, person(api))
    guest.invitation = invite(api, group.id, group.rep, guest.phone)["invitation_id"]
    return guest


def accept(api, group, guest):
    body = acceptance(guest, dropoff=place(FAR, "동행 하차지"), is_pool_agreed=True)
    result = api("POST", f"/customer/invitations/{guest.invitation}/responses",
                 guest.token, 200, json=body, headers=key())
    guest.participant = result["participant_id"]
    group.people.append(guest)


def agree(api, group, who, version, status=200, error=None, headers=None):
    return api("POST", f"/customer/groups/{group.id}/pool-consent", who.token,
               status, error, headers=headers or key(),
               json={"route_version": version, "is_pool_agreed": True})


def check_roster(api, group, who, expected):
    roster = members(api, group.id, who)
    assert [m["is_pool_agreed"] for m in roster["members"]] == expected
    return roster["route_version"]


@pytest.mark.parametrize("size", [1, 2])
def test_external_pool_call_through_api(api, size):
    group = make_group(api)
    rep = group.rep
    initial = check_roster(api, group, rep, [False])
    if size == 2:
        agree(api, group, rep, initial)
        guest = invite_guest(api, group)
        assert check_roster(api, group, rep, [True, None]) == initial
        accept(api, group, guest)
        assert check_roster(api, group, guest, [False, True]) > initial
    plan = create_plan(api, group)
    group.route = plan["route_plan_id"]
    version = plan["route_version"]
    for who in group.people:
        shown = latest(api, who, group)
        confirmed = confirm(api, who, group.route, shown["route_version"])
    assert confirmed["status"] == "CONFIRMED"
    body = together(api, group, origin=ORIGIN, destination=DESTINATION)
    post(api, rep, body, 403, "POOL_NOT_ELIGIBLE")
    headers = key()
    for who in reversed(group.people):
        assert agree(api, group, who, version, headers=headers) == {
            "group_id": group.id, "participant_id": who.participant,
            "route_version": version, "is_pool_agreed": True,
        }
        if who is not rep:
            check_roster(api, group, rep, [False, True])
    assert check_roster(api, group, rep, [True] * size) == version
    call = post(api, rep, body)
    assert (call["mode"], call["headcount"], call["status"]) == (
        "EXTERNAL_POOL", size, "REQUESTED")
    before = state(api, group.id)
    agree(api, group, rep, version, 409, "GROUP_ALREADY_REQUESTED")
    agree(api, group, rep, version, 409, "GROUP_ALREADY_REQUESTED", headers)
    assert state(api, group.id) == before


def test_only_the_signed_in_member_can_agree(api):
    group = make_accepted_group(api, NEAR, FAR, mode="EXTERNAL_POOL", agreed=False)
    rep, guest = [qualify(api, who) for who in group.people]
    version = check_roster(api, group, guest, [False, False])
    path = f"/customer/groups/{group.id}/pool-consent"
    body = {"route_version": version, "is_pool_agreed": True}
    for extra in ({"member_id": rep.id}, {"participant_id": rep.participant}):
        api("POST", path, guest.token, 400, "INVALID_REQUEST",
            json={**body, **extra}, headers=key())
    check_roster(api, group, rep, [False, False])
    agree(api, group, guest, version)
    check_roster(api, group, rep, [False, True])
    check_roster(api, group, guest, [False, True])


def test_pool_consent_requires_login_key_version_and_true(api):
    group = make_group(api)
    path = f"/customer/groups/{group.id}/pool-consent"
    body = {"route_version": 1, "is_pool_agreed": True}
    api("POST", path, None, 401, "UNAUTHORIZED", json=body, headers=key())
    api("POST", path, group.rep.token, 400, "INVALID_REQUEST", json=body)
    invalid = [{"is_pool_agreed": True}, {"route_version": 1}]
    invalid.extend({**body, "is_pool_agreed": v} for v in (False, 1, "true", None))
    invalid.extend({**body, "route_version": v} for v in (0, True, "1", 1.5, 2**31))
    for data in invalid:
        api("POST", path, group.rep.token, 400, "INVALID_REQUEST", json=data, headers=key())
    check_roster(api, group, group.rep, [False])


def test_only_accepted_external_pool_members_can_agree(api):
    party = make_group(api, "PARTY_ONLY")
    agree(api, party, party.rep, 1, 403, "POOL_NOT_ELIGIBLE")
    check_roster(api, party, party.rep, [False])
    group = make_group(api)
    guest = invite_guest(api, group)
    agree(api, group, person(api), 1, 403, "NOT_GROUP_MEMBER")
    agree(api, group, guest, 1, 403, "NOT_GROUP_MEMBER")
    check_roster(api, group, group.rep, [False, None])
    accept(api, group, guest)
    headers = key()
    agree(api, group, guest, 2, headers=headers)
    leave(api, group.id, guest.participant, guest)
    agree(api, group, guest, 2, 403, "NOT_GROUP_MEMBER", headers)
    check_roster(api, group, group.rep, [False])


@pytest.mark.parametrize("target, change, error", [
    ("rep", "phone_verified = false", "PHONE_VERIFICATION_REQUIRED"),
    ("rep", "identity_verified = false", "POOL_NOT_ELIGIBLE"),
    ("guest", "phone_verified = false", "POOL_NOT_ELIGIBLE"),
    ("guest", "identity_verified = false", "POOL_NOT_ELIGIBLE"),
    ("guest", "gender = 'MALE'", "POOL_NOT_ELIGIBLE"),
    ("guest", "status = 'SUSPENDED'", "POOL_NOT_ELIGIBLE"),
    ("rep", "terms", "REQUIRED_CONSENT_MISSING"),
])
def test_pool_consent_checks_eligibility(api, target, change, error):
    group = make_group(api)
    guest = invite_guest(api, group)
    accept(api, group, guest)
    if change == "terms":
        consent(api, group.rep, "LOCATION", "REVOKED")
    else:
        who = group.rep if target == "rep" else guest
        api.sql(f"update members set {change} where member_id = %s", who.id)
    before = state(api, group.id)
    agree(api, group, group.rep, 2, 403, error)
    assert state(api, group.id) == before


def test_first_consent_survives_retries_and_plan_creation(api):
    group = make_group(api)
    rep, headers = group.rep, key()
    version = check_roster(api, group, rep, [False])
    agree(api, group, rep, version + 1, 409, "ROUTE_VERSION_CONFLICT", headers)
    check_roster(api, group, rep, [False])
    first = agree(api, group, rep, version, headers=headers)
    saved = state(api, group.id)
    assert saved.people[rep.participant][2] is not None
    assert agree(api, group, rep, version, headers=headers) == first
    assert agree(api, group, rep, version) == first
    agree(api, group, rep, version + 1, 409, "IDEMPOTENCY_KEY_REUSED", headers)
    assert create_plan(api, group)["route_version"] == version
    assert state(api, group.id) == saved


def test_stop_changes_keep_consent_from_invitation(api):
    group = make_group(api, "PARTY_ONLY")
    guest = invite_guest(api, group)
    accept(api, group, guest)
    version = check_roster(api, group, group.rep, [False, True])
    plan = create_plan(api, group)["route_plan_id"]
    for who in group.people:
        confirm(api, who, plan, version)
    edit(api, group, plan, version, group.people[::-1])
    assert check_roster(api, group, group.rep, [False, True]) == version + 1
    assert latest(api, guest, group)["confirmed_count"] == 0


def test_leaving_requires_new_consent_and_route_before_call(api):
    group = make_group(api)
    guest = invite_guest(api, group)
    accept(api, group, guest)
    rep, headers = group.rep, key()
    old = create_plan(api, group)
    version = old["route_version"]
    for who in group.people:
        confirm(api, who, old["route_plan_id"], version)
    agree(api, group, rep, version, headers=headers)
    check_roster(api, group, guest, [True, True])
    leave(api, group.id, guest.participant, guest)
    group.people.remove(guest)
    current = check_roster(api, group, rep, [False])
    assert current > version
    for retry in (headers, key()):
        agree(api, group, rep, version, 409, "ROUTE_VERSION_CONFLICT", retry)
    check_roster(api, group, rep, [False])
    group.route = create_plan(api, group)["route_plan_id"]
    confirm(api, rep, group.route, current)
    agree(api, group, rep, current)
    call = post(api, rep, together(api, group, origin=ORIGIN, destination=DESTINATION))
    assert call["status"] == "REQUESTED"


@pytest.mark.parametrize("first", ["accept", "agree"])
def test_acceptance_races_with_pool_consent(api, first):
    group = make_group(api)
    guest = invite_guest(api, group)
    rep = group.rep
    version = check_roster(api, group, rep, [False, None])
    with ThreadPoolExecutor(2) as pool, other_conn(api) as side:
        side.sql("select 1 from members where member_id = %s for update", rep.id)
        if first == "accept":
            accepting = pool.submit(accept, api, group, guest)
            wait_blocked(api, side)
            agreeing = pool.submit(agree, api, group, rep, version,
                                   409, "ROUTE_VERSION_CONFLICT")
        else:
            agreeing = pool.submit(agree, api, group, rep, version)
            wait_blocked(api, side)
            accepting = pool.submit(accept, api, group, guest)
        wait_blocked(api, side, 2)
        side.conn.rollback()
        accepting.result(10)
        agreeing.result(10)
    assert check_roster(api, group, rep, [False, True]) > version


@pytest.mark.parametrize("is_replay", [False, True])
def test_logout_while_waiting_blocks_pool_consent(api, is_replay):
    group = make_group(api)
    rep, headers = group.rep, key()
    if is_replay:
        agree(api, group, rep, 1, headers=headers)
    before = state(api, group.id)
    with ThreadPoolExecutor(1) as pool, other_conn(api) as side:
        side.sql("select 1 from parties where party_id = %s for update", group.id)
        waiting = pool.submit(agree, api, group, rep, 1, 401, "UNAUTHORIZED", headers)
        wait_blocked(api, side)
        side.sql("update sessions set revoked_at = now() where session_id = %s", rep.session)
        side.conn.commit()
        waiting.result(10)
    assert state(api, group.id) == before


def test_pool_consent_openapi(api):
    spec = api.client.app.openapi()
    path = "/api/v1/customer/groups/{group_id}/pool-consent"
    operation = spec["paths"][path]["post"]
    assert any(p["name"] == "Idempotency-Key" and p["required"]
               for p in operation["parameters"])
    schemas = spec["components"]["schemas"]
    body = schemas["PoolConsentIn"]
    assert set(body["required"]) == {"route_version", "is_pool_agreed"}
    assert body["properties"]["is_pool_agreed"]["const"] is True
    assert body["additionalProperties"] is False
    assert "route_version" in schemas["GroupMembers"]["required"]
    assert "is_pool_agreed" in schemas["ListedMember"]["required"]
