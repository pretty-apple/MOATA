import csv
import hashlib
import io
import json
import math
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from navigation.graph import (
    METERS_PER_DEGREE, Graph, LatLng, cell_of, load_graph)

SAMPLE_METERS = 20
MAX_METERS = 25
MAX_DEGREES = 30
UNNAMED_MAX_METERS = 12
UNNAMED_MAX_DEGREES = 20
MAX_LENGTH_GAP = 0.2
MIN_LENGTH_GAP_METERS = 5
MIN_COVER = 0.7
NAME_BONUS_METERS = 15
LEAVING_PENALTY_METERS = 10
CLEAR_GAP_METERS = 5
SPLIT_SLACK_METERS = 5
JOIN_SLACK_METERS = 25
EXPRESSWAY_RANKS = {"101", "102"}
EXPRESSWAYS = {"motorway", "trunk", "motorway_link", "trunk_link"}
SMALL_ROADS = {"unclassified", "residential", "living_street"}
SKIPPED_ROADS = {"service"}
LNG_METERS = METERS_PER_DEGREE * math.cos(math.radians(37.56))

XY = tuple[float, float]
Piece = tuple[str, float, float]


@dataclass(frozen=True)
class Link:
    id: str
    name: str
    rank: str
    start: str
    end: str
    points: tuple[LatLng, ...]


@dataclass(frozen=True)
class Matched:
    pieces: dict[int, tuple[Piece, ...]]
    unclear: int
    compared: int


@dataclass(frozen=True)
class Run:
    link: int
    begin: float
    finish: float
    link_begin: float
    link_finish: float
    cost: float


class Line:
    def __init__(self, points: tuple[LatLng, ...]):
        self.xy = [(lng * LNG_METERS, lat * METERS_PER_DEGREE) for lat, lng in points]
        self.marks = [0.0]
        for a, b in zip(self.xy, self.xy[1:]):
            self.marks.append(self.marks[-1] + math.dist(a, b))
        self.meters = self.marks[-1]

    def samples(self) -> list[tuple[float, XY, XY]]:
        count = max(3, math.ceil(self.meters / SAMPLE_METERS))
        found, i = [], 1
        for k in range(count):
            mark = (k + 0.5) / count * self.meters
            while self.marks[i] < mark:
                i += 1
            (x, y), (x2, y2) = self.xy[i - 1], self.xy[i]
            length = self.marks[i] - self.marks[i - 1]
            ux, uy = (x2 - x) / length, (y2 - y) / length
            ahead = mark - self.marks[i - 1]
            found.append((mark, (x + ux * ahead, y + uy * ahead), (ux, uy)))
        return found


def read_links(path: str) -> list[Link]:
    links = []
    with open(path, encoding="utf-8") as lines:
        for line in lines:
            item = json.loads(line)
            info, shape = item["properties"], item["geometry"]
            parts = shape["coordinates"]
            if shape["type"] == "LineString":
                parts = [parts]
            if len(parts) != 1:
                continue
            links.append(Link(info["LINK_ID"], (info["ROAD_NAME"] or "").strip(" -"),
                              info["ROAD_RANK"], info["F_NODE"], info["T_NODE"],
                              tuple((lat, lng) for lng, lat in parts[0])))
    return links


def match_roads(graph: Graph, links: list[Link]) -> Matched:
    lines = [Line(link.points) for link in links]
    cells: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for number, link in enumerate(links):
        for i, (a, b) in enumerate(zip(link.points, link.points[1:])):
            for cell in _cells_between(a, b, 0):
                cells[cell].append((number, i))

    chosen: dict[int, list[Run]] = {}
    unclear = compared = 0
    for edge in graph.edges:
        if edge.highway in SKIPPED_ROADS or not edge.meters:
            continue
        line = Line(edge.points)
        south, north = min(p[0] for p in edge.points), max(p[0] for p in edge.points)
        west, east = min(p[1] for p in edge.points), max(p[1] for p in edge.points)
        nearby = {piece for cell in _cells_between((south, west), (north, east), MAX_METERS)
                  for piece in cells.get(cell, ())}
        compared += len(nearby)
        runs = _runs(edge, line, links, lines, _in_reach(line, lines, nearby))
        picked = _pick(runs, links)
        if picked:
            chosen[edge.id] = picked
        elif runs:
            unclear += 1

    chosen = _one_road_per_link(chosen)
    pieces = {}
    for edge_id, runs in chosen.items():
        meters = Line(graph.edges[edge_id].points).meters
        if sum(run.finish - run.begin for run in runs) >= MIN_COVER * meters:
            found = [(links[run.link].id, _ratio(run.begin, meters), _ratio(run.finish, meters))
                     for run in runs]
            found = [piece for piece in found if piece[1] < piece[2]]
            if any(a[2] > b[1] for a, b in zip(found, found[1:])):
                unclear += 1
            elif found:
                pieces[edge_id] = tuple(found)
    return Matched(pieces, unclear, compared)


