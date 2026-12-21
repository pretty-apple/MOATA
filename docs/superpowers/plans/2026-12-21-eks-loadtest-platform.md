# EKS·부하 테스트 바닥층 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 이미 만든 ECS판 바닥층(`infra/base`, `infra/env`)을 설계 문서의 EKS·부하 테스트판으로 바꾸고, CI/CD 담당에게 넘길 계약(`docs/cicd-handoff.md`)까지 만든다. AWS에는 접속하지 않고 로컬에서 검증한다.

**Architecture:** Terraform 세 층 — `base`(OIDC·ECR·DNS·예산·팀 역할), `env`(VPC·데이터·EKS·ALB), `platform`(클러스터 안 Helm 도구와 CRD 객체). 앱 매니페스트는 `k8s/`(kustomize), 부하 테스트는 `loadtest/`(k6 + k6-operator). 워크플로는 쓰지 않는다.

**Tech Stack:** Terraform ≥ 1.10 (aws ~> 5.0, random ~> 3.6, helm ~> 2.17, alekc/kubectl ~> 2.1), Kubernetes(EKS 최신), kustomize(`kubectl kustomize`), Karpenter v1, k6, Python 3.12(FastAPI, prometheus-client, pytest)

**Spec:** `docs/aws-foundation-design.md` (EKS·부하 테스트판)

## Global Constraints

- **AWS에 접속하지 않는다.** 실제 `plan/apply`, `aws` CLI, `kubectl`로 원격 클러스터 접속 금지. 허용: `terraform fmt/validate/test`(mock), `kubectl kustomize`, 로컬 docker compose.
- 리전 `ap-northeast-2`, AZ `2a`·`2c`. 이름 `nmm-<역할>`, 태그 `Project=nmm`, `Env=demo`, `ManagedBy=terraform`.
- 계정 ID, ARN, 메일은 코드·커밋에 넣지 않는다(공개 저장소). `*.tfvars`는 git 제외.
- 노드·이미지는 x86(`amd64`)만.
- 쿠버네티스 버전은 변수 `kubernetes_version`(기본값 없음). README에 "한 달 내내 표준 지원인 최신 버전" 확인 명령을 둔다.
- 비용 상한: NodePool `app` vCPU 96, `loadgen` vCPU 64.
- 시스템 노드 taint `CriticalAddonsOnly=true:NoSchedule`, loadgen 노드 taint `nmm/loadgen=true:NoSchedule`.
- GitHub Actions 워크플로는 쓰지 않는다(CI/CD 담당 몫). 넘길 것은 설계 §5.8 표 그대로.
- 브랜치 `feat/aws-foundation`(로컬, push 안 함). 다운로드(공급자, 도커 이미지)는 실행 전에 사용자 승인.

## Review Focus

1. **끝낼 때 Karpenter EC2가 남음** → NodePool·EC2NodeClass가 Karpenter 릴리스보다 먼저 지워져야 한다. Task 5 Step 4에서 `depends_on` 확인(`terraform graph`).
2. **부하 발생기 트래픽이 NAT를 지남** → loadgen EC2NodeClass가 퍼블릭 서브넷·공인 IP·`nmm-sg-loadgen`을 쓰는지. Task 5 `run "karpenter"` 단언.
3. **앱 파드가 loadgen·시스템 노드에 올라감 / k6가 앱 노드에 올라감** → taint·toleration·nodeSelector. Task 7 `test_placement`, Task 8 `test_testrun_placement`.
4. **api 파드 여러 개가 동시에 스키마 실행** → advisory lock. Task 1 `test_schema_concurrent`.
5. **배포 역할이 `nmm` 밖을 건드림** → 접근 항목 범위가 네임스페이스 `nmm`인지. Task 4 `run "access"` 단언.

---

## 파일 구조

