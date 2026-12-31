"""SUMO 지도와 동일 배포본의 OSM으로 팀 길찾기 그래프를 한 번 생성한다."""
import gzip
import os
from pathlib import Path
import secrets
import shutil
import tempfile

from navigation.graph import load_graph
from navigation.roads import save_graph
from sumo_link.simulation import ROOT, prepare


def environment():
    db_password = secrets.token_hex(20)
    env = {
        "SUMO_POSTGRES_PASSWORD": db_password,
        "DATABASE_URL": f"postgresql://nmm:{db_password}@127.0.0.1:15541/moata_sumo",
        "REDIS_URL": "redis://127.0.0.1:16541/0",
        "JWT_SECRET": secrets.token_hex(32),
        "MOATA_SUMO": "1",
        "SUMO_LOGIN_PASSWORD": secrets.token_hex(5),
        "DISPATCH_ENABLED": "1",
        "DISPATCH_ROUTE_COST_VERSION": "jamsil-local-1",
        "DISPATCH_POOL_VENUE_ID": "73fdf391-4245-4f6c-9204-e8fbb34ad6a2",
        "DISPATCH_ETA_BASE_URL": "http://127.0.0.1:8780",
        "FAKE_PG": "1", "FAKE_AI_CALL": "1", "FAKE_SAFE_NUMBER": "1", "SMS_TO_LOG": "1",
        "NAV_GRAPH_FILE": '"$ROOT/.cache/jamsil-map/roads.graph"',
    }
    target = ROOT / ".cache/sumo-live.env"
    target.parent.mkdir(exist_ok=True)
    if not target.exists():
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            for name, value in env.items():
                print(f"{name}={value}", file=output)


def maps(source):
    cache = ROOT / ".cache/jamsil-map"
    prepare(source, cache)
    graph = cache / "roads.graph"
    osm = source.with_name("prepared.osm.gz")
    if graph.exists() and graph.stat().st_mtime >= osm.stat().st_mtime:
        return
    with tempfile.TemporaryDirectory(dir=cache) as directory:
        file = Path(directory) / "roads.osm"
        with gzip.open(osm, "rb") as raw, file.open("wb") as out:
            shutil.copyfileobj(raw, out)
        streets = load_graph(str(file))
        if not streets.edges:
            raise RuntimeError("차량 도로가 없는 지도입니다.")
        save_graph(streets, str(file) + ".graph")
        Path(str(file) + ".graph").replace(graph)
        print("길찾기 지도 준비 완료", len(streets.edges))


if __name__ == "__main__":
    environment()
    maps(Path(os.environ["MOATA_SUMO_NET"]))
