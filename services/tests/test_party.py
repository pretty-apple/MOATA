from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from core.http import ApiError
from party.routes import Rider, RouteError, evaluate, freeze_costs, recommend, reorder
from party.service import RECHECKS, Acceptance, Dropoff, Invitation, Member, Party, PartyService

NOW = datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc)
TTL = timedelta(minutes=10)
COSTS = {("O", "A"): 300, ("O", "B"): 120, ("A", "B"): 90, ("B", "A"): 330}
A = Dropoff("A", "가역", "서울 가로 1", 37.51, 127.01)
B = Dropoff("B", "나역", "서울 나로 2", 37.52, 127.02)
INVITED = Invitation("i1", "x", NOW + TTL)


class Clock:
    def __init__(self):
        self.at = NOW

    def __call__(self):
        return self.at


class Passing:
    """시험 전용. 실제 인증·결제가 연결된 것이 아니다."""

    def may_invite(self, representative_id, invitee_id):
        return True

    def is_phone_verified(self, member_id):
        return True

    def has_required_consents(self, member_id):
        return True

    def is_own_dropoff(self, member_id, dropoff):
        return True

    def is_payment_ready(self, member_id, method_id):
        return True


def group(*others, **changes):
    members = (Member("rep", A), *others)
    return Party(**{"group_id": "g1", "representative_id": "rep", "origin_id": "O", "members": members, **changes})


def make(party=None, checks=None, costs=COSTS, clock=None):
    return PartyService([party or group()], invite_ttl=TTL, checks=checks or Passing(), costs=costs, now=clock or Clock())


def accept(dropoff=B, method_id="pay-1", is_pool_agreed=False, is_mixed_agreed=False):
    return Acceptance(dropoff, method_id, is_pool_agreed, is_mixed_agreed)


def invite(service, who="guest", key=None):
    return service.invite("rep", "g1", who, key or f"invite-{who}")["invitation_id"]


def refused(code):
    return pytest.raises(ApiError, match=f"^{code}$")


def blocked(code):
    return pytest.raises(RouteError, match=f"^{code}$")


def riders(*stops, parties=None, limits=None):
    parties, limits = parties or ["p"] * len(stops), limits or [None] * len(stops)
    return [Rider(f"m{i}", party, stop, limit) for i, (stop, party, limit) in enumerate(zip(stops, parties, limits))]


# 경로 계산

@pytest.mark.parametrize("limit, order, total", [(300, ("A", "B"), 390), (180, ("B", "A"), 450)])
def test_shortest_order_within_limit(limit, order, total):
    route = recommend("O", riders("A", "B"), COSTS, limit)
    assert (route.order, route.total_seconds) == (order, total)


def test_no_order_within_limit():
    with blocked("ROUTE_NOT_FEASIBLE"):
        recommend("O", riders("A", "B"), COSTS, 149)


def test_personal_limit_of_one_of_two_at_the_same_stop_blocks_first_order():
    people = riders("A", "B", "B", limits=[None, None, 269])
    with blocked("DETOUR_LIMIT"):
        evaluate("O", people, COSTS, 300, ("A", "B"))
    assert recommend("O", people, COSTS, 300).order == ("B", "A")


def test_common_limit_applies_even_if_personal_limit_is_longer():
    with blocked("ROUTE_NOT_FEASIBLE"):
        recommend("O", riders("A", "B", limits=[9999, 9999]), COSTS, 149)


def test_same_id_is_one_stop_but_times_are_personal():
    route = recommend("O", riders("A", "B", "B"), COSTS, 300)
    assert [(s.sequence, s.stop_id, s.arrival_seconds, s.member_ids) for s in route.stops] == [(1, "A", 300, ("m0",)), (2, "B", 390, ("m1", "m2"))]
    assert [(t.member_id, t.arrival_seconds, t.direct_seconds, t.detour_seconds) for t in route.times] == [
        ("m0", 300, 300, 0), ("m1", 390, 120, 270), ("m2", 390, 120, 270)]


def test_detour_is_never_negative():
    route = evaluate("O", riders("A", "B"), {**COSTS, ("O", "B"): 500}, 0, ("A", "B"))
    assert [t.detour_seconds for t in route.times] == [0, 0]


def test_tie_goes_to_stop_id_order():
    even = {("O", "A"): 100, ("O", "B"): 100, ("A", "B"): 50, ("B", "A"): 50}
    assert recommend("O", riders("B", "A"), even, 300).order == ("A", "B")


