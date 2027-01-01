"""일행을 (구간, 지점)에 나누는 배치. 먼저 온 일행을 다른 자리로 옮겨서 더 태울 수 있으면 옮긴다.

가까운 자리부터 차례로 채우면, 한 곳밖에 못 가는 일행이 자리를 잃는다. 앞선 우선순위의 일행은 옮길 수는 있어도 내보내지 않는다.
"""
from collections import Counter, defaultdict, deque
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass

Node = tuple[int, str]  # (구간, 지점)
INFINITY = float("inf")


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

    def lane(self, node: Node) -> tuple[int, str]:
        return node[0], self.lane_of[node[1]]


Placed = dict[Hashable, Counter]  # {묶음: {자리: 일행 수}}


def place(groups: Sequence[Group], rooms: Rooms, opening_cost: int) -> Placed:
    """우선순위대로 가장 많이 태우고, 그다음 (걷는 비용 + 여는 지점 × opening_cost)가 작아지게 지점을 줄인다.

    모든 조합을 세지 않는다. 지점을 하나씩 닫거나 바꿔 보며 더 나아지지 않을 때 멈춘다. 태우는 일행 수는 줄이지 않는다.
    """
    nodes = {n for g in groups for n in g.costs if rooms.capacity.get(n, 0) > 0}
    best = _score(groups, _fill(groups, rooms, nodes), opening_cost)
    used = best[2]
    while True:
        tries = [used - {n} for n in sorted(used)] + [used - {n} | {m} for n in sorted(used) for m in sorted(nodes - used) if m[0] == n[0]]
        found = min((_score(groups, _fill(groups, rooms, t), opening_cost) for t in tries), key=lambda s: s[:2], default=best)
        if found[:2] >= best[:2]:
            return best[3]
        best, used = found, found[2]


def _score(groups: Sequence[Group], placed: Placed, opening_cost: int) -> tuple:
    missed: Counter = Counter()
    cost = 0
    for g in groups:
        missed[g.priority] += g.count - sum(placed[g.key].values())
        cost += sum(g.costs[n] * count for n, count in placed[g.key].items())
    used = {n for counts in placed.values() for n, count in counts.items() if count}
    return tuple(missed[p] for p in sorted(missed)), cost + opening_cost * len(used), used, placed


def _fill(groups: Sequence[Group], rooms: Rooms, nodes: set[Node]) -> Placed:
    """같은 우선순위는 함께 채운다. 묶음마다 따로 채우면 자리가 모자랄 때 더 먼 일행이 남는다."""
    placed: Placed = {g.key: Counter() for g in groups}
    left = {g.key: g.count for g in groups}
    for priority in sorted({g.priority for g in groups}):
        level = [g for g in groups if g.priority == priority]
        while found := _cheapest_path(level, left, groups, placed, rooms, nodes):
            changes, count = found
            for key, node, step in changes:
                placed[key][node] += step * count
            left[changes[-1][0]] -= count
    return placed


def _cheapest_path(level: Sequence[Group], left: Mapping[Hashable, int], groups: Sequence[Group], placed: Placed, rooms: Rooms,
                   nodes: set[Node]) -> tuple[list, int] | None:
    """level의 남은 일행을 더 태우는 가장 싼 변경과 한 번에 태울 수 있는 수. [(묶음, 자리, +1 또는 -1)]이고 새로 탄 묶음이 마지막이다.

    자리가 차 있으면 그 자리의 일행을, 진입로가 차 있으면 그 진입로를 쓰는 일행을 다른 자리로 옮긴다.
    """
    at_node: Counter = Counter()
    for counts in placed.values():
        at_node.update(counts)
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
            if n in nodes:
                reach(("자리", n), c, None, [(group.key, n, 1)], left[group.key])
    while queue:
        kind, at = label = queue.popleft()
        if kind == "진입로":
            for n in members[at]:
                reach(("자리", n), cost[label], label, [], at_node[n])
            continue
        reach(("진입로", rooms.lane(at)), cost[label], label, [], rooms.capacity[at] - at_node[at])
        for other in groups:
            if placed[other.key][at]:
                for n, c in other.costs.items():
                    if n in nodes and n != at:
                        reach(("자리", n), cost[label] + c - other.costs[at], label, [(other.key, at, -1), (other.key, n, 1)], placed[other.key][at])
    ends = [(spent, label) for label, spent in cost.items()
            if label[0] == "진입로" and at_lane[label[1]] < rooms.lane_limits.get(label[1][1], INFINITY)]
    if not ends:
        return None
    label = min(ends)[1]
    changes, room = [], rooms.lane_limits.get(label[1][1], INFINITY) - at_lane[label[1]]
    while label:
        before, moved, limit = came[label]
        changes += moved
        label, room = before, min(room, limit)
    return changes, int(room)
