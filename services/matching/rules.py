"""조 편성 규칙 (Redis 없이 테스트할 수 있게 따로 둔다).

shortcut: 도착지 방향(8방위)으로 묶고 3~4명씩 자른다. OR-Tools 경로 최적화가 붙으면 이 함수를 바꾼다.
"""
import math

MIN_SIZE, MAX_SIZE = 3, 4


def direction(req):
    """출발지 → 도착지 방향을 0~7(북, 북동, ... 북서)로."""
    dy = req["dest_lat"] - req["lat"]
    dx = (req["dest_lng"] - req["lng"]) * math.cos(math.radians(req["lat"]))
    deg = math.degrees(math.atan2(dx, dy)) % 360
    return int(((deg + 22.5) % 360) // 45)


def split_sizes(n):
    """n명을 3~4명 조로 나눌 크기 목록. 남는 사람은 다음 차례를 기다린다."""
    groups = math.ceil(n / MAX_SIZE)
    while groups and n < MIN_SIZE * groups:
        groups -= 1
    if not groups:
        return []
    used = min(n, MAX_SIZE * groups)
    base, extra = divmod(used, groups)
    return [base + 1] * extra + [base] * (groups - extra)


def form_groups(requests):
    """requests: [{id, lat, lng, dest_lat, dest_lng, created}] → [[id, ...], ...] 먼저 온 순서."""
    by_dir = {}
    for req in sorted(requests, key=lambda q: q["created"]):
        by_dir.setdefault(direction(req), []).append(req["id"])
    groups = []
    for ids in by_dir.values():
        start = 0
        for size in split_sizes(len(ids)):
            groups.append(ids[start:start + size])
            start += size
    return groups