def test_single_stop_needs_only_one_cost():
    route = recommend("O", riders("A", "A"), {("O", "A"): 300}, 0)
    assert (route.order, route.total_seconds) == (("A",), 300)


@pytest.mark.parametrize("leg", list(COSTS))
def test_any_missing_cost_blocks(leg):
    with blocked("ROUTE_COST_MISSING"):
        recommend("O", riders("A", "B"), {k: v for k, v in COSTS.items() if k != leg}, 300)


@pytest.mark.parametrize("bad", [-1, True, False, 1.5, None, "90"])
def test_bad_cost_blocks(bad):
    costs = {**COSTS, ("A", "B"): bad}
    with blocked("ROUTE_COST_INVALID"):
        freeze_costs(costs)
    with blocked("ROUTE_COST_INVALID"):
        recommend("O", riders("A", "B"), costs, 300)


def test_cost_table_does_not_change():
    source = dict(COSTS)
    table = freeze_costs(source)
    source["O", "A"] = 1
    assert table["O", "A"] == 300
    with pytest.raises(TypeError):
        table["O", "A"] = 1


@pytest.mark.parametrize("parties", [["p", "q"], ["p", "p", "q"], ["p", "p", "p"]])
def test_allowed_sizes(parties):
    assert recommend("O", riders(*"ABB"[:len(parties)], parties=parties), COSTS, 300).order == ("A", "B")


@pytest.mark.parametrize("parties", [[], ["p", "q", "r"], ["p", "p", "q", "q"], ["p", "p", "p", "q"]])
def test_other_sizes_are_blocked(parties):
    with blocked("RIDERS_INVALID"):
        recommend("O", riders(*"ABBB"[:len(parties)], parties=parties), COSTS, 300)


def test_only_party_routes_with_two_stops_can_be_reordered():
    assert reorder("O", riders("A", "B"), COSTS, 300, ("B", "A")).total_seconds == 450
    for people in (riders("A", "B", parties=["p", "q"]), riders("A", "A")):
        with blocked("ROUTE_NOT_EDITABLE"):
            reorder("O", people, COSTS, 300, ("B", "A"))


@pytest.mark.parametrize("order", [("A",), ("A", "A"), ("A", "B", "B"), ("A", "C")])
def test_order_must_be_a_full_permutation(order):
    with blocked("ROUTE_ORDER_INVALID"):
        reorder("O", riders("A", "B"), COSTS, 300, order)


# 초대와 응답

def test_accept_adds_member_once_and_invalidates():
    service = make(group(is_confirmed=True))
    service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    service._parties["g1"] = replace(service.snapshot("g1"), is_confirmed=True)
    result = service.respond("guest", invite(service), "ACCEPTED", "k", accept())
    party = service.snapshot("g1")
    assert (result["status"], result["accepted_count"], result["group_version"]) == ("ACCEPTED", 2, 2)
    assert (party.version, party.plan, party.is_confirmed, party.rechecks) == (2, None, False, RECHECKS)


def test_snapshot_is_immutable():
    with pytest.raises(FrozenInstanceError):
        make().snapshot("g1").version = 9


def test_last_seat_goes_to_only_one_of_two():
    barrier = Barrier(2, timeout=10)

    class Together(Passing):
        def is_payment_ready(self, member_id, method_id):
            barrier.wait()  # 둘 다 자리가 남은 것을 본 뒤에 저장하러 간다
            return True

    service = make(group(Member("friend", B)), checks=Together())
    ids = {who: invite(service, who) for who in ("x", "y")}

    def take(who):
        try:
            return service.respond(who, ids[who], "ACCEPTED", f"k-{who}", accept())["status"]
        except ApiError as e:
            return e.error

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(take, ids)) == ["ACCEPTED", "GROUP_FULL"]
    party = service.snapshot("g1")
    assert (party.version, len(party.members)) == (2, 3)
    assert sorted(i.status for i in party.invitations) == ["ACCEPTED", "PENDING"]


def test_same_key_at_the_same_time_is_applied_once():
    barrier = Barrier(2, timeout=10)

    class Together(Passing):
        def is_payment_ready(self, member_id, method_id):
            barrier.wait()
            return True

    service = make(checks=Together())
    invitation_id = invite(service)
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(lambda _: service.respond("guest", invitation_id, "ACCEPTED", "k", accept()), range(2))
    assert first == second
    assert service.snapshot("g1").version == 2


def test_pending_invitations_do_not_take_seats():
    service = make(group(Member("friend", B)))
    for who in ("x", "y", "z"):
        invite(service, who)
    assert service.members("rep", "g1")["accepted_count"] == 2