```
MOATA/
├─ .github/workflows/deploy.yml       (삭제: CI/CD 담당 몫)
├─ services/                          (수정: /metrics, advisory lock, 종료 처리)
│   ├─ metrics.py                     (새로) 지표 정의 한곳
│   └─ test_metrics.py, test_schema_concurrent.py (새로)
├─ infra/
│   ├─ base/  oidc.tf(수정) team.tf(새로) outputs.tf(수정) tests/(수정)
│   ├─ env/   ecs.tf(삭제) eks.tf(새로) security.tf network.tf data_stores.tf alb.tf monitoring.tf outputs.tf variables.tf(수정) tests/(수정)
│   ├─ platform/ (새로)
│   │   ├─ versions.tf variables.tf env.tf
│   │   ├─ lb_controller.tf external_secrets.tf karpenter.tf cluster_objects.tf rbac.tf
│   │   ├─ observability.tf scaling.tf loadtest.tf
│   │   ├─ dashboards/loadtest.json
│   │   └─ tests/platform.tftest.hcl
│   └─ README.md                      (다시 씀: EKS 실행·끝내기 순서)
├─ k8s/                               (새로) kustomization.yaml, api.yaml, realtime.yaml, workers.yaml, test_manifests.py
├─ loadtest/                          (새로) scenarios/*.js, runs/stage-{1..5}.yaml, test_runs.py
└─ docs/cicd-handoff.md               (새로)
```

---

### Task 0: 준비

- [ ] **Step 1: 다운로드 승인 받기** — 한 번에 묻는다: Terraform 공급자 `hashicorp/helm`, `alekc/kubectl`(init 때, 각 수십 MB), 도커 이미지 `ghcr.io/yannh/kubeconform:latest`(약 10MB), `grafana/k6:latest`(약 60MB). 거절되면 해당 검증 단계를 "미실행"으로 기록하고 진행.
- [ ] **Step 2: ECS 워크플로 삭제** — `git rm .github/workflows/deploy.yml`. 확인: `git status`에 삭제 1개.
- [ ] **Step 3: 커밋** — `chore: ECS 배포 워크플로 제거 (CI/CD는 별도 담당)`

### Task 1: 앱 코드 추가분 (설계 §5.11)

**Files:** Create `services/metrics.py`, `services/test_metrics.py`, `services/test_schema_concurrent.py` / Modify `services/api.py`, `services/realtime.py`, `services/worker_match.py`, `services/requirements.txt`

**Interfaces:**
- Produces: 각 서비스 `GET /metrics` (api 8000, realtime 8001). worker-match는 `start_http_server(9100)`으로 `:9100/metrics`. 지표 이름: `nmm_http_requests_total{path,status}`, `nmm_http_request_seconds{path}`(히스토그램), `nmm_ws_connections`(게이지), `nmm_ws_events_sent_total`, `nmm_match_tick_seconds`(히스토그램), `nmm_match_groups_total`, `nmm_pool_waiting`(게이지). Task 6(ServiceMonitor·KEDA), Task 7(포트)이 이 이름·포트를 쓴다.
- Produces: `api.ensure_schema()`는 한 트랜잭션 안에서 `select pg_advisory_xact_lock(42)` 뒤 `schema.sql` 실행.

- [ ] **Step 1: 실패하는 테스트**
  - `test_metrics.py::test_api_metrics_endpoint` — FastAPI `TestClient`로 `/metrics`가 200이고 본문에 `nmm_http_requests_total` 포함(Redis·DB 없이: 앱을 lifespan 없이 띄움).
  - `test_metrics.py::test_realtime_metrics_endpoint` — 같은 방식, `nmm_ws_connections` 포함.
  - `test_metrics.py::test_pool_waiting_gauge` — `worker_match.record_tick(waiting=7, groups=2, seconds=0.1)` 뒤 `nmm_pool_waiting` 값 7, `nmm_match_groups_total` 2 증가.
  - `test_schema_concurrent.py::test_schema_concurrent` — `DATABASE_URL`이 있을 때만(없으면 skip). 빈 스키마 `test_<랜덤>`에서 `ensure_schema`를 `asyncio.gather`로 5번 동시에 → 예외 없음.
