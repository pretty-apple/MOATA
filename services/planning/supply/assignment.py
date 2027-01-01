"""부족한 자리에 서로 다른 차를 붙인다. 가까운 차부터 차례로 붙이면 다른 지점에만 갈 수 있는 차가 남아 채울 수 있는 자리를 비운다."""
from collections.abc import Hashable, Mapping, Sequence


def assign[Site: Hashable](levels: Sequence[Sequence[Site]], costs: Mapping[Site, Mapping[str, int]]) -> dict[str, Site]:
    """{차량: 지점}. levels는 채울 자리를 급한 순서로 묶은 것이고 같은 묶음의 자리는 똑같이 급하다. costs = {지점: {차량: 비용}}.

    앞의 묶음부터 채우되, 이미 붙인 차를 다른 지점으로 옮겨서 채울 수 있으면 옮긴다. 채운 자리 수는 가장 많고 비용의 합은 가장 작다.
    """
    held: dict[str, Site] = {}
    for level in levels:
        left = list(level)
        while left:
            found = [(change, need) for need in dict.fromkeys(left) if (change := _cheapest(need, costs, held))]
            if not found:
                break  # 이 자리를 채우려면 앞의 자리를 비워야 한다
            (_, steps), need = min(found, key=lambda f: (f[0][0], str(f[1])))
            held.update(steps)
            left.remove(need)
    return held


def _cheapest(need, costs: Mapping, held: Mapping) -> tuple[int, list[tuple]] | None:
    """need에 한 대를 더하는 가장 싼 변경 (늘어나는 비용, [(차량, 새 지점)]). 자리를 뺏긴 지점은 다른 차로 다시 채운다."""
    best = {need: 0}
    came: dict = {}
    for _ in range(len(costs)):  # 옮기는 비용이 음수일 수 있어 벨만-포드로 찾는다
        changed = False
        for site, spent in list(best.items()):
            for vehicle, cost in costs.get(site, {}).items():
                other = held.get(vehicle)
                if other is None or other == site:
                    continue
                total = spent + cost - costs[other][vehicle]
                if total < best.get(other, float("inf")):
                    best[other], came[other], changed = total, (vehicle, site), True
        if not changed:
            break
    ends = [(spent + cost, vehicle, site) for site, spent in best.items()
            for vehicle, cost in costs.get(site, {}).items() if vehicle not in held]
    if not ends:
        return None
    added, vehicle, site = min(ends, key=lambda e: (e[0], e[1], str(e[2])))
    steps = [(vehicle, site)]
    while site != need:
        vehicle, site = came[site]
        steps.append((vehicle, site))
    return added, steps