def test_full_party_cannot_invite():
    service = make(group(Member("x", B), Member("y", B)))
    with refused("GROUP_FULL"):
        invite(service)


@pytest.mark.parametrize("who, code", [("rep", "CANNOT_INVITE_SELF"), ("friend", "ALREADY_MEMBER")])
def test_cannot_invite_self_or_member(who, code):
    with refused(code):
        invite(make(group(Member("friend", B))), who)


def test_duplicate_invitation_until_declined_or_expired():
    clock = Clock()
    service = make(clock=clock)
    first = invite(service)
    with refused("INVITATION_EXISTS"):
        invite(service, key="again")
    service.respond("guest", first, "DECLINED", "no")
    invite(service, key="after-decline")
    clock.at += TTL
    invite(service, key="after-expiry")


def test_only_representative_invites_and_writes():
    service = make(group(Member("friend", B)))
    for work in (lambda: service.invite("friend", "g1", "x", "k"), lambda: service.create_route_plan("friend", "g1", "MEDIUM", 5, "k")):
        with refused("NOT_REPRESENTATIVE"):
            work()


@pytest.mark.parametrize("changes, code", [({"status": "REQUESTED"}, "GROUP_ALREADY_REQUESTED"), ({"taxi_type": "LARGE"}, "NOT_MEDIUM")])
def test_only_medium_party_before_request(changes, code):
    service = make()
    invitation_id = invite(service)
    service._parties["g1"] = replace(service.snapshot("g1"), **changes)
    for work in (lambda: invite(service, "x"), lambda: service.respond("guest", invitation_id, "ACCEPTED", "k", accept()),
                 lambda: service.create_route_plan("rep", "g1", "MEDIUM", 5, "k2")):
        with refused(code):
            work()


def test_only_members_see_the_list_without_private_details():
    service = make()
    invitation_id = invite(service)
    with refused("NOT_GROUP_MEMBER"):
        service.members("guest", "g1")
    service.respond("guest", invitation_id, "ACCEPTED", "k", accept())
    seen = service.members("guest", "g1")
    assert seen["members"] == [
        {"member_no": 1, "is_me": False, "is_representative": True, "status": "ACCEPTED"},
        {"member_no": 2, "is_me": True, "is_representative": False, "status": "ACCEPTED"}]
    assert "가로" not in str(seen) and "rep'" not in str(seen)


def test_representative_sees_unaccepted_invitations_but_members_do_not():
    clock = Clock()
    service = make(group(Member("friend", B)), clock=clock)

    def statuses(who="rep"):
        seen = service.members(who, "g1")
        assert not any(f"'{name}'" in str(seen) for name in ("rep", "friend", "x", "y", "z"))
        assert "서울" not in str(seen)
        return seen["accepted_count"], [m["status"] for m in seen["members"]]

    service.respond("x", invite(service, "x"), "DECLINED", "no")
    invite(service, "y")
    clock.at = NOW + TTL - timedelta(microseconds=1)
    assert statuses() == (2, ["ACCEPTED", "ACCEPTED", "DECLINED", "PENDING"])
    clock.at = NOW + TTL
    made = service.invite("rep", "g1", "z", "invite-z")
    assert statuses() == (2, ["ACCEPTED", "ACCEPTED", "DECLINED", "EXPIRED", "PENDING"])
    assert statuses("friend") == (2, ["ACCEPTED", "ACCEPTED"])
    assert service.members("rep", "g1")["members"][-1] == {
        "member_no": 5, "is_me": False, "is_representative": False, "status": "PENDING",
        "invitation_id": made["invitation_id"], "expires_at": made["expires_at"]}

    again = invite(service, "y", "again")  # 다시 초대하면 마지막 초대만 보인다
    assert statuses() == (2, ["ACCEPTED", "ACCEPTED", "DECLINED", "PENDING", "PENDING"])
    service.respond("y", again, "ACCEPTED", "yes", accept())
    assert statuses() == (3, ["ACCEPTED", "ACCEPTED", "ACCEPTED", "DECLINED", "PENDING"])


def test_only_the_invited_person_answers():
    service = make()
    invitation_id = invite(service)
    for who, target in (("other", invitation_id), ("rep", invitation_id), ("guest", "unknown")):
        with refused("INVITATION_NOT_FOUND"):
            service.respond(who, target, "DECLINED", "k")


