"""일행을 (구간, 지점)에 나누는 배치. 먼저 온 일행을 다른 자리로 옮겨서 더 태울 수 있으면 옮긴다.

가까운 자리부터 차례로 채우면, 한 곳밖에 못 가는 일행이 자리를 잃는다. 앞선 우선순위의 일행은 옮길 수는 있어도 내보내지 않는다.
"""
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Hashable, Mapping, Sequence
from dataclasses import dataclass, replace

Node = tuple[int, str]  # (구간, 지점)
INFINITY = float("inf")
MAX_POINTS = 8  # 구간마다 배정 계산에 먼저 넣을 지점 수. 지점을 바꿔 볼 때마다 모든 일행을 다시 나누므로, 많으면 계획이 제시간에 끝나지 않는다
MAX_GROUPS = 30  # 묶음이 많으면 매번 처음부터 나누느라 10초를 넘길 수 있다
MAX_LOOKS = 5_000_000  # 지점이 많을 때 견줘 볼 자리 수. 일행과 지점이 어떻게 몰려 있든 M1에서 4초쯤이다


@dataclass(frozen=True)
class Group:
    """조건이 똑같은 일행의 묶음. 비용의 합만 같으면 누가 어디로 가든 같으므로 함께 푼다."""
    key: Hashable
    count: int
    priority: int
    costs: Mapping[Node, int]


class Rooms:
    """지점과 진입로의 한도. 둘 다 구간마다 차량 단위로 센다."""

    def __init__(self, capacity: Mapping[Node, int], lane_of: Mapping[str, str], lane_limits: Mapping[str, int]):
        self.capacity, self.lane_of, self.lane_limits = capacity, lane_of, lane_limits
        self.looked = 0  # 지금까지 견줘 본 자리 수. 걸린 시간에 비례한다
        self.is_by_site = False  # 비용이 같을 때 진입로 이름이 아니라 지점 번호로 고른다

    def lane(self, node: Node) -> tuple[int, str]:
        return node[0], self.lane_of[node[1]]


Placed = dict[Hashable, Counter]  # {묶음: {자리: 일행 수}}


def place(groups: Sequence[Group], rooms: Rooms, opening_cost: int, fixed: Collection[str] = ()) -> Placed:
    """우선순위대로 가장 많이 태우고, 그다음 (걷는 비용 + 여는 지점 × opening_cost)가 작아지게 지점을 줄인다.

    모든 조합을 세지 않는다. 지점을 하나씩 닫거나 바꿔 보며 더 나아지지 않을 때 멈춘다. 태우는 일행 수는 줄이지 않는다.
    fixed는 닫아 보지 않을 지점이다. 가는 것이 나은 일행이 있으면 늘 쓴다.
    구간별 지점 수나 전체 일행 묶음 수가 많으면 지점을 바꿀 때 자리를 잃은 일행만 다시 나눈다.
    """
    nodes = {n for g in groups for n in g.costs if rooms.capacity.get(n, 0) > 0}
    if nodes and (
        len(groups) > MAX_GROUPS
        or max(Counter(slot for slot, _ in nodes).values()) > MAX_POINTS
    ):
        return _place_many(groups, rooms, nodes, opening_cost, fixed)
    keep = {n for n in nodes if n[1] in fixed}
    best = _score(groups, _fill(groups, rooms, nodes), opening_cost)
    while True:
        used = best[2] | keep
        tries = [used - {n} for n in sorted(used - keep)] + [used - {n} | {m} for n in sorted(used - keep) for m in sorted(nodes - used) if m[0] == n[0]]
        found = min((_score(groups, _fill(groups, rooms, t), opening_cost) for t in tries), key=lambda s: s[:2], default=best)
        if found[:2] >= best[:2]:
            return best[3]
        best = found