- [ ] **Step 2: 실패 확인** — `docker compose run --rm --build --no-deps api pytest -q test_metrics.py` → import 오류/단언 실패. 동시성 테스트: `docker compose up -d postgres redis && docker compose run --rm api pytest -q test_schema_concurrent.py` → lock 없이 `UniqueViolation` 또는 `duplicate` 오류(재현 안 되면 그대로 기록하고 lock은 설계대로 넣음).
- [ ] **Step 3: 구현**
  - `requirements.txt`에 `prometheus-client>=0.21`.
  - `metrics.py`: 위 지표 정의만. api·realtime은 `make_asgi_app()`을 `/metrics`에 마운트, api는 미들웨어로 요청 수·지연 기록(경로는 라우트 템플릿, 예 `/api/groups/{gid}/confirm`).
  - `worker_match.record_tick(waiting: int, groups: int, seconds: float) -> None`, `tick()`이 매번 호출. `main()`에서 `start_http_server(9100)`.
  - realtime: lifespan 종료 시 열린 WebSocket을 코드 1012로 닫는다.
  - `ensure_schema`에 advisory lock(같은 트랜잭션).
- [ ] **Step 4: 통과 확인** — `docker compose run --rm --build api pytest -q` → 기존 8 + 새 4 통과. 로컬 한 바퀴: `docker compose up --build -d` 후 시뮬레이터 `한 바퀴 통과`, `curl -s localhost:8000/metrics | grep nmm_http_requests_total` 한 줄 이상.
- [ ] **Step 5: 커밋** — `feat: /metrics 지표, 스키마 실행 잠금, realtime 종료 처리`

### Task 2: base 층 — 배포 역할을 EKS용으로, 팀 역할

**Files:** Modify `infra/base/oidc.tf`, `infra/base/outputs.tf`, `infra/base/variables.tf`, `infra/base/tests/base.tftest.hcl` / Create `infra/base/team.tf`

**Interfaces:**
- Produces: 출력 `deploy_role_arn`, `team_role_arn`(새로), 기존 출력 유지. 역할 이름 `nmm-github-deploy`, `nmm-team`. Task 4가 이 ARN으로 접근 항목을 만든다.
- 변수 `team_member_arns` (list(string), 기본 `[]`): `nmm-team`을 맡을 수 있는 IAM 주체. 비어 있으면 계정 안 MFA 사용자 누구나(조건 `aws:MultiFactorAuthPresent = true`).

- [ ] **Step 1: 실패하는 테스트** — `run "budget"`: `limit_amount == "800"`(설계 §3, 변수 `monthly_budget_usd` 기본값 800). `run "deploy_role"` 단언 교체: 정책 JSON에 `ecs:` 동작과 `iam:PassRole`이 **없음**, `eks:DescribeCluster`가 자원 `arn:aws:eks:ap-northeast-2:111111111111:cluster/nmm`에 있음. 새 `run "team_role"`: 이름 `nmm-team`, 신뢰 정책에 `aws:MultiFactorAuthPresent` 조건, 권한은 `eks:DescribeCluster`만.
- [ ] **Step 2: 실패 확인** — `terraform -chdir=infra/base test` → 2개 run 실패.
- [ ] **Step 3: 구현** — 배포 정책에서 ECS·PassRole 문 삭제, EKS 문 추가. `team.tf`에 역할·정책.
- [ ] **Step 4: 통과 확인** — `fmt -check`, `validate`, `test` → `6 passed`. `terraform.tfvars.example`의 예산도 800.
- [ ] **Step 5: 커밋** — `feat(infra): 배포 역할을 EKS용으로, 팀 보기 역할`

### Task 3: env 층 — 보안 그룹·서브넷 태그·데이터 크기 전환

**Files:** Modify `infra/env/security.tf`, `network.tf`, `data_stores.tf`, `variables.tf`, `tests/env.tftest.hcl`