def test_expiry_is_inclusive():
    clock = Clock()
    service = make(clock=clock)
    invitation_id = invite(service)
    clock.at = NOW + TTL
    for decision, body in (("ACCEPTED", accept()), ("DECLINED", None)):
        with refused("INVITATION_EXPIRED"):
            service.respond("guest", invitation_id, decision, "k", body)
    clock.at -= timedelta(microseconds=1)
    assert service.respond("guest", invitation_id, "ACCEPTED", "k", accept())["status"] == "ACCEPTED"


@pytest.mark.parametrize("zone", [None, timezone.utc, timezone(timedelta(hours=9)), timezone(timedelta(microseconds=500_000))])
@pytest.mark.parametrize("fraction", [1, 850_000, 999_999])
def test_expiry_is_the_shown_second(zone, fraction):
    """zone이 없으면 새로 만든 초대, 있으면 그 시간대로 받은 초대다."""
    clock = Clock()
    clock.at += timedelta(microseconds=fraction)
    given = replace(INVITED, expires_at=(clock.at + TTL).astimezone(zone))
    service = make(group(invitations=(given,) if zone else ()), clock=clock)
    if not zone:
        assert service.invite("rep", "g1", "x", "first")["expires_at"] == "2026-12-28T03:10:00Z"
    invitation_id = service.snapshot("g1").invitations[0].invitation_id

    def shown():
        seen = service.members("rep", "g1")["members"][-1]
        return seen["status"], seen["expires_at"]

    clock.at = NOW + TTL  # 보인 시각 정각
    assert shown() == ("EXPIRED", "2026-12-28T03:10:00Z")
    for decision, body in (("ACCEPTED", accept()), ("DECLINED", None)):
        with refused("INVITATION_EXPIRED"):
            service.respond("x", invitation_id, decision, "k", body)
    clock.at -= timedelta(microseconds=1)
    assert shown() == ("PENDING", "2026-12-28T03:10:00Z")
    with refused("INVITATION_EXISTS"):
        invite(service, "x", "again")
    assert service.respond("x", invitation_id, "ACCEPTED", "k", accept())["status"] == "ACCEPTED"


def test_invite_ttl_is_at_least_one_second():
    with pytest.raises(ValueError):
        PartyService([group()], invite_ttl=timedelta(microseconds=999_999))
    clock = Clock()
    clock.at += timedelta(microseconds=999_999)
    service = PartyService([group()], invite_ttl=timedelta(seconds=1), checks=Passing(), now=clock)
    assert service.respond("guest", invite(service), "DECLINED", "k")["status"] == "DECLINED"


def test_expiry_during_verification_changes_nothing():
    clock = Clock()

    class Slow(Passing):
        def is_payment_ready(self, member_id, method_id):
            clock.at = NOW + TTL
            return True

    service = make(checks=Slow(), clock=clock)
    invitation_id = invite(service)
    before = service.snapshot("g1")
    with refused("INVITATION_EXPIRED"):
        service.respond("guest", invitation_id, "ACCEPTED", "k", accept())
    assert service.snapshot("g1") == before


def test_decline_needs_no_verification_and_keeps_the_route():
    service = make()
    invitation_id = invite(service)
    service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    plan = service.snapshot("g1").plan
    service._checks = None  # 거절은 검증기를 부르지 않는다
    assert service.respond("guest", invitation_id, "DECLINED", "k")["status"] == "DECLINED"
    party = service.snapshot("g1")
    assert (party.version, party.plan, len(party.members)) == (1, plan, 1)
    with refused("INVITATION_ALREADY_RESPONDED"):
        service.respond("guest", invitation_id, "ACCEPTED", "k2", accept())


@pytest.mark.parametrize("name, code", [
    ("is_phone_verified", "PHONE_NOT_VERIFIED"), ("has_required_consents", "REQUIRED_CONSENT_MISSING"),
    ("is_own_dropoff", "DROPOFF_NOT_VERIFIED"), ("is_payment_ready", "PAYMENT_NOT_READY")])
@pytest.mark.parametrize("answer", [False, None, 1])
def test_each_check_blocks_without_change(name, code, answer):
    checks = Passing()
    setattr(checks, name, lambda *_: answer)
    service = make(checks=checks)
    invitation_id = invite(service)
    before = service.snapshot("g1")
    with refused(code):
        service.respond("guest", invitation_id, "ACCEPTED", "k", accept())
    assert service.snapshot("g1") == before
    setattr(checks, name, lambda *_: True)  # 실패는 키를 쓰지 않는다
    assert service.respond("guest", invitation_id, "ACCEPTED", "k", accept())["status"] == "ACCEPTED"


