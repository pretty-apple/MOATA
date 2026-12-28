from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from test_boarding import add, person
from test_trips import alight, complete, make_trip, riding

numbers = count(300000)
HOME = {
    "label": "HOME",
    "name": "우리 집",
    "address": "서울 송파구 올림픽로 240",
    "lat": 37.5112,
    "lng": 127.0981,
}
FAVORITES, RECENT = "/customer/me/favorite-places", "/customer/me/recent-places"


@pytest.fixture(autouse=True)
def own_numbers(monkeypatch):
    monkeypatch.setattr("test_boarding.numbers", numbers)


@pytest.fixture
def me(api):
    return person(api, "customer")


def save(api, who, **changes):
    return api("POST", FAVORITES, who.token, 201, json={**HOME, **changes})


def names(api, who, path=RECENT):
    return [p["name"] for p in api("GET", path, who.token)["items"]]


def test_favorites_are_saved_in_label_order(api, me):
    assert api("GET", FAVORITES, me.token) == {"items": []}
    save(api, me, label="ETC", name="단골 가게")
    work = save(api, me, label="WORK", name="회사")
    home = save(api, me)
    place_id = home.pop("favorite_place_id")
    assert place_id.startswith("fav_")
    assert home == {**HOME, "lat": pytest.approx(37.5112), "lng": pytest.approx(127.0981)}
    assert names(api, me, FAVORITES) == ["우리 집", "회사", "단골 가게"]
    assert api("GET", FAVORITES, me.token)["items"][1] == work


@pytest.mark.parametrize("name", ["name", "address", "lat", "lng"])
@pytest.mark.parametrize("empty", [None, "", "missing"])
def test_favorite_needs_a_whole_place(api, me, name, empty):
    if name in ("lat", "lng") and empty == "":
        empty = None
    body = {**HOME, name: empty}
    if empty == "missing":
        del body[name]
    api("POST", FAVORITES, me.token, 400, "INVALID_PLACE", json=body)
    assert names(api, me, FAVORITES) == []


@pytest.mark.parametrize("wrong", [{"label": "GYM"}, {"lat": 91}, {"name": "가" * 101}])
def test_favorite_refuses_wrong_values(api, me, wrong):
    api("POST", FAVORITES, me.token, 400, "INVALID_REQUEST", json={**HOME, **wrong})


def test_only_sent_fields_change(api, me):
    saved = save(api, me)
    path = f"{FAVORITES}/{saved['favorite_place_id']}"
    assert api("PATCH", path, me.token, json={"name": "새 집"}) == {
        **saved,
        "name": "새 집",
    }
    moved = api("PATCH", path, me.token, json={"lat": 37.5, "lng": 127.0})
    assert moved == {**saved, "name": "새 집", "lat": 37.5, "lng": 127.0}
    assert api("PATCH", path, me.token, json={}) == moved
    for wrong in ({"name": ""}, {"address": None}, {"lat": 37.5}, {"lng": 127.0}):
        api("PATCH", path, me.token, 400, "INVALID_PLACE", json=wrong)
    assert api("GET", FAVORITES, me.token)["items"] == [moved]


def test_favorite_belongs_to_one_member(api, me):
    path = f"{FAVORITES}/{save(api, me)['favorite_place_id']}"
    other = person(api, "customer")
    for wrong, who in ((path, other), (f"{FAVORITES}/fav_none", me)):
        api("PATCH", wrong, who.token, 404, "PLACE_NOT_FOUND", json={"name": "x"})
        api("DELETE", wrong, who.token, 404, "PLACE_NOT_FOUND")
    assert names(api, other, FAVORITES) == []
    deleted = api("DELETE", path, me.token)
    assert deleted == {"favorite_place_id": path.rsplit("/", 1)[1]}
    api("DELETE", path, me.token, 404, "PLACE_NOT_FOUND")