**Interfaces:**
- Produces: `aws_security_group.node`(`nmm-sg-node`, 이전 `app`을 이름 바꿈), `aws_security_group.loadgen`(`nmm-sg-loadgen`), 변수 `load_profile`(`"normal"`|`"load"`, 기본 `"normal"`, 그 외 값은 validation 오류). Task 4·5가 SG를 쓴다.

- [ ] **Step 1: 실패하는 테스트**
  - `run "security_groups"` 갱신: node는 8000·8001 ← alb, 전체 ← 자신, 53(tcp·udp)·9090 ← loadgen. loadgen은 6565 ← node, **`cidr_ipv4`를 가진 들어오는 규칙이 없음**. data는 5432·6379 ← node.
  - `run "subnet_tags"`: 앱 서브넷 `karpenter.sh/discovery = "nmm"`, 퍼블릭 서브넷 `kubernetes.io/role/elb = "1"`과 `nmm/loadgen = "true"`.
  - `run "load_profile"`: `variables { load_profile = "load" }` → RDS `db.m7g.large`, Redis `cache.r7g.large`. 기본은 `db.t4g.micro`·`cache.t4g.micro`(기존 `data_stores` run).
  - `run "bad_profile"`: `load_profile = "big"` → `expect_failures = [var.load_profile]`.
- [ ] **Step 2: 실패 확인** — `terraform -chdir=infra/env test` → 새 run 실패.
- [ ] **Step 3: 구현** — 아직 apply한 적이 없으니 `moved` 블록 없이 `app` → `node`로 이름만 바꾸고, `ecs.tf`의 참조도 `node`로 바꿔 둔다(Task 4에서 삭제). 크기는 `locals { sizes = { normal = {...}, load = {...} } }`.
- [ ] **Step 4: 통과 확인** — `fmt -check`, `validate`, `test` → 이 단계에서 `runtime` run은 ECS를 보므로 그대로 통과해야 함.
- [ ] **Step 5: 커밋** — `feat(infra): 노드·부하 발생기 보안 그룹, 데이터 크기 전환`

### Task 4: env 층 — EKS 클러스터·시스템 노드·ALB 두 대상 그룹

**Files:** Delete `infra/env/ecs.tf` / Create `infra/env/eks.tf` / Modify `alb.tf`, `monitoring.tf`, `outputs.tf`, `variables.tf`, `tests/env.tftest.hcl`, `terraform.tfvars.example`

**Interfaces:**
- Consumes: base 출력 `deploy_role_arn`, `team_role_arn`(Task 2). 변수 `admin_principal_arn`(인프라 담당 IAM 주체), `kubernetes_version`(기본 없음).
- Produces (platform이 원격 상태로 읽음): 출력 `db_host`, `redis_url`, `cluster_name`(`nmm`), `cluster_endpoint`, `cluster_ca`, `node_role_arn`(시스템·Karpenter 노드 공용 `nmm-eks-node`), `node_sg_id`, `loadgen_sg_id`, `cluster_sg_id`, `tg_api_arn`, `tg_realtime_arn`, `alerts_topic_arn`, `db_secret_arn`, `vpc_id`. 대상 그룹 이름 `nmm-tg-api`(8000), `nmm-tg-realtime`(8001).

- [ ] **Step 1: 실패하는 테스트** — `run "runtime"`을 `run "eks"`와 `run "alb"`로 교체.
  - `eks`: 클러스터 이름 `nmm`, `version == var.kubernetes_version`, `access_config.authentication_mode == "API"`, 서브넷 = 앱 2개, 퍼블릭+프라이빗 엔드포인트. 노드 그룹: `instance_types == ["m6i.large"]`, `capacity_type == "ON_DEMAND"`, 크기 2/2/2, taint `CriticalAddonsOnly`. 애드온 집합 ⊇ `vpc-cni, coredns, kube-proxy, eks-pod-identity-agent, aws-ebs-csi-driver`.
  - `access`(Review Focus 5): 접근 항목 3개 — 관리자(`AmazonEKSClusterAdminPolicy`, 범위 cluster), 배포(`AmazonEKSEditPolicy`, 범위 `namespace`, `namespaces == ["nmm"]`), 팀(`AmazonEKSViewPolicy`, 범위 `namespace`, `["nmm"]`, `kubernetes_groups == ["nmm-team"]`).
  - 출력 `db_host`(RDS 주소), `redis_url`(`rediss://<primary>:6379/0`)이 있음.
  - `alb`: 대상 그룹 2개(포트 8000/8001, 헬스 `/api/health`·`/ws-health`, `ip`), `/ws*` 규칙 → realtime, 기존 api 규칙 유지. ECS 자원이 하나도 없음(`aws_ecs_*` 참조 제거).
  - 알람 2개는 그대로(`nmm-tg-api` 기준).
