"""부족한 자리에 서로 다른 차를 붙인다. 가까운 차부터 차례로 붙이면 다른 지점에만 갈 수 있는 차가 남아 채울 수 있는 자리를 비운다."""
import heapq
from collections import defaultdict
from collections.abc import Callable, Hashable, Mapping, Sequence

Node = tuple[Hashable, Hashable]  # (지점, 차의 조건)
INFINITY = float("inf")


class Assignment:
    """{차량: 자리}. 이미 붙은 차는 다른 자리로 옮길 수는 있어도 빼지 않는다."""

    def __init__(self, rooms: Mapping[Node, int]):
        self.room = dict(rooms)
        self.held: dict[str, Node] = {}
        self.members: dict[Node, set[str]] = defaultdict(set)
        self.costs: dict[Node, dict[str, int]] = {n: {} for n in rooms}
        self.nodes: dict[Hashable, list[Node]] = defaultdict(list)
        for n in rooms:
            self.nodes[n[0]].append(n)

    def settle(self, vehicle: str, nodes: Sequence[Node]) -> bool:
        """이미 가기로 했거나 와 있는 차를 nodes 가운데 한 자리에 넣는다. 차 있으면 그 자리의 차를 옮긴다. 비용은 0이다."""
        for n in nodes:
            self.costs[n][vehicle] = 0
        return self._settle(vehicle, set())

    def _settle(self, vehicle: str, seen: set[Node]) -> bool:
        nodes = [n for n in self.costs if vehicle in self.costs[n]]
        for n in nodes:
            if self.room[n] > 0:
                self._move(vehicle, n)
                return True
        for n in nodes:
            if n not in seen:
                seen.add(n)
                if any(self._settle(other, seen) for other in sorted(self.members[n])):
                    self._move(vehicle, n)
                    return True
        return False

    def _move(self, vehicle: str, node: Node) -> None:
        if before := self.held.get(vehicle):
            self.members[before].discard(vehicle)
            self.room[before] += 1
        self.held[vehicle] = node
        self.members[node].add(vehicle)
        self.room[node] -= 1

    def fill(self, costs: Mapping[Node, Mapping[str, int]], rank: Callable[[Hashable, int], tuple]) -> None:
        """남은 자리를 새 차로 채운다. costs = {자리: {차량: 비용}}, rank(지점, 채운 수)가 작은 지점이 급하다.

        급한 정도가 같은 지점은 한 대씩 함께 채우고 비용의 합을 가장 작게 한다. 어떻게 옮겨도 못 채우는 지점은 순서에서 뺀다.
        """
        for n, cars in costs.items():
            self.costs[n].update(cars)
        self._free = {n: sorted((c, v) for v, c in cars.items() if v not in self.held) for n, cars in self.costs.items()}
        for cars in self._free.values():
            heapq.heapify(cars)
        self._gain = {n: {} for n in self.costs}  # {받을 자리: {내줄 자리: (늘어나는 비용, 차량)}}
        for n in self.costs:
            self._measure(n)
        active = {k for k, nodes in self.nodes.items() if any(self.room[n] > 0 for n in nodes)}
        while active:
            ranks = {k: rank(k, sum(len(self.members[n]) for n in self.nodes[k])) for k in active}
            first = min(ranks.values())
            level = {k for k in active if ranks[k] == first}
            while level and (done := self._add(level)) is not None:
                level.discard(done)
            active -= level
            active = {k for k in active if any(self.room[n] > 0 for n in self.nodes[k])}

    def _measure(self, giver: Node) -> None:
        """giver의 차를 다른 자리로 옮길 때 가장 싼 차. 차가 드나든 자리만 다시 센다."""
        for taker, costs in self.costs.items():
            if taker != giver:
                found = min(((costs[v] - self.costs[giver][v], v) for v in self.members[giver] if v in costs), default=None)
                if found:
                    self._gain[taker][giver] = found
                else:
                    self._gain[taker].pop(giver, None)

    def _add(self, keys: set[Hashable]) -> Hashable | None:
        """keys 가운데 한 지점에 가장 싸게 한 대를 더하고 그 지점을 준다. 옮기는 비용이 음수일 수 있어 벨만-포드로 찾는다."""
        best = {n: 0 for k in keys for n in self.nodes[k] if self.room[n] > 0}
        came: dict[Node, tuple[str | None, Node]] = {}
        queue = sorted(best, key=str)
        while queue:
            n = queue.pop(0)
            steps = [(giver, spent, v) for giver, (spent, v) in self._gain[n].items()]
            steps += [(other, 0, None) for other in self.nodes[n[0]] if other != n and self.room[other] > 0]  # 같은 지점의 다른 조건을 대신 채운다
            for to, spent, vehicle in steps:
                if best[n] + spent < best.get(to, INFINITY):
                    best[to], came[to] = best[n] + spent, (vehicle, n)
                    if to not in queue:
                        queue.append(to)
        ends = []
        for n, spent in best.items():
            while self._free[n] and self._free[n][0][1] in self.held:
                heapq.heappop(self._free[n])
            if self._free[n]:
                ends.append((spent + self._free[n][0][0], self._free[n][0][1], str(n), n))
        if not ends:
            return None
        _, vehicle, _, n = min(ends)
        moves, touched = [(vehicle, n)], {n}
        while n in came:
            vehicle, n = came[n]
            touched.add(n)
            if vehicle:
                moves.append((vehicle, n))
        for vehicle, node in moves:
            self._move(vehicle, node)
        for node in touched:
            self._measure(node)
        return n[0]