def test_default_checks_block_everything():
    service = PartyService([group()], invite_ttl=TTL, costs=COSTS, now=Clock())
    with refused("INVITEE_NOT_VERIFIED"):
        invite(service)
    with refused("PHONE_NOT_VERIFIED"):
        service.create_route_plan("rep", "g1", "MEDIUM", 5, "k")


@pytest.mark.parametrize("is_mixed, pool, mixed, code", [
    (False, False, False, "POOL_CONSENT_REQUIRED"), (True, True, False, "MIXED_CONSENT_REQUIRED"), (True, False, True, "POOL_CONSENT_REQUIRED")])
def test_external_pool_needs_personal_consent(is_mixed, pool, mixed, code):
    service = make(group(is_external_pool=True, is_mixed=is_mixed))
    with refused(code):
        service.respond("guest", invite(service), "ACCEPTED", "k", accept(is_pool_agreed=pool, is_mixed_agreed=mixed))


def test_external_pool_consent_is_rechecked_for_the_route():
    service = make(group(is_external_pool=True))
    service.respond("guest", invite(service), "ACCEPTED", "k", accept(is_pool_agreed=True))
    with refused("POOL_CONSENT_REQUIRED"):  # 대표는 동의한 적이 없다
        service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")


@pytest.mark.parametrize("body", [
    None, accept(dropoff=None), accept(method_id=""), accept(method_id=None), accept(is_pool_agreed="true"), accept(is_mixed_agreed=1),
    *(accept(dropoff=replace(B, **bad)) for bad in (
        {"stop_id": ""}, {"stop_id": None}, {"name": "  "}, {"address": ""}, {"lat": float("nan")}, {"lng": float("inf")},
        {"lat": True}, {"lat": 90.1}, {"lng": -180.1}, {"lat": "37.5"}, {"lat": 10**400}, {"lng": -10**400}))])
def test_invalid_acceptance(body):
    service = make()
    with refused("INVALID_REQUEST"):
        service.respond("guest", invite(service), "ACCEPTED", "k", body)
    assert service.snapshot("g1").version == 1


@pytest.mark.parametrize("dropoff", [replace(A, lat=37.6), replace(B, stop_id="O")])
def test_stop_id_must_mean_one_place(dropoff):
    service = make()
    with refused("DROPOFF_CONFLICT"):
        service.respond("guest", invite(service), "ACCEPTED", "k", accept(dropoff))


def test_seen_group_version_is_rechecked():
    service = make()
    x, y = invite(service, "x"), invite(service, "y")
    service.respond("x", x, "ACCEPTED", "k", accept(), version=1)
    with refused("VERSION_CONFLICT"):
        service.respond("y", y, "ACCEPTED", "k", accept(), version=1)
    assert service.respond("y", y, "ACCEPTED", "k", accept(), version=2)["group_version"] == 3


def test_same_key_returns_first_success_and_other_input_conflicts():
    clock = Clock()
    service = make(clock=clock)
    invitation_id = invite(service)
    first = service.respond("guest", invitation_id, "ACCEPTED", "k", accept())
    first["status"] = "바꿔도 저장된 영수증은 그대로다"
    clock.at += timedelta(days=1)
    assert service.respond("guest", invitation_id, "ACCEPTED", "k", accept())["status"] == "ACCEPTED"
    assert service.snapshot("g1").version == 2
    for work in (lambda: service.respond("guest", invitation_id, "DECLINED", "k"),
                 lambda: service.respond("guest", invitation_id, "ACCEPTED", "k", accept(method_id="pay-2")),
                 lambda: service.invite("guest", "g1", "x", "k")):
        with refused("IDEMPOTENCY_KEY_REUSED"):
            work()


def test_key_belongs_to_the_actor():
    service = make()
    x, y = invite(service, "x"), invite(service, "y")
    service.respond("x", x, "ACCEPTED", "same", accept())
    service.respond("y", y, "ACCEPTED", "same", accept())
    assert service.snapshot("g1").version == 3


# 경로 계획

@pytest.fixture
def pair():
    return make(group(Member("guest", B)))


def test_plan_shows_only_my_place(pair):
    plan = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    assert (plan["version"], plan["total_seconds"], plan["is_recommended"], plan["is_editable"]) == (1, 390, True, True)
    seen = pair.read_route_plan("guest", plan["route_plan_id"])
    assert seen["stops"] == [
        {"stop_ref": "S1", "sequence": 1, "arrival_seconds": 300, "is_mine": False, "name": None},
        {"stop_ref": "S2", "sequence": 2, "arrival_seconds": 390, "is_mine": True, "name": "나역"}]
    assert seen["my_time"] == {"arrival_seconds": 390, "direct_seconds": 120, "detour_seconds": 270}
    assert seen["is_editable"] is False
    assert "가역" not in str(seen) and "서울" not in str(seen) and "krw" not in str(seen)
    assert pair.snapshot("g1").rechecks == ()


