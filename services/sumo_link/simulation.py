"""잠실 30km 원본 망에서 시연 구간을 잘라 실제 TraCI 차량을 운전한다."""

import gzip
import math
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import sumolib
import traci
import traci.constants as tc

# moata30/data/source.json의 각 정차 구간은 10m씩 두 칸이다.
# C-2를 시연 차에 남기고 C-1은 배경 차량에 배정한다.
ZONES = {"A": ("218899419#2", 116), "B": ("59097444#1", 76), "C": ("59097437#0", 124)}
STOPS = {
    "lake": ("481374922", 122),
    "east": ("59097437#0", 134),
    "gangnam": ("1117538957#3", 45),
    "sadang": ("560609924#2", 34),
}
PAIRS = (("lake", "east"), ("east", "gangnam"), ("gangnam", "sadang"), ("east", "sadang"), ("sadang", "gangnam"))
CAR = "moata-1234"
ROOT = Path(__file__).resolve().parents[2]


def prepare(source: Path, cache: Path) -> Path:
    if not source.is_file():
        raise FileNotFoundError(f"30km 원본 도로망을 확인하세요. {source}")
    cache.mkdir(parents=True, exist_ok=True)
    net = cache / "seoul.net.xml.gz"
    if not net.exists() or net.stat().st_mtime < source.stat().st_mtime:
        temp = cache / f"region-{os.getpid()}.net.xml.gz"
        subprocess.run(
            [
                sumolib.checkBinary("netconvert"),
                "--sumo-net-file",
                str(source),
                "--keep-edges.in-geo-boundary",
                "126.971,37.46,127.126,37.537",
                "--no-warnings",
                "true",
                "--xml-validation",
                "never",
                "--offset.disable-normalization",
                "true",
                "--output-file",
                str(temp),
            ],
            check=True,
        )
        temp.replace(net)
    return net


def map_data(net):
    """같은 SUMO 좌표계로 그릴 도로. 가는 골목은 확대하는 잠실 구역만 보낸다."""
    roads = [[], [], []]
    names = {}
    attrs = re.compile(r'(\w+)="([^"]*)"')
    with gzip.open(net, "rt", encoding="utf-8") as f:
        entry = None
        for line in f:
            if "<junction " in line:
                break
            if "<edge " in line:
                entry = dict(attrs.findall(line)) if 'from="' in line else None
            if not entry or "<lane " not in line or 'index="0"' not in line:
                continue
            lane = dict(attrs.findall(line))
            points = [round(float(v), 1) for v in lane["shape"].replace(",", " ").split()]
            index = 2 if int(entry["priority"]) >= 11 else int(int(entry["priority"]) >= 8)
            if index or 29800 < points[0] < 34300 and 28900 < points[1] < 32300:
                roads[index].append(points)
            if entry.get("name"):
                names[entry["id"]] = entry["name"]
    return roads, names


@dataclass(frozen=True)
class Route:
    edges: tuple[str, ...]
    meters: int
    seconds: int
    shape: list


def joined(first, second):
    if first.edges[-1] != second.edges[0]:
        raise ValueError("두 경로가 연결되지 않습니다.")
    return first.edges + second.edges[1:]


