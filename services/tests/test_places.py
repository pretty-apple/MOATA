import httpx
import pytest
from test_boarding import person

KEY = "test-rest-key"
ROAD = {"address_name": "서울 송파구 올림픽로 25", "building_name": "서울종합운동장"}
JIBUN = {"address_name": "서울 송파구 잠실동 10"}


def make_address(kind, road, jibun, y="37.5153", x="127.0730"):
    return {
        "address_type": kind,
        "address_name": (road or jibun)["address_name"],
        "road_address": road,
        "address": jibun,
        "y": y,
        "x": x,
    }


def make_place(name, road, jibun, y="37.5148", x="127.0736"):
    return {
        "place_name": name,
        "road_address_name": road,
        "address_name": jibun,
        "y": y,
        "x": x,
    }


@pytest.fixture
def me(api):
    return person(api, "customer").token


@pytest.fixture
def kakao(monkeypatch):
    """{주소 끝 이름: 찾은 것}. asked에는 받은 요청이 쌓인다."""
    from places import service

    monkeypatch.setenv("KAKAO_REST_API_KEY", KEY)
    state = {"address": [], "keyword": [], "coord2address": [], "asked": []}

    def answer(request):
        assert request.headers["authorization"] == f"KakaoAK {KEY}"
        assert request.url.host == "dapi.kakao.com"
        name = request.url.path.rsplit("/", 1)[1].removesuffix(".json")
        state["asked"].append((name, dict(request.url.params)))
        return httpx.Response(200, json={"meta": {}, "documents": state[name]})

    monkeypatch.setattr(service, "transport", httpx.MockTransport(answer))
    return state


def search(api, token, status=200, error=None, **params):
    found = api("GET", "/customer/places", token, status, error, params=params)
    return found and found["items"]


def test_text_finds_addresses_then_places(api, me, kakao):
    kakao["address"] = [
        make_address("ROAD_ADDR", ROAD, None),
        make_address("REGION_ADDR", None, JIBUN),
    ]
    kakao["keyword"] = [
        make_place("잠실야구장", "서울 송파구 올림픽로 25", "서울 송파구 잠실동 10-2"),
        make_place("부산시청", "", "부산 연제구 연산동 1000", "35.1798", "129.0750"),
    ]
    found = search(api, me, query="  올림픽로 25 ")
    assert found == [
        {
            "name": "서울종합운동장",
            "address": "서울 송파구 올림픽로 25",
            "lat": 37.5153,
            "lng": 127.073,
            "is_in_service_area": True,
        },
        {
            "name": "서울 송파구 잠실동 10",
            "address": "서울 송파구 잠실동 10",
            "lat": 37.5153,
            "lng": 127.073,
            "is_in_service_area": True,
        },
        {
            "name": "잠실야구장",
            "address": "서울 송파구 올림픽로 25",
            "lat": 37.5148,
            "lng": 127.0736,
            "is_in_service_area": True,
        },
        {
            "name": "부산시청",
            "address": "부산 연제구 연산동 1000",
            "lat": 35.1798,
            "lng": 129.075,
            "is_in_service_area": False,
        },
    ]
    assert sorted(kakao["asked"]) == [
        ("address", {"query": "올림픽로 25"}),
        ("keyword", {"query": "올림픽로 25"}),
    ]


def test_names_without_a_number_are_not_addresses(api, me, kakao):
    kakao["address"] = [
        make_address("REGION", None, {"address_name": "서울 송파구 잠실동"}),
        make_address("ROAD", {"address_name": "서울 송파구 올림픽로"}, None),
    ]
    assert search(api, me, query="잠실동") == []


def test_pin_gives_its_address(api, me, kakao):
    kakao["coord2address"] = [{"road_address": ROAD, "address": JIBUN}]
    assert search(api, me, lat=37.51531, lng=127.07301) == [
        {
            "name": "서울종합운동장",
            "address": "서울 송파구 올림픽로 25",
            "lat": 37.51531,
            "lng": 127.07301,
            "is_in_service_area": True,
        }
    ]
    assert sorted(kakao["asked"]) == [
        ("coord2address", {"x": "127.07301", "y": "37.51531"}),
        ("keyword", {"query": "출구", "x": "127.07301", "y": "37.51531", "radius": "100", "sort": "distance"}),
    ]

    road = {**ROAD, "building_name": ""}
    kakao["coord2address"] = [{"road_address": road, "address": JIBUN}]
    assert search(api, me, lat=37.5, lng=127)[0]["name"] == ROAD["address_name"]

    # 강변처럼 도로명 주소가 없는 곳
    kakao["coord2address"] = [{"road_address": None, "address": JIBUN}]
    assert search(api, me, lat=37.5, lng=127)[0]["address"] == JIBUN["address_name"]

    kakao["coord2address"] = []  # 바다
    assert search(api, me, lat=0, lng=0) == []


def make_exit(name, distance, category="교통,수송 > 지하철,전철 > 지하철출구"):
    return {"place_name": name, "category_name": category, "distance": str(distance)}


NO_NAME = {**ROAD, "building_name": ""}
SHOP = make_exit("강남역2번출구약국", 5, "의료,건강 > 약국")
GATE = make_exit("외야3루출입구", 5, "교통,수송 > 입출구")
EXIT = "강남역 2호선 9번출구"