def test_edit_restore_and_old_receipt(pair):
    plan_id = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]
    edited = pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "edit")
    assert (edited["version"], edited["total_seconds"], edited["is_recommended"]) == (2, 450, False)
    restored = pair.edit_stops("rep", plan_id, 2, edited["recommended_order"], "restore")
    assert (restored["version"], restored["total_seconds"], restored["is_recommended"]) == (3, 390, True)
    assert pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "edit") == edited
    assert pair.read_route_plan("rep", plan_id) == restored


@pytest.mark.parametrize("who", ["rep", "guest"])
@pytest.mark.parametrize("name, code", [("is_phone_verified", "PHONE_NOT_VERIFIED"), ("has_required_consents", "REQUIRED_CONSENT_MISSING")])
def test_edit_and_restore_recheck_everyone(name, code, who):
    checks = Passing()
    service = make(group(Member("guest", B)), checks=checks)
    plan = service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    plan_id, changed, recommended = plan["route_plan_id"], ["S2", "S1"], plan["recommended_order"]

    def blocked_while_revoked(version, order, key):
        service._parties["g1"] = replace(service.snapshot("g1"), is_confirmed=True)
        before = service.snapshot("g1")
        setattr(checks, name, lambda member_id: member_id != who)
        with refused(code):
            service.edit_stops("rep", plan_id, version, order, key)
        assert service.snapshot("g1") == before

    def edit_after_agreeing_again(version, order, key):
        setattr(checks, name, lambda member_id: True)
        return service.edit_stops("rep", plan_id, version, order, key)  # 실패는 키를 쓰지 않는다

    blocked_while_revoked(1, recommended, "same")
    blocked_while_revoked(1, changed, "edit")
    edited = edit_after_agreeing_again(1, changed, "edit")
    blocked_while_revoked(2, recommended, "restore")
    assert service.edit_stops("rep", plan_id, 1, changed, "edit") == edited  # 이미 성공한 키는 처음 답을 준다
    restored = edit_after_agreeing_again(2, recommended, "restore")
    assert (edited["version"], restored["version"], restored["is_recommended"]) == (2, 3, True)


def test_edit_rechecks_personal_consent():
    people = (Member("rep", A, None, True), Member("guest", B, None, True))
    service = make(group(is_external_pool=True, members=people))
    plan_id = service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]
    service._parties["g1"] = replace(service.snapshot("g1"), members=(people[0], replace(people[1], is_pool_agreed=False)))
    before = service.snapshot("g1")
    with refused("POOL_CONSENT_REQUIRED"):
        service.edit_stops("rep", plan_id, 1, ["S2", "S1"], "edit")
    assert service.snapshot("g1") == before


@pytest.mark.parametrize("act, code", [
    (lambda s, plan_id: s.edit_stops("rep", plan_id, 1, ["S2", "S1"], "other"), "VERSION_CONFLICT"),
    (lambda s, _: s.create_route_plan("rep", "g1", "MEDIUM", 5, "plan-2"), "ROUTE_PLAN_NOT_FOUND"),
    (lambda s, _: s.respond("x", "i1", "ACCEPTED", "yes", accept()), "ROUTE_PLAN_NOT_FOUND"),
    (lambda s, _: s._parties.update(g1=replace(s.snapshot("g1"), status="REQUESTED")), "GROUP_ALREADY_REQUESTED"),
    (lambda s, _: s._parties.update(g1=replace(s.snapshot("g1"), representative_id="guest")), "NOT_REPRESENTATIVE")])
def test_change_during_edit_verification_wins(act, code):
    """잠근 채 확인하면 끼어든 일이 같은 잠금을 기다려 끝나지 않는다."""
    class During(Passing):
        act = None

        def has_required_consents(self, member_id):
            act, self.act = self.act, None
            if act:
                act()
            return True

    checks, after = During(), []
    service = make(group(Member("guest", B), invitations=(INVITED,)), checks=checks)
    plan_id = service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]

    def interrupt():
        act(service, plan_id)
        after.append(service.snapshot("g1"))

    checks.act = interrupt
    with refused(code):
        service.edit_stops("rep", plan_id, 1, ["S2", "S1"], "edit")
    assert after == [service.snapshot("g1")]


