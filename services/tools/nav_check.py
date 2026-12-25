import os
import random
import sys
import time
from dataclasses import dataclass
from statistics import mean, median

import httpx

from navigation.engine import Path, find_path
from navigation.graph import LatLng, load_graph
from navigation.service import EAST, NORTH, SOUTH, WEST

Pair = tuple[LatLng, LatLng]


@dataclass(frozen=True)
class Result:
    pair: Pair
    path: Path | None
    osrm: tuple[float, float] | None
    milliseconds: float

    @property
    def distance_ratio(self) -> float | None:
        if self.path and self.osrm and self.path.meters and self.osrm[0]:
            return self.path.meters / self.osrm[0]
        return None

    @property
    def time_ratio(self) -> float | None:
        if self.path and self.osrm and self.osrm[1]:
            return self.path.seconds / self.osrm[1]
        return None


def random_pairs(count: int) -> list[Pair]:
    pick = random.Random(2026)

    def point() -> LatLng:
        return round(pick.uniform(SOUTH, NORTH), 5), round(pick.uniform(WEST, EAST), 5)

    return [(point(), point()) for _ in range(count)]


def ask_osrm(client: httpx.Client, origin: LatLng,
             destination: LatLng) -> tuple[float, float] | None:
    where = ";".join(f"{lng},{lat}" for lat, lng in (origin, destination))
    response = client.get(f"/route/v1/driving/{where}",
                          params={"overview": "false", "radiuses": "300;300"})
    body = response.json()
    if body["code"] in ("NoRoute", "NoSegment"):
        return None
    response.raise_for_status()
    return body["routes"][0]["distance"], body["routes"][0]["duration"]


def compare(graph, pairs: list[Pair], ask) -> list[Result]:
    results = []
    for pair in pairs:
        began = time.perf_counter()
        path = find_path(graph, *pair)
        spent = (time.perf_counter() - began) * 1000
        results.append(Result(pair, path, ask(*pair), spent))
    return results


def report(results: list[Result]) -> None:
    both = [r for r in results if r.path and r.osrm]
    distances = [r.distance_ratio for r in both if r.distance_ratio is not None]
    durations = [r.time_ratio for r in both if r.time_ratio is not None]
    only_osrm = [r for r in results if r.osrm and not r.path]
    only_ours = [r for r in results if r.path and not r.osrm]
    print(f"{len(results)}쌍: 둘 다 성공 {len(both)}, 우리만 실패 {len(only_osrm)}, "
          f"OSRM만 실패 {len(only_ours)}")
    times = [r.milliseconds for r in results]
    print(f"우리 계산 시간: 평균 {mean(times):.0f}ms, 최대 {max(times):.0f}ms")
    for r in only_osrm:
        print("우리만 실패:", *r.pair)
    if distances:
        print(f"거리 비율(우리 ÷ OSRM) 중앙값 {median(distances):.2f}")
    if durations:
        print(f"시간 비율(우리 ÷ OSRM) 중앙값 {median(durations):.2f}")
    apart = [r for r in both if r.distance_ratio is not None
             and not 0.77 <= r.distance_ratio <= 1.3]
    print(f"거리 비율이 0.77~1.3을 벗어난 경로 {len(apart)}개")
    apart.sort(key=lambda r: max(r.distance_ratio, 1 / r.distance_ratio), reverse=True)
    for r in apart[:10]:
        print(f"  {r.distance_ratio:.2f}배: 우리 {r.path.meters / 1000:.2f}km, "
              f"OSRM {r.osrm[0] / 1000:.2f}km", *r.pair)


if __name__ == "__main__":
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    road_graph = load_graph(os.environ["NAV_GRAPH_FILE"])
    with httpx.Client(base_url=os.environ["OSRM_HOST"], timeout=10) as http:
        report(compare(road_graph, random_pairs(count),
                       lambda origin, destination: ask_osrm(http, origin, destination)))
