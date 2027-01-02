import gzip
import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from navigation.walking import CROSSING, EAST, MAP_FILE, NORTH, SCALE, SOUTH, STAIRS, WEST

WALKWAYS = {"footway", "path", "pedestrian", "steps", "living_street", "residential", "service", "unclassified", "track", "road"}
BIG_ROADS = {road + link for road in ("motorway", "trunk", "primary", "secondary", "tertiary") for link in ("", "_link")}
UNUSABLE = BIG_ROADS | {"corridor", "elevator", "platform", "construction", "proposed"}
FOOT_ALLOWED = {"yes", "designated", "permissive"}
CLOSED = {"no", "private"}


def is_open(tags: dict[str, str]) -> bool:
    foot = tags.get("foot")
    return foot in FOOT_ALLOWED or foot not in CLOSED and tags.get("access") not in CLOSED


def is_walkable(tags: dict[str, str]) -> bool:
    kind, foot = tags.get("highway"), tags.get("foot")
    return (kind is not None and kind not in UNUSABLE and (kind in WALKWAYS or foot in FOOT_ALLOWED)
            and foot != "use_sidepath" and tags.get("indoor") != "yes" and is_open(tags))


def mark_way(tags: dict[str, str]) -> int:
    is_crossing = "crossing" in (tags.get("highway"), tags.get("footway"), tags.get("path"))
    return STAIRS * (tags["highway"] == "steps") | CROSSING * is_crossing


def read_ways(osm: str | Path) -> tuple[dict[int, tuple[int, int]], dict[tuple[int, int], int]]:
    points, segments, ways, big_road_nodes = {}, {}, [], set()
    events = ET.iterparse(osm, events=("start", "end"))
    _, root = next(events)
    for event, item in events:
        if event == "start" or item.tag not in ("node", "way", "relation"):
            continue
        tags = {tag.get("k"): tag.get("v") for tag in item.iter("tag")}
        if item.tag == "node":
            lat, lng = float(item.get("lat")), float(item.get("lon"))
            if SOUTH <= lat <= NORTH and WEST <= lng <= EAST and is_open(tags) and tags.get("locked") != "yes":
                points[int(item.get("id"))] = round(lat * SCALE), round(lng * SCALE)
        elif item.tag == "way":
            refs = [int(nd.get("ref")) for nd in item.iter("nd")]
            if tags.get("highway") in BIG_ROADS:
                big_road_nodes.update(refs)
            elif is_walkable(tags):
                ways.append((refs, mark_way(tags)))
        root.clear()
    for refs, mark in ways:
        if big_road_nodes.isdisjoint(refs):
            mark &= ~CROSSING
        for a, b in zip(refs, refs[1:]):
            if a != b and a in points and b in points:
                pair = min(a, b), max(a, b)
                segments[pair] = segments.get(pair, mark) & mark
    return points, segments


def find_parts(segments: dict[tuple[int, int], int]) -> list[list[int]]:
    links = defaultdict(list)
    for a, b in segments:
        links[a].append(b)
        links[b].append(a)
    parts, seen = [], set()
    for first in sorted(links):
        if first in seen:
            continue
        part, waiting = [], [first]
        seen.add(first)
        while waiting:
            node = waiting.pop()
            part.append(node)
            for other in links[node]:
                if other not in seen:
                    seen.add(other)
                    waiting.append(other)
        parts.append(sorted(part))
    return sorted(parts, key=lambda part: (-len(part), part[0]))


def pack(osm: str | Path, out: str | Path) -> dict:
    points, segments = read_ways(osm)
    index = {node: i for i, node in enumerate(find_parts(segments)[0])}
    made = {"points": [points[node] for node in index],
            "edges": [[index[a], index[b], mark] for (a, b), mark in sorted(segments.items()) if a in index]}
    with open(out, "wb") as file, gzip.GzipFile("", "wb", 9, file, mtime=0) as packed:
        packed.write(json.dumps(made, separators=(",", ":")).encode())
    return made


if __name__ == "__main__":
    osm, out = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else MAP_FILE
    made = pack(osm, out)
    print(f"점 {len(made['points'])}개, 선분 {len(made['edges'])}개, {Path(out).stat().st_size:,}바이트")