def visit(api, who, name, minutes=0, address="서울 송파구"):
    return add(
        api,
        "recent_places",
        member_id=who.id,
        name=name,
        address=address,
        location="SRID=4326;POINT(127.0981 37.5112)",
        last_used_at=datetime.now(timezone.utc) - timedelta(minutes=minutes),
    )


def test_six_latest_places(api, me):
    for i in range(8):
        visit(api, me, f"장소 {i}", minutes=i)
    visit(api, person(api, "customer"), "남의 장소")
    assert names(api, me) == [f"장소 {i}" for i in range(6)]
    first = api("GET", RECENT, me.token)["items"][0]
    assert set(first) == {
        "recent_place_id",
        "name",
        "address",
        "lat",
        "lng",
        "last_used_at",
    }
    assert first["last_used_at"].endswith("Z")


def test_recent_place_is_deleted_by_its_owner(api, me):
    place = visit(api, me, "잠실역")
    path = f"{RECENT}/{place}"
    other = person(api, "customer").token
    api("DELETE", path, other, 404, "PLACE_NOT_FOUND")
    assert api("DELETE", path, me.token) == {"recent_place_id": place}
    api("DELETE", path, me.token, 404, "PLACE_NOT_FOUND")
    assert names(api, me) == []


def finish(api, trip):
    """운행을 끝내는 코드가 부르는 것과 같은 함수를 부른다."""
    from core.db import db
    from saved_places.service import remember_trip

    api.sql(
        "update trips set status = 'COMPLETED', started_at = now() - interval '20"
        " minutes', ended_at = now() where trip_id = %s",
        trip.id,
    )

    async def go():
        async with db.connection() as conn, conn.transaction():
            await remember_trip(conn, trip.id)

    api.client.portal.call(go)


def drop_at(api, who, name, lng=127.1):
    api.sql(
        "update party_members set dropoff_name = %s, dropoff_address = '서울', dropoff"
        " = st_setsrid(st_makepoint(%s, 37.5), 4326)::geography where participant_id ="
        " %s",
        name,
        lng,
        who.participant,
    )
    api.sql(
        "update trip_passengers set status = 'ALIGHTED' where ride_id = %s", who.ride
    )


def test_finished_trip_leaves_my_places_only(api):
    trip = make_trip(api, [2, 3])
    mine, friend = trip.people
    drop_at(api, mine, "우리 집")
    drop_at(api, friend, "친구 집")
    finish(api, trip)
    assert names(api, mine) == ["우리 집", "잠실"]
    assert names(api, friend) == ["친구 집", "잠실"]


def test_same_place_is_not_listed_twice_and_comes_back_after_delete(api):
    trip = make_trip(api, [2])
    me = trip.people[0]
    drop_at(api, me, "우리 집", lng=127.1)
    finish(api, trip)
    drop_at(api, me, "우리 집", lng=127.2)
    finish(api, trip)
    places = api("GET", RECENT, me.token)["items"]
    assert [p["name"] for p in places] == ["우리 집", "잠실"]
    assert places[0]["lng"] == pytest.approx(127.2)
    api("DELETE", f"{RECENT}/{places[0]['recent_place_id']}", me.token)
    assert names(api, me) == ["잠실"]
    finish(api, trip)
    assert names(api, me) == ["우리 집", "잠실"]


def test_no_show_leaves_nothing(api):
    trip = make_trip(api, [2])
    me = trip.people[0]
    drop_at(api, me, "우리 집")
    api.sql("update trip_passengers set status = 'NO_SHOW' where ride_id = %s", me.ride)
    finish(api, trip)
    assert names(api, me) == []


def test_completion_api_remembers_places(api):
    trip = riding(api, [2])
    me = trip.people[0]
    drop_at(api, me, "우리 집")
    api.sql("update trip_passengers set status = 'BOARDED' where ride_id = %s", me.ride)
    alight(api, trip, [me], 2, 9000)
    assert names(api, me) == []
    complete(api, trip, 9000)
    assert names(api, me) == ["우리 집", "잠실"]
