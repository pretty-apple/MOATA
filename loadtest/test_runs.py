"""loadtest/runs/*.yaml(k6 TestRun)이 부하 발생기 노드·Prometheus·스크립트 ConfigMap과 맞는지 본다.
실행: python -I -m pytest -q loadtest  (kubectl 필요)"""
import subprocess
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).parent
RW_URL = "http://prometheus-operated.monitoring:9090/api/v1/write"


def runs():
    return {p.stem: yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted((HERE / "runs").glob("stage-*.yaml"))}


def env(run):
    return {e["name"]: e.get("value") for e in run["spec"]["runner"]["env"]}


def test_all_stages():
    assert set(runs()) == {f"stage-{n}" for n in range(1, 6)}


def test_testrun_placement():
    for name, r in runs().items():
        assert r["kind"] == "TestRun" and r["metadata"]["namespace"] == "loadtest" and r["metadata"]["name"] == name
        runner = r["spec"]["runner"]
        assert runner["nodeSelector"] == {"nmm/pool": "loadgen"}
        assert {"key": "nmm/loadgen", "operator": "Exists", "effect": "NoSchedule"} in runner["tolerations"]
        assert runner["metadata"]["annotations"]["karpenter.sh/do-not-disrupt"] == "true"  # 테스트 도중 노드를 줄이지 않게


def test_parallelism():
    rs = runs()
    assert rs["stage-1"]["spec"]["parallelism"] <= 3 and rs["stage-2"]["spec"]["parallelism"] <= 3
    assert rs["stage-5"]["spec"]["parallelism"] >= 10
    for r in rs.values():
        req = r["spec"]["runner"]["resources"]["requests"]
        assert req["cpu"] and req["memory"]


def test_stage_targets():
    # 설계 §5.12: 1단계 10분 5만 명, 5단계 WebSocket 20만
    e1, e5 = env(runs()["stage-1"]), env(runs()["stage-5"])
    assert int(e1["RIDER_RATE"]) * 600 >= 50000 and e1["DURATION"] == "10m"
    assert int(e5["WS_VUS"]) == 200000


def test_remote_write():
    for r in runs().values():
        assert env(r)["K6_PROMETHEUS_RW_SERVER_URL"] == RW_URL
        assert "--out experimental-prometheus-rw" in r["spec"]["arguments"]


def test_scripts_configmap():
    out = subprocess.run(["kubectl", "kustomize", str(HERE)], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    cms = {o["metadata"]["name"]: o for o in yaml.safe_load_all(out) if o}
    files = set(cms["nmm-k6-scripts"]["data"])
    assert {"main.js", "rider_rush.js", "ws_hold.js", "driver_location.js"} <= files
    assert "BASE_URL" in cms["nmm-k6-target"]["data"]
    for r in runs().values():
        assert r["spec"]["script"]["configMap"] == {"name": "nmm-k6-scripts", "file": "main.js"}
        assert r["spec"]["runner"]["envFrom"] == [{"configMapRef": {"name": "nmm-k6-target"}}]


def mem_bytes(q):
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}
    return int(q[:-2]) * units[q[-2:]] if q[-2:] in units else int(q)


def test_runners_spread_one_per_node():
    # 노드 IP 하나로 나가는 연결 수에 한계가 있어서, 큰 단계는 러너를 노드마다 하나씩 둔다 (Karpenter는 몰아 담는다)
    for name, r in runs().items():
        runner = r["spec"]["runner"]
        assert runner["metadata"]["labels"]["nmm/run"] == name
        assert runner["topologySpreadConstraints"] == [{
            "maxSkew": 1, "topologyKey": "kubernetes.io/hostname", "whenUnsatisfiable": "DoNotSchedule",
            "labelSelector": {"matchLabels": {"nmm/run": name}},
        }]


def test_port_range_in_pod():
    # ip_local_port_range는 네트워크 네임스페이스마다 따로라 노드가 아니라 파드에서 넓힌다
    for r in runs().values():
        assert {"name": "net.ipv4.ip_local_port_range", "value": "1024 65535"} in r["spec"]["runner"]["securityContext"]["sysctls"]


def test_ws_memory_per_connection():
    # 설계 §5.10: WebSocket 연결 하나에 수백 KB~1MB. 러너마다 연결당 0.7MiB 이상
    for name, r in runs().items():
        vus = int(env(r).get("WS_VUS") or 0)
        if vus:
            per_runner = vus / r["spec"]["parallelism"]
            assert mem_bytes(r["spec"]["runner"]["resources"]["limits"]["memory"]) / per_runner >= 0.7 * 2**20, name


def test_held_connections_are_not_the_riders():
    # 같은 사용자면 조 이벤트 하나가 붙잡아 둔 연결 전부(최대 20만)에 간다
    hold = (HERE / "scenarios" / "ws_hold.js").read_text(encoding="utf-8")
    riders = (HERE / "scenarios" / "rider_rush.js").read_text(encoding="utf-8")
    login = (HERE / "scenarios" / "common.js").read_text(encoding="utf-8")
    assert "tokens.holder" in hold and "tokens.rider" not in hold and "tokens.rider" in riders
    assert "rider: login('k6-rider'" in login and "holder: login('k6-holder'" in login