@pytest.mark.parametrize("sent, changed, version", [(("S1", "S2"), ("S2", "S1"), 1), (("S2", "S1"), ("S1", "S2"), 2)])
def test_order_changed_during_edit_verification_is_not_used(sent, changed, version):
    class Changing(Passing):
        order = None

        def has_required_consents(self, member_id):
            if self.order is not None:
                self.order[:] = changed
            return True

    checks = Changing()
    service = make(group(Member("guest", B)), checks=checks)
    plan_id = service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]
    checks.order = list(sent)
    edited = service.edit_stops("rep", plan_id, 1, checks.order, "edit")
    assert checks.order == list(changed)  # 확인하는 사이 정말로 바뀌었다
    assert ([s["stop_ref"] for s in edited["stops"]], edited["version"]) == (list(sent), version)
    assert service.read_route_plan("rep", plan_id) == edited
    after = service.snapshot("g1")
    assert service.edit_stops("rep", plan_id, 1, list(sent), "edit") == edited
    with refused("IDEMPOTENCY_KEY_REUSED"):
        service.edit_stops("rep", plan_id, 1, list(changed), "edit")
    assert service.snapshot("g1") == after


def test_external_pool_route_is_read_only():
    people = (Member("rep", A, None, True), Member("guest", B, None, True))
    service = make(group(is_external_pool=True, members=people))
    plan = service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    before = service.snapshot("g1")
    assert plan["is_editable"] is False
    for order in (["S2", "S1"], ["S1", "S2"]):
        with refused("ROUTE_NOT_EDITABLE"):
            service.edit_stops("rep", plan["route_plan_id"], 1, order, "edit")
    assert service.read_route_plan("rep", plan["route_plan_id"]) == plan
    assert service.snapshot("g1") == before


def test_same_order_keeps_version_and_confirmation(pair):
    plan = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    plan_id = plan["route_plan_id"]
    pair._parties["g1"] = replace(pair.snapshot("g1"), is_confirmed=True)
    before = pair.snapshot("g1")
    assert pair.edit_stops("rep", plan_id, 1, ["S1", "S2"], "same") == plan
    assert pair.edit_stops("rep", plan_id, 1, ["S1", "S2"], "same") == plan
    assert pair.snapshot("g1") == before
    with refused("IDEMPOTENCY_KEY_REUSED"):
        pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "same")
    assert pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "edit")["version"] == 2
    assert pair.snapshot("g1").is_confirmed is False
    with refused("VERSION_CONFLICT"):  # 같은 순서라도 옛 버전이면 막는다
        pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "late")


def test_old_version_and_bad_orders_change_nothing(pair):
    plan_id = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]
    pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "edit")
    before = pair.snapshot("g1")
    with refused("VERSION_CONFLICT"):
        pair.edit_stops("rep", plan_id, 1, ["S1", "S2"], "late")
    for order in ([], ["S1"], ["S1", "S1"], ["S1", "S3"], "S1", [["S1"], "S2"], None):
        with refused("INVALID_REQUEST"):
            pair.edit_stops("rep", plan_id, 2, order, "bad")
    assert pair.snapshot("g1") == before


def test_edit_keeps_the_common_limit():
    service = make(group(Member("guest", B)))
    plan = service.create_route_plan("rep", "g1", "MEDIUM", 3, "plan")
    assert plan["total_seconds"] == 450
    with refused("ROUTE_NOT_FEASIBLE"):
        service.edit_stops("rep", plan["route_plan_id"], 1, ["S1", "S2"], "edit")
    assert service.read_route_plan("rep", plan["route_plan_id"])["version"] == 1


def test_plan_permissions(pair):
    plan_id = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]
    with refused("ROUTE_PLAN_NOT_FOUND"):
        pair.read_route_plan("stranger", plan_id)
    with refused("ROUTE_PLAN_NOT_FOUND"):
        pair.edit_stops("stranger", plan_id, 1, ["S2", "S1"], "k")
    with refused("NOT_REPRESENTATIVE"):
        pair.edit_stops("guest", plan_id, 1, ["S2", "S1"], "k")


def test_new_plan_does_not_revive_the_old_one(pair):
    old = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    new = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan-2")
    assert new["route_plan_id"] != old["route_plan_id"] and new["version"] == 2  # 버전은 1로 돌아가지 않는다
    assert pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan") == old  # 영수증일 뿐이다
    with refused("ROUTE_PLAN_NOT_FOUND"):
        pair.edit_stops("rep", old["route_plan_id"], 1, ["S2", "S1"], "k")
    with refused("VERSION_CONFLICT"):
        pair.edit_stops("rep", new["route_plan_id"], 1, ["S2", "S1"], "k")