def _ratio(mark: float, meters: float) -> float:
    if mark < 1:
        return 0.0
    return 1.0 if mark > meters - 1 else round(mark / meters, 6)


def _cells_between(a: LatLng, b: LatLng, margin: float):
    lat, lng = margin / METERS_PER_DEGREE, margin / LNG_METERS
    row, col = cell_of((min(a[0], b[0]) - lat, min(a[1], b[1]) - lng))
    row2, col2 = cell_of((max(a[0], b[0]) + lat, max(a[1], b[1]) + lng))
    return [(r, c) for r in range(row, row2 + 1) for c in range(col, col2 + 1)]


def _in_reach(line: Line, lines: list[Line], nearby) -> dict[int, list[int]]:
    west = min(x for x, _ in line.xy) - MAX_METERS
    east = max(x for x, _ in line.xy) + MAX_METERS
    south = min(y for _, y in line.xy) - MAX_METERS
    north = max(y for _, y in line.xy) + MAX_METERS
    found = defaultdict(list)
    for number, i in nearby:
        (x, y), (x2, y2) = lines[number].xy[i:i + 2]
        if (max(x, x2) >= west and min(x, x2) <= east
                and max(y, y2) >= south and min(y, y2) <= north):
            found[number].append(i)
    return found


def _runs(edge, line: Line, links: list[Link], lines: list[Line],
          in_reach: dict[int, list[int]]) -> list[Run]:
    samples = line.samples()
    runs = []
    for number, parts in in_reach.items():
        link, other = links[number], lines[number]
        is_expressway = link.rank in EXPRESSWAY_RANKS
        if is_expressway and edge.highway in SMALL_ROADS:
            continue
        ours, theirs = _plain_name(edge.name), _plain_name(link.name)
        same_name = ours != "" and ours == theirs
        if (ours and theirs and not same_name
                and is_expressway != (edge.highway in EXPRESSWAYS)):
            continue
        limits = ((MAX_METERS, MAX_DEGREES) if same_name
                  else (UNNAMED_MAX_METERS, UNNAMED_MAX_DEGREES))
        hits = [_project(other, parts, point, way, *limits) for _, point, way in samples]
        first = 0
        for k in range(1, len(hits) + 1):
            if k < len(hits) and _continues(hits[k - 1], hits[k]):
                continue
            if hits[first]:
                run = _make_run(number, samples, hits, first, k - 1, line, other)
                if run:
                    bonus = NAME_BONUS_METERS * same_name
                    runs.append(Run(*run[:-1], run[-1] - bonus))
            first = k
    return runs


def _continues(before, after) -> bool:
    return bool(before and after and after[0] >= before[0])


def _plain_name(name: str) -> str:
    return name.replace(" ", "").replace("도로", "로")


def _project(line: Line, parts: list[int], point: XY, way: XY, max_meters: float,
             max_degrees: float):
    best = None
    min_cosine = math.cos(math.radians(max_degrees))
    px, py = point
    last = len(line.xy) - 2
    for i in parts:
        (x, y), (x2, y2) = line.xy[i:i + 2]
        dx, dy = x2 - x, y2 - y
        length = math.hypot(dx, dy)
        if not length or (dx * way[0] + dy * way[1]) / length < min_cosine:
            continue
        ratio = ((px - x) * dx + (py - y) * dy) / length**2
        if (ratio < 0 and i == 0) or (ratio > 1 and i == last):
            continue
        ratio = min(1.0, max(0.0, ratio))
        meters = math.hypot(x + dx * ratio - px, y + dy * ratio - py)
        if meters <= max_meters and (best is None or meters < best[1]):
            best = line.marks[i] + length * ratio, meters
    return best


def _make_run(number, samples, hits, first, last, line: Line, other: Line):
    start, end = samples[first][0], samples[last][0]
    link_start, link_end = hits[first][0], hits[last][0]
    driven = end - start
    gap = abs(link_end - link_start - driven)
    if gap > max(MIN_LENGTH_GAP_METERS, MAX_LENGTH_GAP * driven):
        return None
    step = line.meters / len(samples)
    link_rest = other.meters - link_end
    leaves_before = first > 0 and link_start > step
    leaves_after = last < len(samples) - 1 and link_rest > step
    before = step / 2 if leaves_before else min(start, link_start)
    after = step / 2 if leaves_after else min(line.meters - end, link_rest)
    cost = sum(hit[1] for hit in hits[first:last + 1]) / (last - first + 1)
    return (number, start - before, end + after, link_start - before, link_end + after,
            cost + LEAVING_PENALTY_METERS * (leaves_before + leaves_after))


