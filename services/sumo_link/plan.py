from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import median

import httpx
from fares.estimates import KOREA
from navigation import traffic
from prediction.egress import HourlyRides, Session, forecast_egress
from dispatch.zone_allocation import Zone, Vehicle, allocate

START = datetime(2024, 8, 3, 20, 45, tzinfo=KOREA)
# 2024-08-03 재현용 가정. 당일 20:45 점수와 팬미팅 종료 시각은 관측치가 아니다.
SHARES = {
    "baseball": {"A": 19, "B": 66, "C": 15},
    "fan": {"A": 15, "B": 8, "C": 77},
    "concert": {"A": 75, "B": 17, "C": 8},
}


def forecast(gap=10, fan_min=10):
    events = [
        Session("baseball", "잠실야구장", "BASEBALL", 15527, START + timedelta(minutes=40), gap),
        Session("fan", "실내체육관", "FAN_MEETING", 10000, START + timedelta(minutes=fan_min)),
        Session("concert", "학생체육관", "CONCERT", 2880, START + timedelta(minutes=15)),
    ]
    # 두 시간대 택시 수요 가정은 퇴장 인원 계산과 분리한다.
    hours = [HourlyRides(START.replace(hour=h, minute=0), rides) for h, rides in [(20, 60), (21, 310)]]
    now = START + timedelta(minutes=1)
    first = forecast_egress(events, hours, SHARES, now, True)
    last = forecast_egress(events, hours, SHARES, now + timedelta(hours=1), True)
    buckets = [
        [b["leaving_people"] for b in a["buckets"] + b["buckets"][:2]]
        for a, b in zip(first["sessions"], last["sessions"])
    ]
    # 퇴장 직전부터 최대 다섯 구간을 순차로 본다. 앞 구간에 보낸 차는 뒤 구간의 보유 대수다.
    zones = [Zone(k, 10, False) for k in "ABC"]
    assigned = []
    waves = []
    for bucket in first["zones"][0]["buckets"][:5]:
        fleet = [Vehicle(str(i), assigned[i] if i < len(assigned) else None) for i in range(30)]
        wave = allocate(first, bucket["from"], zones, fleet, 3)
        waves.append(wave)
        for row in sorted(wave["zones"], key=lambda z: -z["taxi_people"]):
            assigned.extend([row["zone_id"]] * row["new_count"])
        if len(assigned) == 30:
            break
    return {"gap": gap, "fan": fan_min, "buckets": buckets, "waves": waves, "order": assigned,
            "demand": dict(Counter(assigned))}


def speeds(items, now):
    usable = traffic.read_items(items, {}, now)
    by_name = defaultdict(dict)
    for row in items:
        name, link = row.get("roadName"), row.get("linkId")
        if name and link in usable:
            by_name[name][link] = usable[link].kmh
    return {name: median(values.values()) for name, values in by_name.items() if values}


async def read_traffic(key):
    if not key:
        return {}, None
    try:
        items = await traffic._fetch(key)
        now = datetime.now(KOREA)
        return speeds(items, now), now.strftime("%H:%M")
    except (httpx.HTTPError, TimeoutError, ValueError, LookupError, TypeError, AttributeError):
        # API 키가 포함될 수 있는 URL/응답 본문은 로그에 남기지 않는다.
        return {}, None
