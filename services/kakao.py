"""카카오 호출 두 가지: 로그인 토큰 확인, 장소 검색. 키는 서버에만 있다."""
import os

import httpx
from fastapi import HTTPException

client = httpx.AsyncClient(timeout=5)  # 연결을 돌려 쓴다


async def get(url: str, failed: str, **kwargs) -> httpx.Response:
    """카카오가 느리거나 멈추면 502. 401(토큰 만료)은 부른 쪽이 본다."""
    try:
        res = await client.get(url, **kwargs)
    except httpx.HTTPError:
        raise HTTPException(502, failed)
    if res.status_code not in (200, 401):
        raise HTTPException(502, failed)
    return res


async def user_id(access_token: str) -> str:
    """앱이 받은 카카오 토큰이 우리 앱(KAKAO_APP_ID) 것인지 확인하고 'kakao:<회원번호>'를 돌려준다."""
    app_id = os.getenv("KAKAO_APP_ID")
    if not app_id:
        raise HTTPException(503, "카카오 로그인 설정(KAKAO_APP_ID)이 없어요.")
    res = await get("https://kapi.kakao.com/v1/user/access_token_info", "카카오 로그인이 잠시 안 돼요. 조금 뒤 다시 해 주세요.",
                    headers={"Authorization": f"Bearer {access_token}"})
    if res.status_code == 401:
        raise HTTPException(401, "카카오 로그인이 만료됐어요. 다시 로그인해 주세요.")
    info = res.json()
    if str(info.get("app_id")) != app_id:  # 다른 앱에서 받은 토큰으로 들어오는 걸 막는다
        raise HTTPException(401, "이 앱의 카카오 로그인이 아니에요.")
    return f"kakao:{info['id']}"


async def places(query: str, lat: float | None, lng: float | None) -> list[dict]:
    key = os.getenv("KAKAO_REST_KEY")
    if not key:
        raise HTTPException(503, "장소 검색 설정(KAKAO_REST_KEY)이 없어요.")
    params = {"query": query, **({"x": lng, "y": lat, "sort": "distance"} if lat is not None and lng is not None else {})}
    failed = "장소 검색이 잠시 안 돼요."
    res = await get("https://dapi.kakao.com/v2/local/search/keyword.json", failed, params=params, headers={"Authorization": f"KakaoAK {key}"})
    if res.status_code == 401:  # 우리 REST 키가 틀렸다. 사용자가 다시 로그인할 일이 아니다
        raise HTTPException(502, failed)
    return [{"name": d["place_name"], "address": d["road_address_name"] or d["address_name"], "lat": float(d["y"]), "lng": float(d["x"])}
            for d in res.json()["documents"]]