@pytest.mark.parametrize(
    "exits, road, name",
    [
        ([make_exit(EXIT, 0)], ROAD, EXIT),
        ([make_exit(EXIT, 40), make_exit("강남역 2호선 10번출구", 60)], NO_NAME, EXIT),
        ([make_exit("서울역 3번출구", 12, "교통,수송 > 기차,철도 > 기차역출구")], None, "서울역 3번출구"),
        ([SHOP, GATE, make_exit(EXIT, 20)], ROAD, EXIT),
        ([make_exit(EXIT, 41)], ROAD, ROAD["building_name"]),
        ([make_exit(EXIT, 41)], NO_NAME, f"{EXIT} 근처"),
        ([make_exit(EXIT, 100)], None, f"{EXIT} 근처"),
        ([make_exit(EXIT, 63)], {**ROAD, "building_name": "강남역"}, f"{EXIT} 근처"),
        ([make_exit(EXIT, 63)], {**ROAD, "building_name": "강남역2호선"}, f"{EXIT} 근처"),
        ([make_exit(EXIT, 63)], {**ROAD, "building_name": "강남역센트럴"}, "강남역센트럴"),
        ([SHOP, GATE], NO_NAME, ROAD["address_name"]),
        ([make_exit(None, 20)], ROAD, ROAD["building_name"]),
        ([make_exit(None, 63)], {**ROAD, "building_name": "강남역"}, "강남역"),
        ([make_exit("", 5), make_exit(EXIT, 20)], ROAD, EXIT),
        ([], None, JIBUN["address_name"]),
    ],
)
def test_pin_near_a_station_gives_the_exit(api, me, kakao, exits, road, name):
    kakao["coord2address"] = [{"road_address": road, "address": JIBUN}]
    kakao["keyword"] = exits
    [found] = search(api, me, lat=37.498, lng=127.0276)
    assert found == {
        "name": name,
        "address": (road or JIBUN)["address_name"],
        "lat": 37.498,
        "lng": 127.0276,
        "is_in_service_area": True,
    }


@pytest.mark.parametrize(
    "broken",
    [
        httpx.Response(429),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"documents": [{}]}),
        httpx.Response(200, json={"documents": [make_exit(EXIT, "")]}),
    ],
)
def test_pin_keeps_its_address_when_exits_fail(api, me, kakao, monkeypatch, caplog, broken):
    from places import service

    def answer(request):
        if request.url.path.endswith("keyword.json"):
            return broken
        return httpx.Response(200, json={"documents": [{"road_address": ROAD, "address": JIBUN}]})

    monkeypatch.setattr(service, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(service.log, "propagate", True)
    [found] = search(api, me, lat=37.51531, lng=127.07301)
    assert found["name"] == ROAD["building_name"]
    assert "출구 검색 실패" in caplog.text
    assert not [w for w in ("37.51531", KEY) if w in caplog.text]


@pytest.mark.parametrize(
    "lat, lng, is_inside",
    [
        (37.42, 126.76, True),
        (37.70, 127.19, True),
        (37.4199, 127, False),
        (37.7001, 127, False),
        (37.5, 126.7599, False),
        (37.5, 127.1901, False),
    ],
)
def test_service_area_edges(api, me, kakao, lat, lng, is_inside):
    kakao["coord2address"] = [{"road_address": ROAD, "address": JIBUN}]
    assert search(api, me, lat=lat, lng=lng)[0]["is_in_service_area"] is is_inside


def test_text_wins_over_pin(api, me, kakao):
    kakao["keyword"] = [make_place("잠실야구장", ROAD["address_name"], "")]
    found = search(api, me, query="야구장", lat=37.5, lng=127)
    assert [place["name"] for place in found] == ["잠실야구장"]
    assert {name for name, _ in kakao["asked"]} == {"address", "keyword"}


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"query": "   "},
        {"lat": 37.5},
        {"lng": 127},
        {"lat": 90.1, "lng": 127},
        {"lat": 37.5, "lng": 180.1},
        {"lat": "nan", "lng": 127},
        {"lat": "", "lng": ""},
        {"query": "가" * 101},
        {"query": "잠실\x00"},
    ],
)
def test_wrong_input(api, me, kakao, params):
    search(api, me, 400, "INVALID_REQUEST", **params)
    assert kakao["asked"] == []


def test_missing_input_says_what_to_send(api, me, kakao):
    response = api.client.get(
        "/api/v1/customer/places", headers={"Authorization": f"Bearer {me}"}
    )
    assert response.json()["message"] == "검색어나 위치를 입력해 주세요."


def test_only_customers_can_search(api, kakao):
    search(api, None, 401, "UNAUTHORIZED", query="잠실")
    search(api, person(api, "driver").token, 401, "UNAUTHORIZED", query="잠실")
    assert kakao["asked"] == []


def raise_timeout(request):
    raise httpx.ReadTimeout("늦음", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        raise_timeout,
        lambda request: httpx.Response(401, json={"message": KEY}),
        lambda request: httpx.Response(429),
        lambda request: httpx.Response(500),
        lambda request: httpx.Response(200, text="<html>"),
        lambda request: httpx.Response(200, json=[]),
        lambda request: httpx.Response(200, json={}),
        lambda request: httpx.Response(200, json={"documents": None}),
        lambda request: httpx.Response(200, json={"documents": [{}]}),
    ],
)
def test_map_failure(api, me, kakao, monkeypatch, caplog, answer):
    from places import service

    monkeypatch.setattr(service, "transport", httpx.MockTransport(answer))
    monkeypatch.setattr(service.log, "propagate", True)
    search(api, me, 502, "MAP_UNAVAILABLE", query="우리집")
    search(api, me, 502, "MAP_UNAVAILABLE", lat=37.51531, lng=127.07301)
    assert caplog.text.count("장소 검색 실패") == 2
    # 검색어, 위치, 키는 로그에 남기지 않는다
    assert not [w for w in ("우리집", "37.51531", KEY) if w in caplog.text]


def test_no_key(api, me, kakao, monkeypatch):
    monkeypatch.delenv("KAKAO_REST_API_KEY")
    search(api, me, 502, "MAP_UNAVAILABLE", query="잠실")
    assert kakao["asked"] == []