- [ ] **Step 2: 실패 확인** — `terraform -chdir=infra/env test`.
- [ ] **Step 3: 구현** — 클러스터 IAM 역할 `nmm-eks-cluster`, 노드 역할 `nmm-eks-node`(Worker·CNI·ECR 읽기 정책 + SSM). 노드 그룹 보안 그룹은 시작 템플릿으로 `nmm-sg-node` + 클러스터 SG. EBS CSI 애드온에는 Pod Identity 역할(`AmazonEBSCSIDriverPolicy`)을 붙인다. 클러스터 SG에서 node로 오는 규칙은 EKS가 만든다. mock ARN 기본값은 테스트 파일 `mock_provider`에 추가(이전 Task 5의 방식).
- [ ] **Step 4: 통과 확인** — `fmt -check`, `validate`, `test` → 전체 통과, `grep -rn "aws_ecs" infra/env`가 빈 결과.
- [ ] **Step 5: 커밋** — `feat(infra): ECS를 EKS 클러스터·시스템 노드로, realtime 대상 그룹`

### Task 5: platform 층 — 컨트롤러·Karpenter·클러스터 객체·권한

**Files:** Create `infra/platform/{versions,variables,env,lb_controller,external_secrets,karpenter,cluster_objects,rbac}.tf`, `tests/platform.tftest.hcl`, `terraform.tfvars.example`

**Interfaces:**
- Consumes: env 출력 전부(Task 4), 원격 상태 키 `env/terraform.tfstate`.
- Produces: 네임스페이스 `nmm`(라벨 `elbv2.k8s.aws/pod-readiness-gate-inject=enabled`)·`loadtest`·`monitoring`, Secret `nmm-db`(키 `DB_USER`, `DB_PASSWORD`), ConfigMap `nmm-config`(`DB_HOST`=env `db_host`, `DB_PORT`=`5432`, `DB_NAME`=`nmm`, `REDIS_URL`=env `redis_url`), TargetGroupBinding `api`→Service `api`:8000, `realtime`→Service `realtime`:8001, NodePool `app`(라벨 `nmm/pool=app`), `loadgen`(라벨 `nmm/pool=loadgen`, taint `nmm/loadgen`), Role `nmm-team`(loadtest: `testruns` 만들기·지우기, monitoring: `pods/portforward`). Task 7·8이 이 이름을 쓴다.

- [ ] **Step 1: 실패하는 테스트** — `mock_provider "aws"`, `"helm"`, `"kubectl"` + env 원격 상태 `override_data`.
  - `run "charts"`: 릴리스 4개(lb-controller, external-secrets, karpenter, + Task 6의 것 제외) 모두 `version`이 비어 있지 않음(고정), 값에 `CriticalAddonsOnly` toleration.
  - `run "karpenter"`(Review Focus 2): `loadgen` EC2NodeClass의 서브넷 선택이 태그 `nmm/loadgen=true`, `associatePublicIPAddress: true`, 보안 그룹 = loadgen SG + 클러스터 SG. `app` NodePool `limits.cpu == "96"`, `loadgen` `"64"`, 둘 다 `consolidationPolicy == "WhenEmptyOrUnderutilized"`, `consolidateAfter == "10m"`, `capacity-type ∈ [spot, on-demand]`(app), `[spot]`(loadgen), `kubernetes.io/arch == amd64`. Spot 중단 SQS 큐와 EventBridge 규칙 4개 존재.
  - `run "objects"`: ConfigMap `nmm-config`의 `DB_HOST`·`REDIS_URL`이 env 출력과 같고 `REDIS_URL`이 `rediss://`로 시작, TargetGroupBinding 두 개의 `targetGroupARN`이 env 출력과 같음, 네임스페이스 라벨, ExternalSecret이 `nmm/db`의 `username`·`password`를 `DB_USER`·`DB_PASSWORD`로.
  - `run "rbac"`: Role 규칙이 `k6.io` `testruns`에 `create, delete, get, list, watch`, `pods/portforward`에 `create`(monitoring).
  - (객체 YAML은 `kubectl_manifest.yaml_body`를 `yamldecode`해서 단언)
