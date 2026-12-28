from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event

import pytest

from core.http import ApiError
from party.service import RECHECKS, Acceptance, Dropoff, Invitation, Member, Party, PartyService

NOW = datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc)
TTL = timedelta(minutes=10)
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


def make(party=None, checks=None, clock=None):
    return PartyService([party or group()], invite_ttl=TTL, checks=checks or Passing(), now=clock or Clock())


def accept(dropoff=B, method_id="pay-1", is_pool_agreed=False, is_mixed_agreed=False):
    return Acceptance(dropoff, method_id, is_pool_agreed, is_mixed_agreed)


def invite(service, who="guest", key=None):
    return service.invite("rep", "g1", who, key or f"invite-{who}")["invitation_id"]


def refused(code):
    return pytest.raises(ApiError, match=f"^{code}$")


# 초대와 응답

def test_accept_adds_member_once_and_invalidates():
    service = make(group(is_confirmed=True))
    result = service.respond("guest", invite(service), "ACCEPTED", "k", accept())
    party = service.snapshot("g1")
    assert (result["status"], result["accepted_count"], result["group_version"]) == ("ACCEPTED", 2, 2)
    assert (party.version, party.is_confirmed, party.rechecks) == (2, False, RECHECKS)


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


@pytest.mark.parametrize("operation", ["invite", "respond"])
@pytest.mark.parametrize("same_input", [True, False])
def test_late_verification_failure_rechecks_same_key(operation, same_input):
    verifying, saved = Event(), Event()

    def check(*_):
        if verifying.is_set():
            return True
        verifying.set()
        assert saved.wait(timeout=10)
        return False

    checks = Passing()
    checks.may_invite = checks.is_payment_ready = check
    service = make(group(invitations=(INVITED,) if operation == "respond" else ()), checks=checks)

    def request(changed=False):
        if operation == "invite":
            return service.invite("rep", "g1", "y" if changed else "x", "k")
        return service.respond("x", "i1", "ACCEPTED", "k", accept(method_id="pay-2" if changed else "pay-1"))

    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(request, not same_input)
        assert verifying.wait(timeout=10)
        first = request()
        saved.set()  # 성공 결과를 저장한 뒤에만 느린 검증이 실패한다
        if same_input:
            assert slow.result(timeout=10) == first
        else:
            with refused("IDEMPOTENCY_KEY_REUSED"):
                slow.result(timeout=10)
    assert request() == first
    party = service.snapshot("g1")
    assert len(party.invitations) == 1
    assert (party.version, len(party.members)) == ((1, 1) if operation == "invite" else (2, 2))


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
    with refused("NOT_REPRESENTATIVE"):
        service.invite("friend", "g1", "x", "k")


@pytest.mark.parametrize("changes, code", [({"status": "REQUESTED"}, "GROUP_ALREADY_REQUESTED"), ({"taxi_type": "LARGE"}, "NOT_MEDIUM")])
def test_only_medium_party_before_request(changes, code):
    service = make()
    invitation_id = invite(service)
    service._parties["g1"] = replace(service.snapshot("g1"), **changes)
    for work in (lambda: invite(service, "x"), lambda: service.respond("guest", invitation_id, "ACCEPTED", "k", accept())):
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


def test_decline_needs_no_verification_and_keeps_the_group():
    service = make()
    invitation_id = invite(service)
    service._checks = None  # 거절은 검증기를 부르지 않는다
    assert service.respond("guest", invitation_id, "DECLINED", "k")["status"] == "DECLINED"
    party = service.snapshot("g1")
    assert (party.version, len(party.members)) == (1, 1)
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
    service = PartyService([group()], invite_ttl=TTL, now=Clock())
    with refused("INVITEE_NOT_VERIFIED"):
        invite(service)
    pending = PartyService([group(invitations=(INVITED,))], invite_ttl=TTL, now=Clock())
    with refused("PHONE_NOT_VERIFIED"):
        pending.respond("x", "i1", "ACCEPTED", "k", accept())


@pytest.mark.parametrize("is_mixed, pool, mixed, code", [
    (False, False, False, "POOL_CONSENT_REQUIRED"), (True, True, False, "MIXED_CONSENT_REQUIRED"), (True, False, True, "POOL_CONSENT_REQUIRED")])
def test_external_pool_needs_personal_consent(is_mixed, pool, mixed, code):
    service = make(group(is_external_pool=True, is_mixed=is_mixed))
    with refused(code):
        service.respond("guest", invite(service), "ACCEPTED", "k", accept(is_pool_agreed=pool, is_mixed_agreed=mixed))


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
