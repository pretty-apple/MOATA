from dataclasses import dataclass

from navigation.engine import Path, cut
from navigation.graph import (
    STRAIGHT_MAX_DEGREES, UTURN_MAX_CROSSING_METERS, UTURN_MIN_DEGREES, Edge, Graph,
    bearing, cell_of, is_reverse)
from navigation.schemas import Maneuver

ANGLE_METERS = 20
SAME_ROAD_MAX_DEGREES = 90
BEND_MAX_DEGREES = 45


@dataclass(frozen=True)
class Turn:
    type: str
    degrees: float
    along: float
    before: Edge
    after: Edge


def make_maneuvers(graph: Graph, path: Path, point_id: str,
                   start_meters: float = 0.0) -> list[Maneuver]:
    edges = [graph.edges[i] for i in path.edge_ids]
    end_meters = start_meters + path.meters
    along = (end_meters - path.end.fraction * edges[-1].meters
             - sum(edge.meters for edge in edges[1:-1]))
    turns = []
    for before, after in zip(edges, edges[1:]):
        found = _turn_at(graph, before, after)
        if found:
            turns.append(Turn(*found, along, before, after))
        along += after.meters

    maneuvers = []
    if path.turns_at_start:
        lat, lng = path.points[0]
        maneuvers.append(Maneuver(type="turn", modifier="uturn", name=edges[0].name,
                                  lat=lat, lng=lng, along_meters=round(start_meters)))
    while turns:
        first = turns[0]
        size = _uturn_size(turns)
        modifier = "uturn" if size else "right" if first.degrees > 0 else "left"
        used = size or 1
        lat, lng = first.before.points[-1]
        maneuvers.append(Maneuver(
            type=first.type, modifier=modifier, name=turns[used - 1].after.name,
            lat=lat, lng=lng, along_meters=round(first.along)))
        del turns[:used]
    lat, lng = path.points[-1]
    return [*maneuvers, Maneuver(
        type="arrive", name=edges[-1].name, lat=lat, lng=lng,
        along_meters=round(end_meters), point_id=point_id)]


def _turn_at(graph: Graph, before: Edge, after: Edge) -> tuple[str, float] | None:
    if is_reverse(before, after):
        return "turn", 180.0
    touching = [graph.edges[i] for i in graph.cells.get(cell_of(before.points[-1]), ())
                if before.end in (graph.edges[i].start, graph.edges[i].end)]
    arms = {e.points[1] if e.start == before.end else e.points[-2] for e in touching}
    if len(arms) < 3:
        return None
    degrees = _degrees(before, after)
    stays = _same_name(before, after)
    if abs(degrees) >= (BEND_MAX_DEGREES if stays else STRAIGHT_MAX_DEGREES):
        return "turn", degrees
    exits = [(e, _degrees(before, e)) for e in touching
             if e.start == before.end and not is_reverse(before, e)]
    if before.name and not stays:
        same_road = [d for e, d in exits
                     if e.name == before.name and abs(d) < SAME_ROAD_MAX_DEGREES]
        if same_road:
            return "fork", degrees - min(same_road, key=abs)
    unclear = [d for e, d in exits if e.name == after.name and e.points[1] != after.points[1]
               and abs(d) < STRAIGHT_MAX_DEGREES]
    if not unclear:
        return None
    other = min(unclear, key=abs)
    return ("fork", degrees - other) if round(abs(degrees)) >= round(abs(other)) else None


def _uturn_size(turns: list[Turn]) -> int:
    first = turns[0]
    total = 0.0
    for size, turn in enumerate(turns, 1):
        if (turn.type != "turn" or turn.degrees * first.degrees < 0
                or turn.along - first.along > UTURN_MAX_CROSSING_METERS):
            return 0
        total += abs(turn.degrees)
        if (min(total, abs(_degrees(first.before, turn.after))) >= UTURN_MIN_DEGREES
                and (_same_name(first.before, turn.after)
                     or is_reverse(first.before, turn.after))):
            return size
    return 0


def _same_name(before: Edge, after: Edge) -> bool:
    return before.name != "" and before.name == after.name


def _degrees(before: Edge, after: Edge) -> float:
    into = cut(before, 1 - _share(before), 1)
    out = cut(after, 0, _share(after))
    turn = bearing(out[0], out[-1]) - bearing(into[0], into[-1])
    return (turn + 180) % 360 - 180


def _share(edge: Edge) -> float:
    return min(1.0, ANGLE_METERS / edge.meters) if edge.meters else 1.0