def _place_many(groups: Sequence[Group], rooms: Rooms, nodes: set[Node], opening_cost: int, fixed: Collection[str]) -> Placed:
    """추린 지점에서 시작해 하나씩 닫고, 열고, 바꿔 본다. 그때마다 자리를 잃은 일행만 다시 앉힌다.

    견줘 본 자리가 MAX_LOOKS를 넘으면 멈춘다. 언제 멈춰도 태우는 일행 수는 같고, 시계를 보지 않아 같은 입력이면 결과가 같다.
    """
    def fill(at: set[Node], start: Placed) -> tuple:
        return best if rooms.looked > MAX_LOOKS else _score(groups, _fill(groups, rooms, at, start), opening_cost)

    rooms = Rooms(rooms.capacity, rooms.lane_of, rooms.lane_limits)
    rooms.is_by_site = True
    keep = {n for n in nodes if n[1] in fixed}
    whole = _fill(groups, rooms, nodes)
    best = _score(groups, whole, opening_cost)  # 여러 곳을 함께 열어야 나아지는 경우가 있어 모두 연 배치와도 견준다
    if rooms.looked < MAX_LOOKS // 4:  # 일행이 아주 많으면 한 번 나누는 데도 몇 초가 걸린다. 그때는 추리느라 여러 번 나누지 않는다
        best = min(best, _score(groups, _fill(groups, rooms, _narrow(groups, rooms, nodes, fixed)), opening_cost), key=lambda s: s[:2])
    while rooms.looked <= MAX_LOOKS:
        used = best[2] | keep
        wider = {}
        parts = [(sorted(nodes - used), whole)] if nodes - used else []
        while parts:  # 반씩 나눠 빼면 지점마다 whole에서 모두 빼는 것보다 빠르다
            more, start = parts.pop()
            made = fill(used | set(more), start)
            if len(more) == 1:
                wider[more[0]] = made
            else:
                parts += [(more[len(more) // 2:], made[3]), (more[:len(more) // 2], made[3])]
        found = min([fill(used - {n}, best[3]) for n in sorted(used - keep)] + [wider[m] for m in sorted(wider)], key=lambda s: s[:2], default=best)
        if found[:2] >= best[:2]:
            swaps = [fill(used - {n} | {m}, wider[m][3]) for n in sorted(used - keep) for m in sorted(wider) if m[0] == n[0]]
            found = min(swaps, key=lambda s: s[:2], default=best)
        if found[:2] >= best[:2]:
            break
        best = found
    return whole if best[3] is whole else _fill(groups, rooms, best[2] | keep)


def _narrow(groups: Sequence[Group], rooms: Rooms, nodes: set[Node], fixed: Collection[str]) -> set[Node]:
    """fixed와, 구간마다 전체 비용이 가장 많이 줄어드는 지점 MAX_POINTS곳. 비용이 같으면 번호가 앞선 지점이다.

    고른 곳만으로 다 태우지 못하면 모자란 만큼 지점을 더한다. 그래서 모든 지점을 넣었을 때보다 덜 태우는 일이 없다.
    """
    chosen = {n for n in nodes if n[1] in fixed}
    worst = 1 + 2 * max(0, *(c for g in groups for c in g.costs.values()))  # 아직 갈 곳이 없는 일행의 비용
    now = {g.key: min((g.costs[n] for n in chosen if n in g.costs), default=worst) for g in groups}
    for slot in sorted({n[0] for n in nodes}):
        left = sorted(n for n in nodes - chosen if n[0] == slot)
        for _ in range(min(MAX_POINTS, len(left))):
            best = max(left, key=lambda n: sum(g.count * max(0, now[g.key] - g.costs.get(n, worst)) for g in groups))
            left.remove(best)
            chosen.add(best)
            now = {g.key: min(now[g.key], g.costs.get(best, worst)) for g in groups}
    extra = worst * (1 + sum(g.count for g in groups))  # 고르지 않은 지점은 꼭 필요할 때만 쓰게 한다
    needed = _fill([replace(g, costs={n: c + extra * (n not in chosen) for n, c in g.costs.items()}) for g in groups], rooms, nodes)
    return chosen | {n for counts in needed.values() for n, count in counts.items() if count}


def _score(groups: Sequence[Group], placed: Placed, opening_cost: int) -> tuple:
    missed: Counter = Counter()
    cost = 0
    for g in groups:
        missed[g.priority] += g.count - sum(placed[g.key].values())
        cost += sum(g.costs[n] * count for n, count in placed[g.key].items())
    used = {n for counts in placed.values() for n, count in counts.items() if count}
    return tuple(missed[p] for p in sorted(missed)), cost + opening_cost * len(used), used, placed


def _fill(groups: Sequence[Group], rooms: Rooms, nodes: set[Node], start: Placed | None = None) -> Placed:
    """같은 우선순위는 함께 채운다. 묶음마다 따로 채우면 자리가 모자랄 때 더 먼 일행이 남는다.

    start를 주면 그 배치에서 nodes에 없는 자리의 일행만 다시 앉힌다. start는 nodes를 모두 넣어 이 함수로 만든 배치라야 한다.
    빠르지만, 진입로나 자리가 모자라면 걷는 비용이 가장 작지는 않을 수 있다. MAX_LOOKS를 넘으면 남은 일행을 앉히지 않고 멈춘다.
    """
    placed: Placed = {g.key: Counter({n: count for n, count in start[g.key].items() if n in nodes} if start else {}) for g in groups}
    left = {g.key: g.count - sum(placed[g.key].values()) for g in groups}
    groups = [replace(g, costs={n: c for n, c in g.costs.items() if n in nodes}) for g in groups]
    for priority in sorted({g.priority for g in groups}):
        level = [g for g in groups if g.priority == priority]
        while any(left[g.key] for g in level) and (start is None or rooms.looked <= MAX_LOOKS) and (found := _cheapest_path(level, left, groups, placed, rooms, nodes)):
            changes, count = found
            for key, node, step in changes:
                placed[key][node] += step * count
            left[changes[-1][0]] -= count
    return placed


def _cheapest_path(level: Sequence[Group], left: Mapping[Hashable, int], groups: Sequence[Group], placed: Placed, rooms: Rooms,
                   nodes: set[Node]) -> tuple[list, int] | None:
    """groups의 costs에는 nodes에 있는 자리만 있다. level의 남은 일행을 더 태우는 가장 싼 변경과 한 번에 태울 수 있는 수. [(묶음, 자리, +1 또는 -1)]이고 새로 탄 묶음이 마지막이다.

    자리가 차 있으면 그 자리의 일행을, 진입로가 차 있으면 그 진입로를 쓰는 일행을 다른 자리로 옮긴다.
    """
    at_node: Counter = Counter()
    here = defaultdict(list)  # {자리: [(묶음, 일행 수)]}
    for g in groups:
        for n, count in placed[g.key].items():
            if count:
                at_node[n] += count
                here[n].append((g, count))
    at_lane: Counter = Counter()
    members = defaultdict(list)
    for n in sorted(nodes):
        at_lane[rooms.lane(n)] += at_node[n]
        members[rooms.lane(n)].append(n)
    cost: dict[Hashable, float] = {}
    came: dict[Hashable, tuple] = {}
    queue: deque = deque()

    def reach(label, spent, before, moved, room) -> None:
        if room > 0 and spent < cost.get(label, INFINITY):
            cost[label], came[label] = spent, (before, moved, room)
            if label not in queue:
                queue.append(label)

    for group in level:
        for n, c in sorted(group.costs.items()):
            reach(("자리", n), c, None, [(group.key, n, 1)], left[group.key])
    while queue:
        kind, at = label = queue.popleft()
        if kind == "진입로":
            for n in members[at]:
                reach(("자리", n), cost[label], label, [], at_node[n])
            continue
        reach(("진입로", rooms.lane(at)), cost[label], label, [], rooms.capacity[at] - at_node[at])
        for other, count in here[at]:
            rooms.looked += len(other.costs)
            for n, c in other.costs.items():
                if n != at:
                    reach(("자리", n), cost[label] + c - other.costs[at], label, [(other.key, at, -1), (other.key, n, 1)], count)
    lane_room = {lane: rooms.lane_limits.get(lane[1], INFINITY) - at_lane[lane] for lane in members}
    if rooms.is_by_site:
        # 진입로를 거쳐 닿은 자리는 배치가 바뀌지 않는다. 진입로에 들어온 자리가 같은 비용의 끝 후보다
        ends = [(spent, label) for label, spent in cost.items()
                if label[0] == "자리" and came[label][1] and at_node[label[1]] < rooms.capacity[label[1]] and lane_room[rooms.lane(label[1])] > 0]
    else:
        ends = [(spent, label) for label, spent in cost.items() if label[0] == "진입로" and lane_room[label[1]] > 0]
    if not ends:
        return None
    kind, at = label = min(ends)[1]
    changes, room = [], lane_room[at] if kind == "진입로" else min(lane_room[rooms.lane(at)], rooms.capacity[at] - at_node[at])
    while label:
        before, moved, limit = came[label]
        changes += moved
        label, room = before, min(room, limit)
    return changes, int(room)