def _pick(runs: list[Run], links: list[Link]) -> list[Run]:
    picked: list[Run] = []
    unclear: set[int] = set()
    for run in sorted(runs, key=lambda r: (r.cost, r.link, r.begin)):
        blocked = [i for i, p in enumerate(picked)
                   if _overlap(run.begin, run.finish, p.begin, p.finish)
                   > (JOIN_SLACK_METERS if _joined(run, p, links) else SPLIT_SLACK_METERS)]
        if not blocked:
            picked.append(run)
            continue
        unclear.update(i for i in blocked if run.cost - picked[i].cost < CLEAR_GAP_METERS)
    twice = {link for link, count in Counter(run.link for run in picked).items() if count > 1}
    clear = sorted((run for i, run in enumerate(picked)
                    if i not in unclear and run.link not in twice), key=lambda r: r.begin)
    for i, (a, b) in enumerate(zip(clear, clear[1:])):
        if a.finish > b.begin:
            middle = (a.finish + b.begin) / 2
            clear[i], clear[i + 1] = replace(a, finish=middle), replace(b, begin=middle)
    return [run for run in clear if run.finish > run.begin]


def _joined(a: Run, b: Run, links: list[Link]) -> bool:
    if b.begin < a.begin:
        a, b = b, a
    node = links[a.link].end
    return node != "" and node == links[b.link].start and a.finish < b.finish


def _overlap(begin: float, finish: float, begin2: float, finish2: float) -> float:
    return min(finish, finish2) - max(begin, begin2)


def _one_road_per_link(chosen: dict[int, list[Run]]) -> dict[int, list[Run]]:
    claims = sorted((run.cost, edge_id, i) for edge_id, runs in chosen.items()
                    for i, run in enumerate(runs))
    taken: dict[int, list[tuple[int, Run]]] = defaultdict(list)
    unclear: set[tuple[int, Run]] = set()
    for _, edge_id, i in claims:
        run = chosen[edge_id][i]
        blocked = [other for other in taken[run.link] if _same_place(run, other[1])]
        if not blocked:
            taken[run.link].append((edge_id, run))
        unclear.update(other for other in blocked
                       if run.cost - other[1].cost < CLEAR_GAP_METERS)
    kept: dict[int, list[Run]] = defaultdict(list)
    for owners in taken.values():
        for edge_id, run in owners:
            if (edge_id, run) not in unclear:
                kept[edge_id].append(run)
    return {i: sorted(runs, key=lambda r: r.begin) for i, runs in kept.items()}


def _same_place(a: Run, b: Run) -> bool:
    shorter = min(a.link_finish - a.link_begin, b.link_finish - b.link_begin)
    return _overlap(a.link_begin, a.link_finish, b.link_begin, b.link_finish) > shorter / 2


def _sha256(path: str | Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write_files(graph: Graph, matched: Matched, osm_path: str, nodelink_version: str,
                nodelink_files: list[str], out: str) -> None:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\n")
    writer.writerow(("edge_id", "link_id", "begin", "finish"))
    for edge_id, pieces in sorted(matched.pieces.items()):
        writer.writerows((edge_id, *piece) for piece in pieces)
    Path(out + ".csv").write_text(text.getvalue(), encoding="utf-8")
    Path(out + ".json").write_text(json.dumps({
        "graph_version": graph.version,
        "osm_sha256": _sha256(osm_path),
        "links_sha256": _sha256(out + ".csv"),
        "nodelink_version": nodelink_version,
        "nodelink_sha256": {Path(p).name: _sha256(p) for p in nodelink_files},
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "limits": {
            "max_meters": MAX_METERS, "max_degrees": MAX_DEGREES,
            "unnamed_max_meters": UNNAMED_MAX_METERS,
            "unnamed_max_degrees": UNNAMED_MAX_DEGREES,
            "max_length_gap": MAX_LENGTH_GAP, "min_cover": MIN_COVER,
            "name_bonus_meters": NAME_BONUS_METERS,
            "leaving_penalty_meters": LEAVING_PENALTY_METERS,
            "clear_gap_meters": CLEAR_GAP_METERS,
            "split_slack_meters": SPLIT_SLACK_METERS,
            "join_slack_meters": JOIN_SLACK_METERS},
    }, ensure_ascii=False, indent=1), encoding="utf-8")


def report(graph: Graph, matched: Matched) -> str:
    total, covered = Counter(), Counter()
    for edge in graph.edges:
        total[edge.highway] += edge.meters
        covered[edge.highway] += edge.meters * sum(
            f - b for _, b, f in matched.pieces.get(edge.id, ()))
    rows = [f"{kind:16} {total[kind] / 1000:8.0f}km {covered[kind] / total[kind]:6.1%}"
            for kind in sorted(total, key=total.get, reverse=True)]
    split = sum(len(p) > 1 for p in matched.pieces.values())
    return "\n".join([*rows, f"짝지은 도로 {len(matched.pieces)}개, 둘 이상에 걸친 도로 "
                      f"{split}개, 나눌 수 없어 뺀 도로 {matched.unclear}개"])


def main() -> None:
    osm, links, folder, version, out = sys.argv[1:]
    started = time.perf_counter()
    graph = load_graph(osm)
    matched = match_roads(graph, read_links(links))
    write_files(graph, matched, osm, version, sorted(map(str, Path(folder).glob("MOCT_LINK.*"))),
                out)
    print(report(graph, matched))
    print(f"걸린 시간 {time.perf_counter() - started:.0f}초")


if __name__ == "__main__":
    main()