class World:
    def __init__(self, net):
        self.net = net
        self.roads, self.names = map_data(net)
        self.args = [
            "-n",
            str(net),
            "--seed",
            "11",
            "--no-step-log",
            "--no-warnings",
            "--xml-validation",
            "never",
            "--time-to-teleport",
            "-1",
            "--end",
            "99999",
        ]
        traci.start([sumolib.checkBinary("sumo"), *self.args], numRetries=12)
        self.temp = tempfile.TemporaryDirectory(prefix="moata-sumo-")
        self.initial = str(Path(self.temp.name) / "empty.xml.gz")
        traci.simulation.saveState(self.initial)
        self.base = {}
        self.fleet = {}
        self.parked = set()
        self.picked = {}
        self.history = []
        self.cars = []
        self.time = 0
        self.leg = -1
        self.stopped = False
        self.routes = {}
        self.place = {k: self.xy(*v) for k, v in {**STOPS, **ZONES}.items()}
        self.location = self.place["lake"]
        self.heading = 260
        self.plan({})
        self.left = self.routes["lake", "east"].meters

    @staticmethod
    def xy(edge, pos):
        return [round(v, 1) for v in traci.simulation.convert2D(edge, pos)]

    def route(self, origin, target, draw=True):
        a, start = origin
        b, end = target
        r = traci.simulation.findRoute(a, b, departPos=start, arrivalPos=end)
        if not r.edges:
            raise ValueError(f"경로 없음 {a} → {b}")
        shape = []
        if draw:
            for e in r.edges:
                lane = e + "_0"
                points = traci.lane.getShape(lane)
                offset = 0
                for i, point in enumerate(points):
                    if i:
                        offset += math.dist(point, points[i - 1])
                    if (e != a or offset > start) and (e != b or offset < end):
                        shape.append([round(x, 1) for x in point])
            shape = [self.xy(*origin), *shape, self.xy(*target)]
        return Route(r.edges, round(r.length), round(r.travelTime), shape)

    def update_speeds(self, kmh):
        # 도로명 단위로 합친 ITS 속도만 적용한다. 법정/지도 제한을 올리지 않는다.
        for edge, speed in self.base.items():
            traci.edge.setMaxSpeed(edge, speed)
        self.base = {}
        for edge, name in self.names.items():
            if name in kmh and 5 <= kmh[name] <= 120:
                top = traci.lane.getMaxSpeed(edge + "_0")
                if top > kmh[name] / 3.6:
                    self.base[edge] = top
                    traci.edge.setMaxSpeed(edge, kmh[name] / 3.6)

    def plan(self, kmh):
        self.update_speeds(kmh)
        self.routes = {(a, b): self.route(STOPS[a], STOPS[b]) for a, b in PAIRS}
        self.left = self.routes["lake", "east"].meters

    def approach(self):
        points = []
        for xy in self.routes["lake", "east"].shape:
            lng, lat = traci.simulation.convertGeo(*xy)
            points.append({"lat": round(lat, 6), "lng": round(lng, 6)})
        return points

    def layout(self):
        return {"places": self.place, "paths": [self.routes[p].shape for p in PAIRS[:3]]}

    def reset(self):
        # 도로망을 매번 다시 읽지 않고 차량이 들어오기 전의 신호·시계로 되돌린다.
        traci.simulation.loadState(self.initial)
        self.fleet.clear()
        self.parked.clear()
        self.picked.clear()
        self.history.clear()
        self.cars.clear()
        self.time, self.leg, self.stopped = 0, -1, False
        self.location, self.heading = self.place["lake"], 260
        self.plan({})

    @staticmethod
    def add(name, path, pos, depart):
        traci.route.add(name, path)
        traci.vehicle.add(name, name, depart=str(depart), departPos=str(pos), departLane="best")
        traci.vehicle.subscribe(name, [tc.VAR_POSITION, tc.VAR_ANGLE, tc.VAR_STOPSTATE])

    def distribute(self, order):
        counts = dict.fromkeys(ZONES, 0)
        for rank, zone in enumerate(order):
            n = counts[zone]
            counts[zone] += 1
            if zone == "C" and n == 0:
                continue
            goal = ZONES[zone]
            origin = ZONES[{"A": "C", "B": "A", "C": "B"}[zone]]
            incoming = self.route(origin, goal, False)
            outgoing = self.route(goal, STOPS["gangnam"], False)
            name = f"{zone}-{n}"
            self.add(name, joined(incoming, outgoing), origin[1], rank * 9)
            # 대기 차량은 통행 차로를 막지 않도록 주차하고 순서에 따라 출발한다.
            traci.vehicle.setStop(name, *goal, duration=25.0, flags=tc.STOP_PARKING, until=980.0 + rank * 27)
            self.fleet[name] = zone

    def guide(self):
        one, two, three = [self.routes[p] for p in PAIRS[:3]]
        self.add(CAR, joined(one, two) + three.edges[1:], STOPS["lake"][1], self.time)
        for k in ("east", "gangnam", "sadang"):
            traci.vehicle.setStop(CAR, *STOPS[k], duration=90000.0, flags=tc.STOP_PARKING)
        self.leg = 0

    def resume(self):
        if not self.stopped or self.leg not in (0, 1):
            raise ValueError("정차 위치를 확인해주세요.")
        traci.vehicle.resume(CAR)
        self.stopped = False
        self.leg += 1
        self.left = self.routes[PAIRS[self.leg]].meters
        if self.leg == 1:
            self.picked[CAR] = self.time

    def step(self, seconds):
        self.time += seconds
        traci.simulationStep(float(self.time))
        samples = traci.vehicle.getAllSubscriptionResults()
        self.cars = []
        for name, sample in samples.items():
            xy = [round(x, 1) for x in sample[tc.VAR_POSITION]]
            stopped = bool(sample[tc.VAR_STOPSTATE] & 1)
            if name == CAR:
                self.location = xy
                self.heading = round(sample[tc.VAR_ANGLE])
                self.stopped = stopped
                target = STOPS[PAIRS[self.leg][1]]
                left = traci.vehicle.getDrivingDistance(CAR, *target)
                if left >= 0 or stopped:
                    self.left = 0 if stopped else round(left)
            elif name in self.fleet:
                if stopped:
                    self.parked.add(name)
                elif name in self.parked:
                    self.picked.setdefault(name, self.time)
                self.cars.append([*xy, round(sample[tc.VAR_ANGLE]), name in self.picked])
        if (
            self.leg >= 0
            and CAR not in samples
            and self.time > 120
            and CAR not in traci.simulation.getPendingVehicles()
        ):
            raise RuntimeError("시연 차량이 도로망을 이탈했습니다. 시연을 다시 시작하세요.")
        if self.leg >= 1 and (not self.history or self.time - self.history[-1][0] >= 5):
            self.history.append((self.time, self.cars))

    def replay(self, at):
        return next(
            (cars for time, cars in reversed(self.history) if time <= at), self.history[0][1] if self.history else []
        )

    def snapshot(self):
        lng, lat = traci.simulation.convertGeo(*self.location)
        return {
            "xy": self.location,
            "heading": self.heading,
            "meters": self.left,
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "fleet": self.cars,
            "leg": self.leg,
            "stopped": self.stopped,
            "departures": sorted(self.picked.values()),
            "sim": self.time,
        }

    def close(self):
        try:
            traci.close()
        finally:
            self.temp.cleanup()