- [ ] **Step 2: 실패 확인** — `terraform -chdir=infra/platform init -backend=false && terraform -chdir=infra/platform test`.
- [ ] **Step 3: 구현** — 차트 버전은 만드는 날 각 공식 차트의 최신 안정판으로 고정(버전과 날짜를 주석으로). Pod Identity 연결: LB 컨트롤러, External Secrets(`nmm/*` 읽기), Karpenter. Karpenter 노드 역할은 env의 `nmm-eks-node` 재사용(접근 항목 타입 `EC2_LINUX`는 노드 그룹이 이미 만듦). **NodePool·EC2NodeClass `kubectl_manifest`에 `depends_on = [helm_release.karpenter]`** (destroy 때 이것들이 먼저 지워짐).
- [ ] **Step 4: 통과 확인** — `fmt -check`, `validate`, `test` 통과. Review Focus 1: `terraform -chdir=infra/platform graph | grep -E "kubectl_manifest.nodepool.*helm_release.karpenter"` 한 줄 이상.
- [ ] **Step 5: 커밋** — `feat(infra): platform 층 — LB 컨트롤러, External Secrets, Karpenter, 클러스터 객체, 팀 권한`

### Task 6: platform 층 — 관측·자동 확장·k6-operator

**Files:** Create `infra/platform/{observability,scaling,loadtest}.tf`, `infra/platform/dashboards/loadtest.json` / Modify `tests/platform.tftest.hcl`

**Interfaces:**
- Consumes: Task 1 지표 이름·포트, Task 5 네임스페이스·노드 이름, env `alerts_topic_arn`.
- Produces: Prometheus 서비스 `prometheus-operated.monitoring:9090`(k6 원격 쓰기 주소 `http://prometheus-operated.monitoring:9090/api/v1/write`), ServiceMonitor `api`·`realtime`(포트 이름 `http`, 경로 `/metrics`)·`worker-match`(포트 이름 `metrics` 9100), ScaledObject `worker-match`(min 1, max 1, 지표 `nmm_pool_waiting`).

- [ ] **Step 1: 실패하는 테스트** — `run "observability"`: kube-prometheus-stack 값에 보관 `7d`, 저장소 `50Gi` gp3, 원격 쓰기 수신 켬(`enableRemoteWriteReceiver`), Alertmanager 수신자 SNS(`alerts_topic_arn`), 규칙 "시스템 외 노드 2시간"(`count(kube_node_labels{label_nmm_pool!=""}) > 0` for `2h`, kube-state-metrics `metricLabelsAllowlist`에 `nodes=[nmm/pool]`), 대시보드 ConfigMap이 `dashboards/loadtest.json`을 담음. `run "scaling"`: metrics-server·KEDA·k6-operator 릴리스 버전 고정, ScaledObject min/max 1/1·쿼리에 `nmm_pool_waiting`.
- [ ] **Step 2: 실패 확인** — `terraform -chdir=infra/platform test`.
- [ ] **Step 3: 구현** — Grafana CloudWatch 데이터 소스는 Pod Identity(CloudWatch 읽기). 대시보드 패널은 설계 §5.9 목록 그대로(초당 요청, p50/p95/p99, 오류율, WS 연결, 파드 수, 노드 수 풀별, Redis·RDS CloudWatch, 대기 인원). 모든 차트에 시스템 노드 toleration.
- [ ] **Step 4: 통과 확인** — `fmt -check`, `validate`, `test` 통과. `python -I -c "import json,sys;json.load(open(sys.argv[1]))" infra/platform/dashboards/loadtest.json`.
- [ ] **Step 5: 커밋** — `feat(infra): 관측(Prometheus·Grafana), KEDA, k6-operator`

