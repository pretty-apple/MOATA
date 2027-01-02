"""k8s/를 kustomize로 펼쳐서 CI/CD 계약(docs/cicd-handoff.md)과 설계 §5.6을 지키는지 본다.
실행: python -I -m pytest -q k8s  (kubectl 필요)"""
import hashlib
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

DEPLOYS = {"api", "realtime", "worker-predict", "worker-match", "worker-outbox", "worker-payments", "worker-dispatch"}


@pytest.fixture(scope="module")
def objs():
    out = subprocess.run(["kubectl", "kustomize", str(Path(__file__).parent)], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return [o for o in yaml.safe_load_all(out) if o]


def by_kind(objs, kind):
    return {o["metadata"]["name"]: o for o in objs if o["kind"] == kind}


def pods(objs):
    return {n: d["spec"]["template"]["spec"] for n, d in by_kind(objs, "Deployment").items()}


def test_names(objs):
    assert set(by_kind(objs, "Deployment")) == DEPLOYS
    assert all(o["metadata"]["namespace"] == "nmm" for o in objs)
    for spec in pods(objs).values():
        assert [c["name"] for c in spec["containers"]] == ["app"]
        assert spec["containers"][0]["image"] == "nmm-services"  # CI가 kustomize edit set image로 바꾼다


def test_only_ci_kinds(objs):
    # 배포 역할(AmazonEKSEditPolicy, nmm 네임스페이스)로 만들 수 있는 것만
    assert {o["kind"] for o in objs} <= {
        "Deployment", "Service", "HorizontalPodAutoscaler",
        "PodDisruptionBudget", "CronJob",
    }


def test_event_schedule(objs: list[dict]) -> None:
    jobs = by_kind(objs, "CronJob")
    assert set(jobs) == {"event-schedule", "context-feed"}
    job = jobs["event-schedule"]["spec"]
    assert job["schedule"] == "0 */6 * * *" and job["concurrencyPolicy"] == "Forbid"
    pod = job["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["nodeSelector"] == {"nmm/pool": "app"}
    [app] = pod["containers"]
    assert (app["name"], app["image"]) == ("app", "nmm-services")
    assert app["command"] == ["python", "-m", "prediction.event_schedule"]
    assert app["envFrom"] == [{"configMapRef": {"name": "nmm-config"}}]
    refs = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in app["env"]}
    assert refs == {
        "DB_USER": {"name": "nmm-db", "key": "DB_USER"},
        "DB_PASSWORD": {"name": "nmm-db", "key": "DB_PASSWORD"},
        "KOPIS_API_KEY": {"name": "nmm-app", "key": "KOPIS_API_KEY", "optional": True},
    }
    requests = app["resources"]["requests"]
    assert requests["cpu"] and requests["memory"]


def test_context_feed(objs: list[dict]) -> None:
    job = by_kind(objs, "CronJob")["context-feed"]["spec"]
    assert job["schedule"] == "*/10 * * * *" and job["concurrencyPolicy"] == "Forbid"
    spec = job["jobTemplate"]["spec"]
    assert spec["activeDeadlineSeconds"] < 600
    pod = spec["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["nodeSelector"] == {"nmm/pool": "app"}
    [app] = pod["containers"]
    assert (app["name"], app["image"]) == ("app", "nmm-services")
    assert app["command"] == [
        "python", "-m", "prediction.context_feed", "--store", "--source", "weather",
        "--source", "forecast", "--source", "city",
    ]
    assert app["envFrom"] == [{"configMapRef": {"name": "nmm-config"}}]
    refs = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in app["env"]}
    assert refs == {
        "DB_USER": {"name": "nmm-db", "key": "DB_USER"},
        "DB_PASSWORD": {"name": "nmm-db", "key": "DB_PASSWORD"},
        "DATA_GO_API_KEY": {"name": "nmm-app", "key": "DATA_GO_API_KEY", "optional": True},
    }
    requests = app["resources"]["requests"]
    assert requests["cpu"] and requests["memory"]


def test_resources(objs):
    for spec in pods(objs).values():
        req = spec["containers"][0]["resources"]["requests"]
        assert req["cpu"] and req["memory"]


def test_placement(objs):
    for name, spec in pods(objs).items():
        if name in ("api", "realtime"):  # Spot이 회수돼도 하나는 남게 시스템 노드에도 뜬다
            terms = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
            assert [(e["key"], e["values"]) for t in terms for e in t["matchExpressions"]] == [
                ("nmm/pool", ["app"]), ("eks.amazonaws.com/nodegroup", ["nmm-system"])]
            assert spec["tolerations"] == [{"key": "CriticalAddonsOnly", "operator": "Exists"}]
            continue
        assert spec["nodeSelector"] == {"nmm/pool": "app"}
        assert "tolerations" not in spec  # 시스템·부하 발생기 노드에 올라가지 않는다


def test_scaling(objs):
    hpas = by_kind(objs, "HorizontalPodAutoscaler")
    assert set(hpas) == {"api", "realtime"}
    for h in hpas.values():
        s = h["spec"]
        assert (s["minReplicas"], s["maxReplicas"]) == (2, 40)
        assert s["metrics"][0]["resource"]["target"]["averageUtilization"] == 60
    assert {n: p["spec"]["minAvailable"] for n, p in by_kind(objs, "PodDisruptionBudget").items()} == {"api": 1, "realtime": 1}
    for name in ("api", "realtime"):
        d = by_kind(objs, "Deployment")[name]
        assert "replicas" not in d["spec"]  # 적으면 배포할 때마다 HPA가 늘린 개수를 되돌린다
        spread = d["spec"]["template"]["spec"]["topologySpreadConstraints"]
        assert [(s["topologyKey"], s["whenUnsatisfiable"]) for s in spread] == [
            ("kubernetes.io/hostname", "ScheduleAnyway"), ("topology.kubernetes.io/zone", "ScheduleAnyway")]


def test_realtime(objs):
    spec = pods(objs)["realtime"]
    assert spec["terminationGracePeriodSeconds"] == 60
    assert spec["containers"][0]["readinessProbe"]["httpGet"]["path"] == "/ws-health"


def test_api_finishes_voice_answers_before_stopping(objs):
    alb = (Path(__file__).parents[1] / "infra/env/alb.tf").read_text(encoding="utf-8")
    drain = int(re.search(r'"nmm-tg-api".*?deregistration_delay\s*=\s*(\d+)', alb, re.S)[1])
    contacts = (Path(__file__).parents[1] / "services/boarding/contacts.py").read_text(encoding="utf-8")
    ai = int(re.search(r"AI_SECONDS, LATE_SECONDS = \d+, (\d+)", contacts)[1])
    spec = pods(objs)["api"]
    wait = int(spec["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][1])
    assert wait >= drain and spec["terminationGracePeriodSeconds"] >= wait + ai


def test_worker_match(objs):
    d = by_kind(objs, "Deployment")["worker-match"]
    assert d["spec"]["strategy"]["type"] == "Recreate"
    assert d["spec"]["replicas"] == 1
    assert {"name": "metrics", "containerPort": 9100} in d["spec"]["template"]["spec"]["containers"][0]["ports"]
    assert d["spec"]["template"]["metadata"]["labels"]["app"] == "worker-match"  # PodMonitor가 찾는다


def test_worker_outbox(objs):
    d = by_kind(objs, "Deployment")["worker-outbox"]
    assert (d["spec"]["strategy"]["type"], d["spec"]["replicas"]) == ("Recreate", 1)  # 두 대가 나눠 보내면 순서가 섞인다


def test_worker_payments(objs):
    d = by_kind(objs, "Deployment")["worker-payments"]
    assert (d["spec"]["strategy"]["type"], d["spec"]["replicas"]) == ("Recreate", 1)  # 같은 환불을 두 대가 보내지 않는다
    # api와 같은 결제사 설정을 읽는다
    assert {"secretRef": {"name": "nmm-app"}} in d["spec"]["template"]["spec"]["containers"][0]["envFrom"]


def test_api_service_account(objs):
    # S3 권한은 ServiceAccount api에만 있다 (platform 층). 지도를 받는 워커도 이 계정을 쓰고 다른 파드는 기본 계정
    assert {n: p.get("serviceAccountName") for n, p in pods(objs).items() if p.get("serviceAccountName")} == {"api": "api", "worker-dispatch": "api"}


def test_worker_dispatch(objs):
    d = by_kind(objs, "Deployment")["worker-dispatch"]
    assert (d["spec"]["strategy"]["type"], d["spec"]["replicas"]) == ("Recreate", 1)
    api, worker = pods(objs)["api"], pods(objs)["worker-dispatch"]
    assert (worker["initContainers"], worker["volumes"]) == (api["initContainers"], api["volumes"])
    api_env, env = ({e["name"]: e.get("value") for e in p["containers"][0]["env"]} for p in (api, worker))
    assert api_env["DISPATCH_ENABLED"] == "1"
    assert env["DISPATCH_ROUTE_COST_VERSION"] == api_env["DISPATCH_ROUTE_COST_VERSION"] != ""
    assert env["NAV_GRAPH_FILE"] == api_env["NAV_GRAPH_FILE"]
    assert env["NAV_TRAFFIC"] == api_env["NAV_TRAFFIC"] == "1"  # 한쪽만 켜면 비용 버전은 같은데 계산이 어긋난다
    assert env["DISPATCH_ETA_BASE_URL"] == "http://api:8000" and env["DISPATCH_SOLO_VENUE_ID"]


def test_services(objs):
    svcs = by_kind(objs, "Service")
    assert {n: (s["metadata"]["labels"]["app"], s["spec"]["ports"][0]["name"], s["spec"]["ports"][0]["port"]) for n, s in svcs.items()} == {
        "api": ("api", "http", 8000), "realtime": ("realtime", "http", 8001)}  # TargetGroupBinding·ServiceMonitor가 찾는다


def test_no_access_log(objs):
    for name in ("api", "realtime"):
        assert "--no-access-log" in pods(objs)[name]["containers"][0]["command"]


def test_secret_env(objs):
    # nmm-db: DB 계정, nmm-app: JWT 서명 키·카카오 REST 키·Expo 토큰 (둘 다 platform 층 ExternalSecret)
    app = [{"configMapRef": {"name": "nmm-config"}}, {"secretRef": {"name": "nmm-app"}}]
    for name, uses_db, env_from in [("api", True, app), ("realtime", True, app),
                                     ("worker-match", False, app[:1]), ("worker-predict", True, app[:1]), ("worker-outbox", True, app[:1]), ("worker-dispatch", True, app[:1])]:
        c = pods(objs)[name]["containers"][0]
        refs = {e["name"]: e["valueFrom"]["secretKeyRef"]["name"] for e in c.get("env", []) if "valueFrom" in e}
        assert refs == ({"DB_USER": "nmm-db", "DB_PASSWORD": "nmm-db"} if uses_db else {}) | (
            {"worker-predict": {"SEOUL_API_KEY": "nmm-app"}, "worker-outbox": {"FCM_SERVICE_ACCOUNT": "nmm-app"},
             "worker-dispatch": {"ITS_API_KEY": "nmm-app", "SEOUL_API_KEY": "nmm-app"}}.get(name, {})), name  # 이 워커에는 필요한 키만 준다
        assert c["envFrom"] == env_from, name


def test_api_map(objs):
    [api] = [o for o in objs if o["kind"] == "Deployment" and o["metadata"]["name"] == "api"]
    assert api["spec"]["strategy"] == {"rollingUpdate": {"maxUnavailable": 0}}
    spec = pods(objs)["api"]
    [init], app = spec["initContainers"], spec["containers"][0]
    assert init["image"] == app["image"]
    assert init["envFrom"] == [{"configMapRef": {"name": "nmm-config"}}]
    assert spec["volumes"] == [{"name": "map", "emptyDir": {}}]
    assert init["volumeMounts"] == [{"name": "map", "mountPath": "/map"}]
    assert app["volumeMounts"] == [{"name": "map", "mountPath": "/map", "readOnly": True}]
    env = {e["name"]: e.get("value") for e in app["env"]}
    assert env["NAV_GRAPH_FILE"] == "/map/roads.graph"
    assert env["NAV_TRAFFIC"] == "1"
    assert "NAV_DEMO" not in env


def test_test_routes_stay_closed(objs):
    assert all(e["name"] != "TEST_ROUTES" for p in pods(objs).values() for e in p["containers"][0].get("env", []))


@pytest.mark.parametrize("problem", [None, "roads.graph", "traffic_links.csv", "traffic_links.json", "sha256"])
def test_map_download_stops_api_on_failure(objs, monkeypatch, tmp_path, problem):
    data = b"roads"
    calls = []

    def download_file(bucket, key, path):
        calls.append((bucket, key, path))
        if key.endswith(f"/{problem}"):
            raise RuntimeError("no map")
        (tmp_path / Path(path).name).write_bytes(data)

    s3 = SimpleNamespace(download_file=download_file)
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *_, **__: s3))
    monkeypatch.setitem(sys.modules, "botocore", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "botocore.config", SimpleNamespace(Config=dict))
    [init] = pods(objs)["api"]["initContainers"]
    env = {e["name"]: e["value"] for e in init["env"]}
    assert re.fullmatch(r"maps/\d{4}-\d{2}-\d{2}(-\d+)?/roads\.graph", env["MAP_KEY"])
    assert re.fullmatch(r"[0-9a-f]{64}", env["MAP_SHA256"])
    monkeypatch.setenv("DOCUMENTS_BUCKET", "bucket")
    monkeypatch.setenv("MAP_KEY", env["MAP_KEY"])
    monkeypatch.setenv("MAP_SHA256", hashlib.sha256(b"other" if problem == "sha256" else data).hexdigest())
    monkeypatch.setattr("builtins.open", lambda path, mode: (tmp_path / Path(path).name).open(mode))
    assert init["command"][:2] == ["python", "-c"]
    if problem:
        with pytest.raises((RuntimeError, SystemExit)) as error:
            exec(init["command"][2], {})
        assert error.value.args[0]
    else:
        exec(init["command"][2], {})
    names = ["roads.graph", "traffic_links.csv", "traffic_links.json"]
    tried = names[:names.index(problem) + 1] if problem in names else names
    folder = env["MAP_KEY"].removesuffix("/roads.graph")
    assert calls == [("bucket", f"{folder}/{name}", f"/map/{name}") for name in tried]


def test_migrate_job():
    out = subprocess.run(["kubectl", "kustomize", str(Path(__file__).parent / "migrate")], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    [job] = [o for o in yaml.safe_load_all(out) if o]
    assert (job["kind"], job["metadata"]["name"], job["metadata"]["namespace"]) == ("Job", "migrate", "nmm")
    spec = job["spec"]["template"]["spec"]
    c = spec["containers"][0]
    assert (c["name"], c["image"], c["command"]) == ("app", "nmm-services", ["alembic", "upgrade", "head"])
    assert spec["restartPolicy"] == "Never" and spec["nodeSelector"] == {"nmm/pool": "app"}
    assert {e["name"]: e["valueFrom"]["secretKeyRef"]["name"] for e in c["env"] if "valueFrom" in e} == {"DB_USER": "nmm-db", "DB_PASSWORD": "nmm-db"}
    assert {"name": "PGOPTIONS", "value": "-c lock_timeout=5s"} in c["env"]
    assert c["envFrom"] == [{"configMapRef": {"name": "nmm-config"}}]


def test_servers_keep_connections_longer_than_load_balancer():
    idle = int(re.search(r"idle_timeout\s*=\s*(\d+)", (Path(__file__).parents[1] / "infra/env/alb.tf").read_text(encoding="utf-8"))[1])
    for name in ("api", "realtime"):
        text = (Path(__file__).parent / f"{name}.yaml").read_text(encoding="utf-8")
        found = re.search(r"--timeout-keep-alive\s*\n\s*- '(\d+)'", text)
        assert found and int(found[1]) > idle, name
