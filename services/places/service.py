"""장소 검색. 카카오 로컬 API로 찾는다.

https://developers.kakao.com/docs/latest/ko/local/dev-guide
"""

import asyncio
import logging
import os

import httpx

from core.http import ApiError
from navigation.graph import EAST, NORTH, SOUTH, WEST
from places.schemas import PlaceQuery

log = logging.getLogger("uvicorn.error")

KAKAO_LOCAL_URL = "https://dapi.kakao.com/v2/local/"
# 동 이름이나 길 이름만으로는 차를 부를 지점을 정할 수 없어, 번지까지 있는 주소만 쓴다
FULL_ADDRESS_TYPES = {"ROAD_ADDR", "REGION_ADDR"}
EXIT_CATEGORIES = ("지하철출구", "기차역출구")
AT_EXIT_METERS = 40
NEAR_EXIT_METERS = 100
transport: httpx.AsyncBaseTransport | None = None  # 테스트에서 바꾼다


def _unavailable() -> ApiError:
    return ApiError(502, "MAP_UNAVAILABLE", "장소를 검색할 수 없습니다.")


async def list_places(place_query: PlaceQuery) -> list[dict]:
    query, lat, lng = place_query.query, place_query.lat, place_query.lng
    if not query and (lat is None or lng is None):
        raise ApiError(400, "INVALID_REQUEST", "검색어나 위치를 입력해 주세요.")
    key = os.getenv("KAKAO_REST_API_KEY")
    if not key:
        log.error("KAKAO_REST_API_KEY가 없음")
        raise _unavailable()
    try:
        async with httpx.AsyncClient(
            base_url=KAKAO_LOCAL_URL,
            headers={"Authorization": f"KakaoAK {key}"},
            timeout=5,
            transport=transport,
        ) as client:
            if query:
                return await _find_by_text(client, query)
            return await _find_by_point(client, lat, lng)
    except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as e:
        # 검색어와 위치는 개인정보라 적지 않는다
        status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else ""
        log.error("장소 검색 실패: %s %s", type(e).__name__, status)
        raise _unavailable() from None


async def _find_by_text(client: httpx.AsyncClient, query: str) -> list[dict]:
    """번지까지 맞는 주소를 먼저, 이름으로 찾은 장소를 그다음에 준다."""
    addresses, places = await asyncio.gather(
        _fetch(client, "search/address.json", query=query),
        _fetch(client, "search/keyword.json", query=query),
    )
    return [
        _to_place(*_name_and_address(found), found["y"], found["x"])
        for found in addresses
        if found["address_type"] in FULL_ADDRESS_TYPES
    ] + [
        _to_place(
            found["place_name"],
            found["road_address_name"] or found["address_name"],
            found["y"],
            found["x"],
        )
        for found in places
    ]


async def _find_by_point(
    client: httpx.AsyncClient, lat: float, lng: float
) -> list[dict]:
    """핀이 놓인 곳의 주소. 좌표는 핀 그대로 준다. 바다나 국외면 빈 목록이다."""
    found, nearest = await asyncio.gather(
        _fetch(client, "geo/coord2address.json", x=lng, y=lat),
        _find_exit(client, lat, lng),
    )
    return [
        _to_place(*_name_at_pin(*_name_and_address(address), nearest), lat, lng)
        for address in found
    ]


async def _find_exit(
    client: httpx.AsyncClient, lat: float, lng: float
) -> tuple[str, int] | None:
    try:
        found = await _fetch(
            client,
            "search/keyword.json",
            query="출구",
            x=lng,
            y=lat,
            radius=NEAR_EXIT_METERS,
            sort="distance",
        )
        exits = [
            (place["place_name"], int(place["distance"]))
            for place in found
            if place["place_name"]
            and place["category_name"].endswith(EXIT_CATEGORIES)
        ]
    except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as e:
        log.warning("출구 검색 실패: %s", type(e).__name__)
        return None
    return min(exits, key=lambda one: one[1], default=None)


def _is_station(name: str, exit_name: str) -> bool:
    station = exit_name.partition(" ")[0]
    line = name.replace(" ", "").removeprefix(station)
    return name.startswith(station) and (not line or line.endswith("선"))


def _name_at_pin(
    name: str, address: str, nearest: tuple[str, int] | None
) -> tuple[str, str]:
    if nearest and nearest[1] <= AT_EXIT_METERS:
        return nearest[0], address
    if nearest and (name == address or _is_station(name, nearest[0])):
        return f"{nearest[0]} 근처", address
    return name, address


async def _fetch(client: httpx.AsyncClient, path: str, **params) -> list[dict]:
    response = await client.get(path, params=params)
    return response.raise_for_status().json()["documents"]


def _name_and_address(found: dict) -> tuple[str, str]:
    """건물 이름이 없으면 주소를 이름으로 쓴다. 도로명 주소가 없는 곳도 있다."""
    road = found["road_address"] or {}
    address = road.get("address_name") or found["address"]["address_name"]
    return road.get("building_name") or address, address


def _to_place(name: str, address: str, lat: str | float, lng: str | float) -> dict:
    lat, lng = float(lat), float(lng)
    return {
        "name": name,
        "address": address,
        "lat": lat,
        "lng": lng,
        # 서비스 지역은 길찾기 지도가 있는 범위와 같다
        "is_in_service_area": SOUTH <= lat <= NORTH and WEST <= lng <= EAST,
    }