### Task 7: `k8s/` 앱 매니페스트

**Files:** Create `k8s/kustomization.yaml`, `k8s/api.yaml`, `k8s/realtime.yaml`, `k8s/workers.yaml`, `k8s/test_manifests.py`

**Interfaces:**
- Consumes: Task 1 포트·경로, Task 5 Secret `nmm-db`·ConfigMap `nmm-config`(`envFrom`), 노드 라벨 `nmm/pool=app`, TargetGroupBinding이 찾는 Service 이름 `api`·`realtime`.
- Produces (CI/CD 계약, 설계 §5.8): 네임스페이스 `nmm`, Deployment `api`·`realtime`·`worker-predict`·`worker-match`, 컨테이너 이름 `app`, 이미지 자리표시자 `nmm-services`. 환경 값은 platform이 만든 `nmm-config`·`nmm-db`를 읽기만 한다(`k8s/`에 주소·비밀 없음).

- [ ] **Step 1: 실패하는 테스트** — `test_manifests.py`가 `kubectl kustomize k8s`(subprocess) 결과를 `yaml.safe_load_all`로 읽어 단언:
  - `test_names`: Deployment 이름 집합, 모든 컨테이너 이름 `app`, 이미지 `nmm-services`(태그 없음 또는 `latest` 아님).
  - `test_resources`: 모든 컨테이너에 `requests.cpu`·`requests.memory`.
  - `test_placement`(Review Focus 3): 모든 파드 `nodeSelector == {"nmm/pool": "app"}`, toleration 없음.
  - `test_scaling`: HPA `api`·`realtime` min 2 max 40 CPU 60, PDB `minAvailable: 1`, `topologySpreadConstraints` 키 `topology.kubernetes.io/zone`.
  - `test_realtime`: `terminationGracePeriodSeconds == 60`, 준비 검사 `/ws-health`.
  - `test_worker_match`: `strategy.type == "Recreate"`, `replicas == 1`, 포트 이름 `metrics` 9100.
  - `test_no_access_log`: api·realtime 명령에 `--no-access-log`.
  - `test_secret_env`: api의 `DB_USER`·`DB_PASSWORD`가 Secret `nmm-db`에서.
- [ ] **Step 2: 실패 확인** — `python -I -m pytest -q k8s/test_manifests.py`(로컬 python, pyyaml·pytest 필요하면 `pip install`) → kustomize 실패.
- [ ] **Step 3: 구현** — 위 값 그대로. Service 포트 이름 `http`.
- [ ] **Step 4: 통과 확인** — pytest 통과. 스키마 검사: `kubectl kustomize k8s | docker run --rm -i ghcr.io/yannh/kubeconform -strict -summary -ignore-missing-schemas` → `Invalid: 0, Errors: 0`.
- [ ] **Step 5: 커밋** — `feat(k8s): 앱 매니페스트 (api, realtime, 워커)`

### Task 8: `loadtest/` k6 시나리오와 단계별 실행

**Files:** Create `loadtest/scenarios/rider_rush.js`, `loadtest/scenarios/ws_hold.js`, `loadtest/scenarios/driver_location.js`, `loadtest/runs/stage-{1,2,3,4,5}.yaml`, `loadtest/test_runs.py`, `loadtest/README.md`