def test_accept_blocks_the_old_plan(pair):
    plan_id = pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")["route_plan_id"]
    pair.respond("x", invite(pair, "x"), "ACCEPTED", "k", accept())
    for work in (lambda: pair.read_route_plan("rep", plan_id), lambda: pair.edit_stops("rep", plan_id, 1, ["S2", "S1"], "e")):
        with refused("ROUTE_PLAN_NOT_FOUND"):
            work()
    assert pair.create_route_plan("rep", "g1", "MEDIUM", 5, "plan-2")["version"] == 2


def test_member_joining_during_verification_conflicts():
    class Joining(Passing):
        service = None

        def has_required_consents(self, member_id):
            if self.service:
                service, self.service = self.service, None
                service.respond("guest", service.snapshot("g1").invitations[0].invitation_id, "ACCEPTED", "k", accept())
            return True

    checks = Joining()
    service = make(checks=checks)
    invite(service)
    checks.service = service
    with refused("VERSION_CONFLICT"):
        service.create_route_plan("rep", "g1", "MEDIUM", 5, "plan")
    assert service.snapshot("g1").plan is None


def test_single_stop_plan_is_not_editable():
    service = make(group(Member("guest", A)), costs={("O", "A"): 300})
    plan = service.create_route_plan("rep", "g1", "MEDIUM", 0, "plan")
    assert (len(plan["stops"]), plan["is_editable"]) == (1, False)
    with refused("ROUTE_NOT_EDITABLE"):
        service.edit_stops("rep", plan["route_plan_id"], 1, ["S1"], "k")


@pytest.mark.parametrize("costs, limit, code", [({}, 5, "ROUTE_COST_UNAVAILABLE"), (COSTS, 2, "ROUTE_NOT_FEASIBLE")])
def test_failed_plan_changes_nothing(costs, limit, code):
    service = make(group(Member("guest", B)), costs=costs)
    before = service.snapshot("g1")
    with refused(code):
        service.create_route_plan("rep", "g1", "MEDIUM", limit, "plan")
    assert service.snapshot("g1") == before


@pytest.mark.parametrize("taxi_type, limit, code", [
    ("LARGE", 5, "NOT_MEDIUM"), ("MEDIUM", True, "INVALID_REQUEST"), ("MEDIUM", -1, "INVALID_REQUEST"), ("MEDIUM", 1.5, "INVALID_REQUEST")])
def test_plan_input(pair, taxi_type, limit, code):
    with refused(code):
        pair.create_route_plan("rep", "g1", taxi_type, limit, "plan")


def test_everyone_needs_a_dropoff_for_the_plan():
    with refused("DROPOFF_REQUIRED"):
        make(group(Member("guest"))).create_route_plan("rep", "g1", "MEDIUM", 5, "plan")


@pytest.mark.parametrize("bad", [
    group(representative_id="nobody"), group(Member("rep", B)), group(*(Member(f"m{i}", B) for i in range(3))), group(capacity=4),
    group(Member("guest", replace(A, lat=37.6))), group(Member("guest", replace(A, lng=127.5))), group(Member("guest", replace(B, stop_id="O"))),
    group(Member("guest", replace(B, lat=10**400))), group(members=[Member("rep", A)]), group(members=("rep",)), group(invitations=[INVITED]), group(invitations=("i1",)),
    group(invitations=(INVITED, replace(INVITED, invitee_id="y"))),
    *(group(invitations=(replace(INVITED, **changes),)) for changes in (
        {"invitation_id": ""}, {"invitee_id": None}, {"status": "EXPIRED"}, {"status": "ACCEPTED"},
        {"expires_at": None}, {"expires_at": datetime(2026, 12, 28)}))])
def test_bad_party_is_not_loaded(bad):
    with pytest.raises(ValueError):
        make(bad)


def test_invitation_id_is_unique_across_parties():
    parties = [group(invitations=(INVITED,)), group(group_id="g2", invitations=(INVITED,))]
    with pytest.raises(ValueError):
        PartyService(parties, invite_ttl=TTL)


def test_valid_first_party_is_loaded():
    service = make(group(Member("guest", replace(A, name="가역 2번 출구")), invitations=(INVITED,)))
    assert service.respond("x", "i1", "ACCEPTED", "k", accept())["accepted_count"] == 3
