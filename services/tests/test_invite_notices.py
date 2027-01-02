import pytest
from test_accounts import new_phone
from test_customer_groups import invite, invited_rows, make_group, person
from test_customer_groups import key as headers
from test_notice_events import publish
from test_push_sender import device, fcm, key, send  # noqa: F401
from test_trips import make_trip, riding

TITLE = "함께 타자는 초대가 왔어요. 확인하고 답해 주세요"


def received(api, who):
    return [(n["category"], n["title"], n["target"]) for n in api("GET", "/customer/me/notifications", who.token)["items"]]


def deliveries(api, who):
    return [x for (x,) in api.sql("select channel from notices where member_id = %s and category = 'INVITATION' order by outbox_id", who.id)]


def rode(api, *parties):
    x = riding(api, *parties)
    api.sql("update members set phone_verified = true where member_id = any(%s)", [p.id for p in x.people])
    return x


def companions(api, who):
    return api("GET", "/customer/companions", who.token)["items"]


def choose(api, group, who, participant, status=201, error=None):
    return api("POST", f"/customer/groups/{group}/invitations", who.token, status, error,
               json={"channel": "COMPANION", "participant_id": participant}, headers=headers())


def test_member_is_told_once_and_can_open_the_invitation(api):
    x, guest = make_group(api), person(api)
    made = invite(api, x.id, x.people[0], guest.phone)
    publish(api)
    api.sql("update outbox set published_at = null where entity_key = %s", made["invitation_id"])
    publish(api)
    target = {"type": "INVITATION", "id": made["invitation_id"]}
    assert received(api, guest) == [("INVITATION", TITLE, target)]
    assert api("GET", f"/customer/invitations/{target['id']}", guest.token)["invitation_id"] == target["id"]
    assert received(api, x.people[0]) == []


@pytest.mark.parametrize("change", ["status = 'SUSPENDED'", "status = 'WITHDRAWN', withdrawn_at = now()", "phone_verified = false"])
def test_people_who_cannot_open_it_are_not_told(api, change):
    x, guest = make_group(api), person(api)
    api.sql(f"update members set {change} where member_id = %s", guest.id)
    invite(api, x.id, x.people[0], guest.phone)
    invite(api, x.id, x.people[0], new_phone())
    publish(api)
    assert deliveries(api, guest) == []


@pytest.mark.parametrize("change", ["invite_status = 'CANCELED'", "invite_expires_at = now()"])
def test_closed_invitation_is_not_announced(api, change):
    x, guest = make_group(api), person(api)
    made = invite(api, x.id, x.people[0], guest.phone)
    api.sql(f"update party_members set {change} where invitation_id = %s", made["invitation_id"])
    publish(api)
    assert received(api, guest) == []


@pytest.mark.parametrize("change, result", [(None, "SENT"), ("invite_status = 'CANCELED'", "EXPIRED"), ("invite_expires_at = now()", "EXPIRED")])
def test_push_opens_the_invitation_unless_it_closed_while_waiting(api, fcm, send, change, result):  # noqa: F811
    x, guest = make_group(api), person(api)
    token = device(api, {"access_token": guest.token})
    made = invite(api, x.id, x.people[0], guest.phone)
    publish(api)
    if change:
        api.sql(f"update party_members set {change} where invitation_id = %s", made["invitation_id"])
    send()
    assert api.sql("select result from notices where target_id = %s", made["invitation_id"]) == [(result,)]
    sent = [(m["token"], m["data"]["target_type"], m["data"]["target_id"]) for m, _ in fcm.sent]
    assert sent == ([(token, "INVITATION", made["invitation_id"])] if result == "SENT" else [])


def test_old_push_still_goes_out_while_the_invitation_is_open(api, fcm, send):  # noqa: F811
    x, guest = make_group(api), person(api)
    device(api, {"access_token": guest.token})
    made = invite(api, x.id, x.people[0], guest.phone)
    publish(api)
    api.sql("update outbox set created_at = now() - interval '20 minutes' where entity_key = %s", made["invitation_id"])
    send()
    assert len(fcm.sent) == 1


def test_repeated_invitations_stop_ringing_one_person(api):
    x, guest, other = make_group(api), person(api), person(api)
    for _ in range(4):
        invite(api, x.id, x.people[0], guest.phone)
        publish(api)
    invite(api, x.id, x.people[0], other.phone)
    publish(api)
    assert deliveries(api, guest) == ["PUSH", "PUSH", "PUSH", "APP"]
    assert deliveries(api, other) == ["PUSH"]
    y = make_group(api)
    invite(api, y.id, y.people[0], guest.phone)
    publish(api)
    assert deliveries(api, guest)[-1] == "PUSH"


def test_one_person_rings_only_ten_people_an_hour(api):
    x, guest, late = make_group(api), person(api), person(api)
    for _ in range(10):
        invite(api, x.id, x.people[0], new_phone())
    invite(api, x.id, x.people[0], guest.phone)
    publish(api)
    assert deliveries(api, guest) == ["APP"]
    api.sql("update party_members set invite_expires_at = invite_expires_at - interval '1 hour' where party_id = %s and invite_channel = 'PHONE'", x.id)
    invite(api, x.id, x.people[0], late.phone)
    publish(api)
    assert deliveries(api, late) == ["PUSH"]


def test_companions_are_people_who_rode_in_my_party(api):
    x = rode(api, [2, 3], [2])
    me, friend = x.calls[0].people
    assert companions(api, me) == [{"participant_id": friend.participant, "display_name": api.sql(
        "select name from members where member_id = %s", friend.id)[0][0]}]
    assert [c["participant_id"] for c in companions(api, friend)] == [me.participant]
    assert companions(api, person(api)) == []


def test_people_who_did_not_board_are_not_companions(api):
    x = make_trip(api, [2, 3])
    api.sql("update members set phone_verified = true where member_id = any(%s)", [p.id for p in x.people])
    assert companions(api, x.calls[0].people[0]) == []


@pytest.mark.parametrize("change", ["status = 'SUSPENDED'", "status = 'WITHDRAWN', withdrawn_at = now()", "phone_verified = false"])
def test_unavailable_companion_is_hidden_and_refused(api, change):
    x = rode(api, [2, 3])
    me, friend = x.calls[0].people
    api.sql(f"update members set {change} where member_id = %s", friend.id)
    assert companions(api, me) == []
    choose(api, "pty_none", me, friend.participant, 404, "COMPANION_NOT_FOUND")


def test_companion_is_invited_without_showing_the_number(api):
    x = rode(api, [2, 3])
    me, friend = x.calls[0].people
    y = make_group(api)
    api.sql("update party_members set member_id = %s where participant_id = %s", me.id, y.people[0].participant)
    made = choose(api, y.id, me, friend.participant)
    [(phone,)] = api.sql("select phone from members where member_id = %s", friend.id)
    assert set(made) == {"invitation_id", "invite_status", "invite_url", "expires_at"} and phone not in str(made)
    assert [status for _, status, _ in invited_rows(api, y.id, phone)] == ["PENDING"]
    publish(api)
    assert ("INVITATION", TITLE, {"type": "INVITATION", "id": made["invitation_id"]}) in received(api, friend)
    stranger = make_group(api, "ACCEPTED").people[1]
    choose(api, y.id, me, stranger.participant, 404, "COMPANION_NOT_FOUND")