**Interfaces:**
- Consumes: api `/api/requests`, `/api/groups/{gid}/confirm`, realtime `/ws`, 환경 변수 `BASE_URL`(기본 `https://api.<도메인>`), Task 6 원격 쓰기 주소, Task 5 노드 라벨·taint·네임스페이스 `loadtest`.
- Produces: `TestRun` 이름 `stage-<n>`, 단계별 값은 설계 §5.12 표(1: 10분 5만 신청, 2: ×5, 3: WS 5만 + 초당 500, 4: WS 10만 + 위치 초당 1만, 5: WS 20만 + 위치 초당 3만). `driver_location.js`는 기사 API가 없으므로 `__ENV.DRIVER_API` 없으면 즉시 끝나는 자리만.

- [ ] **Step 1: 실패하는 테스트** — `test_runs.py`:
  - `test_testrun_placement`(Review Focus 3): 모든 `runs/*.yaml`의 runner `nodeSelector == {"nmm/pool": "loadgen"}`, toleration `nmm/loadgen`, 어노테이션 `karpenter.sh/do-not-disrupt: "true"`, 네임스페이스 `loadtest`.
  - `test_parallelism`: stage 1·2 ≤ 3, stage 5 ≥ 10, 모든 단계 runner `resources.requests` 있음.
  - `test_remote_write`: `K6_PROMETHEUS_RW_SERVER_URL`이 Task 6 주소, `--out experimental-prometheus-rw`.
- [ ] **Step 2: 실패 확인** — `python -I -m pytest -q loadtest/test_runs.py`.
- [ ] **Step 3: 구현** — 시나리오는 `constant-arrival-rate`(신청)·`ramping-vus`(WS 유지). k6 태그는 `scenario`, `status`만(설계 §5.9).
- [ ] **Step 4: 통과 확인** — pytest 통과. 로컬 실연: `docker compose up -d` 후 `docker run --rm --network nmm_default -e BASE_URL=http://api:8000 -e WS_URL=ws://realtime:8001 -v ${PWD}/loadtest:/lt grafana/k6 run --vus 20 --duration 30s /lt/scenarios/rider_rush.js` → `checks` 100%, `http_req_failed` 0%.
- [ ] **Step 5: 커밋** — `feat(loadtest): k6 시나리오와 단계별 TestRun`

### Task 9: CI/CD 인계 문서와 실행 순서

**Files:** Create `docs/cicd-handoff.md` / Rewrite `infra/README.md` / Modify `README.md`

- [ ] **Step 1: `docs/cicd-handoff.md`** — 설계 §5.8 표·권한·규칙 그대로, 그리고 CI/CD 담당이 저장소 변수로 둘 것: `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN`, `EKS_CLUSTER_NAME=nmm`, `K8S_NAMESPACE=nmm`, `ECR_REPOSITORY=nmm-services`. 값 확인 명령(`terraform -chdir=infra/base output -raw deploy_role_arn`). 테스트 명령(`cd services && pytest -q`). 하지 말 것 목록.
- [ ] **Step 2: `infra/README.md`** — 순서: 0 계정·할당량 신청 → 1 상태 버킷 → 2 도메인 → 3 base → 4 env(쿠버네티스 버전 확인 `aws eks describe-cluster-versions --query "clusterVersions[?status=='STANDARD_SUPPORT'].clusterVersion"`) → 5 platform(두 번 apply가 필요하면 그 이유) → 6 첫 배포(§5.8 명령) → 7 확인 → 8 부하 테스트 실행·`load_profile` 전환·ALB 용량 예약 → 끝내기(설계 §5.13 순서 그대로, 남은 EC2 확인 명령 `aws ec2 describe-instances --filters Name=tag-key,Values=karpenter.sh/nodepool`). 모든 명령은 저장소 루트에서 `-chdir`.
- [ ] **Step 3: 전체 확인** — `terraform -chdir=infra/{base,env,platform} test`, `docker compose run --rm api pytest -q`, `python -I -m pytest -q k8s loadtest` 모두 통과. `git grep -nE "[0-9]{12}" -- ':!*.tftest.hcl' ':!*.lock.hcl'` → 계정 ID처럼 보이는 12자리 숫자 없음(테스트 가짜 값 제외).
- [ ] **Step 4: 커밋** — `docs: CI/CD 인계 문서와 EKS 실행 순서`
