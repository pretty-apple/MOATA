"""FastAPI의 읽기 전용 SUMO 발표 화면. 폰 화면과 오디오는 서버로 전송하지 않는다."""
import gzip
import json
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse

from sumo_link import live
from sumo_link.seed import DRIVER, SOLO, TEAM
from sumo_link.simulation import PAIRS, ROOT

STATIC = Path(__file__).with_name("static")


def local(request: Request):
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(403)
    if request.url.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise HTTPException(403)


display = APIRouter(prefix="/sumo", dependencies=[Depends(local)], include_in_schema=False)
download = APIRouter(prefix="/sumo", include_in_schema=False)


@download.get("/install/{role}.apk")
def install(role: Literal["passenger", "driver"]):
    file = ROOT / "dist" / "sumo" / f"moata-{role}.apk"
    if not file.is_file():
        raise HTTPException(404, "tools/build-sumo-android.sh 실행 후에 설치할 수 있습니다.")
    return FileResponse(file, media_type="application/vnd.android.package-archive", filename=file.name)


@display.get("")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


@display.get("/assets/{name}")
def asset(name: Literal["style.css", "map.js", "view.js"]):
    return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})


@display.get("/roads")
def roads():
    binary = gzip.compress(json.dumps(live.room.world.roads, separators=(",", ":")).encode(), compresslevel=2)
    return Response(binary, media_type="application/json", headers={"Content-Encoding": "gzip"})


@display.get("/layout")
def layout():
    return live.room.world.layout()


def phase(room):
    taxi, trip = room.world, room.trip
    if taxi.leg < 0:
        return "ready"
    if trip and trip["status"] == "COMPLETED":
        return "receipt"
    if taxi.leg == 2:
        return "sadang" if taxi.stopped else "toSadang"
    if taxi.leg == 1:
        return "gangnam" if taxi.stopped else "toGangnam"
    if trip:
        return ("boarding" if trip["boarding_deadline_at"] else "bay") if taxi.stopped else "arriving"
    if not room.near():
        return "approach"
    if room.offer:
        return "offer"
    if any(c["active_proposal_id"] for c in room.calls):
        return "proposal"
    return "search" if len(room.calls) >= 2 else "calls"


@display.get("/state")
async def state(response: Response):
    room = live.room
    response.headers["Cache-Control"] = "no-store"
    taxi, world = room.payload, room.world
    mode = phase(room)
    progress = max(0, min(1, 1 - world.left / max(world.routes[PAIRS[max(0, world.leg)]].meters, 1)))
    if mode == "receipt" and room.finished and room.fares and (len(world.picked) == 30 or world.time >= 4800):
        elapsed = max(0, time.monotonic() - room.finished - 12)
        if elapsed:
            mode = "replay" if elapsed <= 14 else "done"
            progress = min(1, elapsed / 14)
            times = taxi["departures"]
            at = times[0] + (times[-1] - times[0]) * progress
            taxi = {**taxi, "fleet": world.replay(at), "departures": [n for n in times if n <= at]}
    plan = {k: room.plan[k] for k in ("gap", "fan", "buckets", "order", "demand")}
    return dict(phase=mode, taxi=taxi, progress=progress, plan=plan, size=room.size,
                walk={"team": 0.57 + room.walking(TEAM)*0.43 if room.near() else max(0, (progress-.28)/.72)*.57,
                      "solo": room.walking(SOLO)},
                online=[room.online(user) for user in (DRIVER, SOLO, TEAM)], shift=bool(room.shift),
                calls=len(room.calls), boarded=room.trip["boarded"] if room.trip else 0,
                fares=room.fares, error=room.error, traffic=room.traffic_at)
