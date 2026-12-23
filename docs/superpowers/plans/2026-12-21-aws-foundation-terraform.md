# AWS 바닥층 Terraform 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 설계 문서의 AWS 바닥층(base·env 두 층)을 Terraform 코드로 쓰고, AWS에 접속하지 않고 가짜 AWS(mock provider)로 검증한다. 앱 코드는 바닥에 맞게 고친다.

**Architecture:** `infra/base`(항상 두는 층)와 `infra/env`(켜고 끄는 층)를 각각 독립 Terraform 루트로 둔다. env는 base의 출력을 S3 원격 상태로 읽는다. 각 루트는 `terraform test` + `mock_provider "aws"` + `command = apply`로 실제 AWS 없이 값을 검사한다.

**Tech Stack:** Terraform ≥ 1.10, hashicorp/aws ~> 5.0, hashicorp/random ~> 3.6, GitHub Actions, Python 3.12(FastAPI, pytest)

**Spec:** `nmm-platform/docs/aws-foundation-design.md`

## Global Constraints

- **AWS에 접속하지 않는다.** `terraform plan/apply`(실제), `aws` CLI 호출 금지. 허용: `terraform fmt`, `terraform init -backend=false`, `terraform validate`, `terraform test`(mock).
- 리전 `ap-northeast-2`, AZ `ap-northeast-2a`, `ap-northeast-2c`
- 이름 `nmm-<역할>`, 모든 자원 태그 `Project=nmm`, `Env=demo`, `ManagedBy=terraform` (provider `default_tags`)
- Terraform `>= 1.10`, aws provider `~> 5.0`
- 비밀값(비밀번호, 메일 주소, 계정 ID)은 코드와 커밋에 넣지 않는다. `*.tfvars`는 git에서 제외하고 `*.tfvars.example`만 커밋한다.
- 커밋은 로컬 git에만. push 금지.
- 저장소: `pretty-apple/MOATA` (공개 저장소). 로컬 `나만무/MOATA`, 작업 브랜치 `feat/aws-foundation`(dev에서 분기). main·dev는 PR 승인 2개가 필요하다.
- 배포 역할 신뢰 조건의 저장소 값은 `pretty-apple/MOATA`, 배포는 `main` push에서만.
- 공개 저장소다: Actions 로그도 공개되므로 비밀값을 출력하지 않는다.

## Review Focus

1. **DB 비밀번호에 특수문자** → `random_password`가 `@ / :` 를 만들면 접속 주소가 깨진다. Task 1 `test_database_url_escapes_password`, Task 4 `override_special` 검사로 고정.
2. **env를 지웠다 다시 만들 때 비밀 이름 충돌** → Secrets Manager는 기본 7~30일 삭제 대기라 `nmm/db`를 바로 다시 못 만든다. Task 4에서 `recovery_window_in_days == 0` 검사.
3. **두 번째 destroy 때 RDS 마지막 스냅샷 이름 충돌** → 고정 이름이면 두 번째 destroy가 실패한다. Task 4에서 `random_id` 접미사 검사.
4. **Route 53에서 산 도메인의 호스팅 영역이 둘이 됨** → `create_hosted_zone = false`면 영역 자원을 만들지 않고 기존 영역을 읽는다. Task 2 `run "existing_zone"` 검사.
5. **처음 env apply 때 ECR에 이미지가 없음** → api 작업이 이미지를 못 받아 계속 재시작한다. Task 6 README 순서(부트스트랩 이미지 push 후 env apply)와 그 확인 명령.

---

## 파일 구조

```
MOATA/
├─ .gitignore                         (수정: python·terraform 항목)
├─ docker-compose.yml                 (수정: schema.sql 마운트, URL 경로)
├─ db/init.sql                        (삭제 → services/schema.sql로 이동)
├─ services/
│   ├─ common.py                      (수정: database_url())
│   ├─ api.py                         (수정: /api 접두사, 시작 시 스키마)
│   ├─ realtime.py                    (수정: /ws-health)
│   ├─ simulator.py, loadtest.py      (수정: 기본 URL)
│   ├─ schema.sql                     (새로)
│   └─ test_config.py                 (새로)
├─ infra/
│   ├─ README.md                      (새로: 실행 순서, 부트스트랩, 지우기)
│   ├─ base/
│   │   ├─ versions.tf  variables.tf  outputs.tf
│   │   ├─ oidc.tf  ecr.tf  dns.tf  budget.tf
│   │   ├─ terraform.tfvars.example
│   │   └─ tests/base.tftest.hcl
│   └─ env/
│       ├─ versions.tf  variables.tf  outputs.tf  base.tf
│       ├─ network.tf  security.tf  data_stores.tf
│       ├─ alb.tf  ecs.tf  monitoring.tf
│       ├─ terraform.tfvars.example
│       └─ tests/env.tftest.hcl
└─ .github/workflows/deploy.yml       (새로)
```

---

### Task 0: 도구와 저장소 준비

**Files:**
- Modify: `.gitignore`

- [ ] **Step 1: Terraform 설치 (사용자 승인 후)** — 다운로드라 실행 전에 사용자에게 묻는다: `winget install --id Hashicorp.Terraform -e` (출처 HashiCorp, 약 30MB). 새 PowerShell에서 `terraform version`이 `v1.10` 이상이면 통과.
- [ ] **Step 2: 저장소** — `pretty-apple/MOATA`를 `나만무/MOATA`로 받고 `origin/dev`에서 `feat/aws-foundation` 브랜치. `nmm-platform/` 내용을 복사하고, 팀 `.gitignore`·README는 덮어쓰지 않고 합친다. push하지 않는다.
- [ ] **Step 3: `.gitignore`에 추가**

```
.terraform/
*.tfstate
*.tfstate.*
*.tfvars
!*.tfvars.example
.terraform.lock.hcl.bak
```

- [ ] **Step 4: 확인** — `git status`에 `.env`, `.terraform/`가 안 보이면 통과.
- [ ] **Step 5: 커밋** — `git add -A && git commit -m "chore: 로컬 세팅 초안을 저장소로"`

---

### Task 1: 앱 코드를 바닥에 맞추기 (설계 §5.11)

**Files:**
- Modify: `services/common.py`, `services/api.py`, `services/realtime.py`, `services/simulator.py`, `services/loadtest.py`, `docker-compose.yml`
- Create: `services/schema.sql`, `services/test_config.py`
- Delete: `db/init.sql`

**Interfaces:**
- Produces: `common.database_url() -> str`, api 경로 `/api/health`, `/api/requests`, `/api/groups/{gid}/confirm`, realtime 경로 `/ws`, `/ws-health`. 환경 변수 `DATABASE_URL` 또는 `DB_HOST`, `DB_PORT`(기본 5432), `DB_NAME`(기본 nmm), `DB_USER`, `DB_PASSWORD`. Task 5의 ECS 작업 정의가 이 이름을 쓴다.

- [ ] **Step 1: 실패하는 테스트 작성** — `services/test_config.py`

```python
import importlib
import common

def load(monkeypatch, **env):
    for k in ["DATABASE_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return importlib.reload(common)

def test_database_url_prefers_full_url(monkeypatch):
    c = load(monkeypatch, DATABASE_URL="postgresql://a:b@h:1/d", DB_HOST="x")
    assert c.database_url() == "postgresql://a:b@h:1/d"

def test_database_url_from_parts(monkeypatch):
    c = load(monkeypatch, DB_HOST="db.internal", DB_USER="nmm", DB_PASSWORD="pw")
    assert c.database_url() == "postgresql://nmm:pw@db.internal:5432/nmm"

def test_database_url_escapes_password(monkeypatch):
    c = load(monkeypatch, DB_HOST="h", DB_USER="nmm", DB_PASSWORD="p@ss/w:rd#")
    assert c.database_url() == "postgresql://nmm:p%40ss%2Fw%3Ard%23@h:5432/nmm"

def test_routes_have_prefix():
    import api, realtime
    api_paths = {r.path for r in api.app.routes}
    assert {"/api/health", "/api/requests", "/api/groups/{gid}/confirm"} <= api_paths
    assert "/requests" not in api_paths
    assert {"/ws", "/ws-health"} <= {r.path for r in realtime.app.routes}
```

- [ ] **Step 2: 실패 확인** — `docker compose run --rm --build --no-deps api pytest -q test_config.py` → `AttributeError: ... database_url` 와 경로 단언 실패.
- [ ] **Step 3: `database_url() -> str` in `services/common.py`** — `DATABASE_URL`이 있으면 그대로, 없으면 부분값으로 조립. 사용자·비밀번호는 `urllib.parse.quote(…, safe="")`. 기존 `DATABASE_URL` 상수를 지우고 `api.py`의 사용처를 `database_url()`로 바꾼다. 로컬 기본값(`DB_HOST` 등이 없고 `DATABASE_URL`도 없을 때)은 지금과 같은 `postgresql://nmm:nmm_local@localhost:5432/nmm`.
- [ ] **Step 4: api 경로** — `api.py`의 모든 경로에 `/api` 접두사(`APIRouter(prefix="/api")`). `lifespan`에서 풀을 연 뒤 `services/schema.sql`을 한 번 실행(`ensure_schema`). `db/init.sql` 내용을 `services/schema.sql`로 옮기고 `db/init.sql`은 지운다. compose의 postgres 볼륨은 `./services/schema.sql:/docker-entrypoint-initdb.d/init.sql:ro`로 바꾼다.
- [ ] **Step 5: realtime** — `GET /ws-health` 추가. 기존 `/health`와 같은 동작. 기존 `/health`는 지운다.
- [ ] **Step 6: 시뮬레이터·부하 테스트·compose 기본 URL** — `API_URL` 기본값 `http://localhost:8000/api`, compose에서 `http://api:8000/api`. 코드의 `"/requests"`, `"/groups/..."` 호출은 그대로(기본 URL이 `/api`를 포함). `WS_URL`은 그대로.
- [ ] **Step 7: 전체 테스트** — `docker compose run --rm --build --no-deps api pytest -q` → `8 passed`(기존 4 + 새 4).
- [ ] **Step 8: 한 바퀴 확인** — `docker compose up --build -d` 후 `docker compose --profile sim run --rm simulator` → 마지막 줄 `한 바퀴 통과`. `curl -s localhost:8000/api/health` → `{"ok":true}`.
- [ ] **Step 9: 커밋** — `git commit -am "feat: AWS 바닥에 맞춰 /api 경로, DB 주소 조립, 시작 시 스키마"` (새 파일 `git add` 포함)

---

### Task 2: base 층 (항상 두는 층)

**Files:**
- Create: `infra/base/{versions,variables,outputs,oidc,ecr,dns,budget}.tf`, `infra/base/terraform.tfvars.example`, `infra/base/tests/base.tftest.hcl`

**Interfaces:**
- Variables: `github_repo` (string, `"owner/name"`), `domain_name` (string), `create_hosted_zone` (bool, 기본 `false`), `alert_email` (string, sensitive), `monthly_budget_usd` (number, 기본 `400`)
- Outputs (Task 3~6이 이 이름으로 읽는다): `ecr_repository_url`, `certificate_arn`, `zone_id`, `domain_name`, `deploy_role_arn`
- Backend: `backend "s3" {}` 부분 설정. 실제 값(`bucket`, `key = "base/terraform.tfstate"`, `region`, `use_lockfile = true`)은 `terraform init -backend-config=…`로 넣는다.

- [ ] **Step 1: 실패하는 테스트** — `infra/base/tests/base.tftest.hcl`. 모든 `run`은 `command = apply`, 파일 맨 위 `mock_provider "aws" {}`, 공통 `variables { github_repo = "team/nmm-platform", domain_name = "example.com", alert_email = "a@example.com" }`.

| run | 조건 | 단언 |
|---|---|---|
| `ecr` | 기본 | `aws_ecr_repository.services.name == "nmm-services"`, `force_delete == true`, 수명 주기 정책 JSON에 `"countNumber": 10` 포함 |
| `deploy_role` | 기본 | 신뢰 정책의 `token.actions.githubusercontent.com:sub` 조건 값 `== "repo:team/nmm-platform:ref:refs/heads/main"`, `aud == "sts.amazonaws.com"` |
| `budget` | 기본 | `limit_amount == "400"`, 알림 3개의 `threshold` 집합 `== [50, 80, 100]` |
| `new_zone` | `create_hosted_zone = true` | `length(aws_route53_zone.this) == 1`, `aws_acm_certificate.api.domain_name == "api.example.com"`, `validation_method == "DNS"` |
| `existing_zone` | `create_hosted_zone = false`, `override_data { target = data.aws_route53_zone.existing[0], values = { zone_id = "Z123" } }` | `length(aws_route53_zone.this) == 0`, `output.zone_id == "Z123"` |

- [ ] **Step 2: 실패 확인** — `cd infra/base && terraform init -backend=false && terraform test` → 자원이 없어 실패.
- [ ] **Step 3: 구현**
  - `versions.tf`: `required_version >= 1.10`, aws `~> 5.0`, provider `region = "ap-northeast-2"` + `default_tags`(Global Constraints)
  - `oidc.tf`: `aws_iam_openid_connect_provider.github` (url `https://token.actions.githubusercontent.com`, client `sts.amazonaws.com`, thumbprint `6938fd4d98bab03faadb97b34396831e3780aea1`), 역할 `nmm-github-deploy`. 권한: ECR push(`nmm-services`만) + `ecr:GetAuthorizationToken`, `ecs:RegisterTaskDefinition`, `ecs:DescribeTaskDefinition`, `ecs:UpdateService`, `ecs:DescribeServices`(클러스터 `nmm`), `iam:PassRole`(`arn:aws:iam::<계정>:role/nmm-ecs-*`, `data.aws_caller_identity`)
  - `ecr.tf`: 저장소 `nmm-services`, `force_delete = true`, 수명 주기 최근 10개
  - `dns.tf`: `aws_route53_zone.this` (`count = var.create_hosted_zone ? 1 : 0`), `data.aws_route53_zone.existing` (`count = var.create_hosted_zone ? 0 : 1`), `local.zone_id`. ACM `api.${var.domain_name}` DNS 검증 + 검증 레코드 + `aws_acm_certificate_validation`
  - `budget.tf`: 월 `COST` 예산 `nmm-monthly`, 50/80/100% `ACTUAL` 알림 → `var.alert_email`
  - `terraform.tfvars.example`: 변수마다 예시값과 한 줄 설명
- [ ] **Step 4: 통과 확인** — `terraform fmt -check && terraform validate && terraform test` → `Success! 5 passed`
- [ ] **Step 5: 커밋** — `git add infra/base && git commit -m "feat(infra): base 층 — OIDC 배포 역할, ECR, 도메인·인증서, 예산"`

---

### Task 3: env 층 — 네트워크와 보안 그룹

**Files:**
- Create: `infra/env/{versions,variables,base,network,security,outputs}.tf`, `infra/env/terraform.tfvars.example`, `infra/env/tests/env.tftest.hcl`

**Interfaces:**
- Consumes: base 출력 (Task 2) — `data.terraform_remote_state.base` (backend s3, `bucket = var.state_bucket`, `key = "base/terraform.tfstate"`)
- Variables: `state_bucket` (string), `alert_email` (string, sensitive)
- Produces (Task 4·5가 쓰는 자원 이름): `aws_vpc.main`, `aws_subnet.public["a"|"c"]`, `aws_subnet.app["a"|"c"]`, `aws_subnet.data["a"|"c"]`, `aws_security_group.alb`, `aws_security_group.app`, `aws_security_group.data`
- 테스트 공통: `mock_provider "aws" {}`, `mock_provider "random" {}`, `override_data { target = data.terraform_remote_state.base, values = { outputs = { ecr_repository_url = "111111111111.dkr.ecr.ap-northeast-2.amazonaws.com/nmm-services", certificate_arn = "arn:aws:acm:ap-northeast-2:111111111111:certificate/x", zone_id = "Z123", domain_name = "example.com", deploy_role_arn = "arn:aws:iam::111111111111:role/nmm-github-deploy" } } }`, `variables { state_bucket = "nmm-tfstate-test", alert_email = "a@example.com" }`

- [ ] **Step 1: 실패하는 테스트** — `run "network"`, `run "security_groups"` (둘 다 `command = apply`)

| 단언 | 값 |
|---|---|
| VPC CIDR | `10.0.0.0/16` |
| 퍼블릭 a / c | `10.0.0.0/24` / `10.0.1.0/24` |
| 앱 a / c | `10.0.16.0/20` / `10.0.32.0/20` |
| 데이터 a / c | `10.0.100.0/24` / `10.0.101.0/24` |
| 서브넷 AZ | a → `ap-northeast-2a`, c → `ap-northeast-2c` |
| NAT 개수 | `length(aws_nat_gateway.main) == 1` 이고 퍼블릭 a에 있음 |
| 데이터 라우팅 테이블 | `0.0.0.0/0` 경로 없음 |
| S3 엔드포인트 | `vpc_endpoint_type == "Gateway"`, 앱 라우팅 테이블에 연결 |
| ALB 규칙 | 443, 80 ← `0.0.0.0/0` |
| 앱 규칙 | 8000, 8001 ← `aws_security_group.alb.id`; 5000 ← `aws_security_group.app.id` |
| 데이터 규칙 | 5432, 6379 ← `aws_security_group.app.id`, 그 외 들어오는 규칙 없음 |

- [ ] **Step 2: 실패 확인** — `cd infra/env && terraform init -backend=false && terraform test` → 실패
- [ ] **Step 3: 구현** — 서브넷은 `for_each`(키 `a`, `c`), 들어오는 규칙은 규칙당 `aws_vpc_security_group_ingress_rule` 하나(검사하기 쉬움). 나가는 규칙은 각 SG에 `0.0.0.0/0` 전체 허용 하나. 데이터 서브넷 라우팅 테이블에는 로컬 경로만.
- [ ] **Step 4: 통과 확인** — `terraform fmt -check && terraform validate && terraform test` → `2 passed`
- [ ] **Step 5: 커밋** — `git commit -m "feat(infra): env 네트워크·보안 그룹"`

---

### Task 4: env 층 — 데이터 (RDS, Redis, DB 비밀)

**Files:**
- Create: `infra/env/data_stores.tf`
- Modify: `infra/env/tests/env.tftest.hcl`, `infra/env/outputs.tf`

**Interfaces:**
- Consumes: `aws_subnet.data`, `aws_security_group.data` (Task 3)
- Produces: `aws_db_instance.main`, `aws_secretsmanager_secret.db` (JSON 키 `username`, `password`), `aws_elasticache_replication_group.main`, 출력 `db_secret_arn`

- [ ] **Step 1: 실패하는 테스트** — `run "data_stores"`

| 단언 | 값 |
|---|---|
| RDS | `engine == "postgres"`, `engine_version == "16"`, `instance_class == "db.t4g.micro"`, `allocated_storage == 20`, `storage_type == "gp3"`, `multi_az == false`, `publicly_accessible == false`, `backup_retention_period == 7`, `skip_final_snapshot == false`, `db_name == "nmm"`, `username == "nmm"` |
| 스냅샷 이름 | `startswith(aws_db_instance.main.final_snapshot_identifier, "nmm-db-final-")` |
| 비밀번호 | `random_password.db.special == true`, `random_password.db.override_special == "-_"`, `length == 32` |
| 비밀 | `aws_secretsmanager_secret.db.name == "nmm/db"`, `recovery_window_in_days == 0` |
| Redis | `node_type == "cache.t4g.micro"`, `num_cache_clusters == 1`, `transit_encryption_enabled == true`, `automatic_failover_enabled == false`, `engine == "redis"` |

- [ ] **Step 2: 실패 확인** — `terraform test` → 새 run 실패
- [ ] **Step 3: 구현** — DB 서브넷 그룹·ElastiCache 서브넷 그룹은 데이터 서브넷 2개. `random_id.snapshot` (byte_length 4)로 스냅샷 접미사. 비밀 값은 `jsonencode({ username = "nmm", password = random_password.db.result })`.
- [ ] **Step 4: 통과 확인** — `terraform fmt -check && terraform validate && terraform test` → `3 passed`
- [ ] **Step 5: 커밋** — `git commit -m "feat(infra): env RDS·Redis·DB 비밀"`

---

### Task 5: env 층 — 실행 터 (ALB, ECS api, DNS, 알람)

**Files:**
- Create: `infra/env/alb.tf`, `infra/env/ecs.tf`, `infra/env/monitoring.tf`
- Modify: `infra/env/tests/env.tftest.hcl`, `infra/env/outputs.tf`

**Interfaces:**
- Consumes: Task 1 환경 변수 이름과 경로, Task 2 출력(`certificate_arn`, `zone_id`, `domain_name`, `ecr_repository_url`), Task 3·4 자원
- Produces: 역할 `nmm-ecs-exec`, `nmm-ecs-task-api` (Task 2의 `PassRole` 패턴 `nmm-ecs-*`와 맞아야 함), 클러스터 `nmm`, 서비스 `nmm-api`, 작업 정의 패밀리 `nmm-api`, 컨테이너 이름 `api`, 대상 그룹 `nmm-tg-api`. 출력 `api_url` (`https://api.<domain>`), `cluster_name`, `api_service_name`, `alb_dns_name`

- [ ] **Step 1: 실패하는 테스트** — `run "runtime"`

| 단언 | 값 |
|---|---|
| ALB | `idle_timeout == 300`, `internal == false`, 서브넷 = 퍼블릭 2개 |
| 80 리스너 | 기본 동작 `redirect`, `port == "443"`, `status_code == "HTTP_301"` |
| 443 리스너 | `certificate_arn` = base 출력, 기본 동작 `fixed-response` 404 |
| api 규칙 | 경로 조건 값 집합 `== ["/api/*", "/webhooks/*", "/admin*"]` → `nmm-tg-api` |
| 대상 그룹 | `name == "nmm-tg-api"`, `port == 8000`, `target_type == "ip"`, `health_check[0].path == "/api/health"` |
| 클러스터 | `name == "nmm"`, Container Insights `disabled` |
| 작업 정의 | `cpu == "256"`, `memory == "512"`, `requires_compatibilities == ["FARGATE"]`; 컨테이너 정의 JSON에서 `secrets`에 `DB_PASSWORD`(값이 `"${db_secret_arn}:password::"`), 환경 변수 `DB_HOST`, `DB_USER == "nmm"`, `DB_NAME == "nmm"`, `REDIS_URL`이 `rediss://`로 시작 |
| 서비스 | `desired_count == 1`, `launch_type == "FARGATE"`, `assign_public_ip == false`, 서브넷 = 앱 2개 |
| 로그 | `/nmm/api`, `retention_in_days == 7` |
| DNS | `aws_route53_record.api.name == "api.example.com"`, `type == "A"`, alias |
| 알람 | `length` 2개: `HTTPCode_Target_5XX_Count` (임계 10, 5분), `HealthyHostCount` (< 1) |

- [ ] **Step 2: 실패 확인** — `terraform test` → 새 run 실패
- [ ] **Step 3: 구현**
  - 작업 정의 이미지: `"${ecr_repository_url}:bootstrap"`, 명령 `["uvicorn","api:app","--host","0.0.0.0","--port","8000"]`
  - 서비스에 `lifecycle { ignore_changes = [task_definition] }` (설계 §5.8, CI와의 충돌 방지)
  - 실행 역할: `AmazonECSTaskExecutionRolePolicy` + `secretsmanager:GetSecretValue`(`nmm/db` ARN만)
  - 알람 → SNS 주제 `nmm-alerts` → 메일 `var.alert_email`
- [ ] **Step 4: 통과 확인** — `terraform fmt -check && terraform validate && terraform test` → `4 passed`. 그리고 `grep -n "ignore_changes" ecs.tf`가 한 줄 나와야 통과(Review Focus: CI 충돌).
- [ ] **Step 5: 커밋** — `git commit -m "feat(infra): env ALB·ECS api·DNS·알람"`

---

### Task 6: 배포 워크플로와 실행 순서 문서

**Files:**
- Create: `.github/workflows/deploy.yml`, `infra/README.md`
- Modify: `README.md` (infra 안내 한 줄)

**Interfaces:**
- Consumes: Task 2 출력 `deploy_role_arn`(GitHub 저장소 변수 `AWS_DEPLOY_ROLE_ARN`), Task 5 이름 `nmm`, `nmm-api`, 패밀리 `nmm-api`, 컨테이너 `api`

- [ ] **Step 1: 워크플로** — `main` push에서만. `permissions: { id-token: write, contents: read }`. 순서: checkout → `pip install -r services/requirements.txt && pytest -q services`(Redis 없이 도는 테스트만) → `aws-actions/configure-aws-credentials@v4`(`role-to-assume: ${{ vars.AWS_DEPLOY_ROLE_ARN }}`, 리전 `ap-northeast-2`) → `aws-actions/amazon-ecr-login@v2` → 빌드·push 태그 `${{ github.sha }}` → `aws ecs describe-task-definition --task-definition nmm-api` 로 현재 정의 받기 → `aws-actions/amazon-ecs-render-task-definition@v1`(컨테이너 `api`) → `aws-actions/amazon-ecs-deploy-task-definition@v2`(서비스 `nmm-api`, 클러스터 `nmm`, `wait-for-service-stability: true`)
- [ ] **Step 2: 워크플로 문법 확인** — `docker run --rm -v "${PWD}:/repo" -w /repo rhysd/actionlint:latest` → 출력 없음. (이미지 다운로드라 사용자 승인 후. 승인이 없으면 `python -c "import yaml,sys;yaml.safe_load(open(sys.argv[1]))" .github/workflows/deploy.yml`로 YAML만 확인하고 그렇다고 보고)
- [ ] **Step 3: `infra/README.md`** — 순서대로 명령과 확인 방법:
  0. 계정 준비 (사람): 루트 계정 MFA, 사람용 사용자(IAM Identity Center 또는 MFA 걸린 IAM 사용자), CLI 로그인. 루트로는 작업하지 않음
  1. 상태 버킷 손으로 만들기 (`aws s3api create-bucket` + 버전 관리 + 퍼블릭 차단 + 기본 암호화)
  2. 도메인 구매 (콘솔, 사람). Route 53에서 사면 `create_hosted_zone = false`
  3. `infra/base`: `terraform init -backend-config=…` → `plan` 확인 → `apply`. 외부 업체 도메인이면 출력된 네임서버를 업체에 입력하고, 인증서 검증이 끝날 때까지 기다림
  4. **부트스트랩 이미지 push**: `docker build -t <ecr>:bootstrap services && docker push <ecr>:bootstrap` → `aws ecr describe-images --repository-name nmm-services --image-ids imageTag=bootstrap`이 결과를 돌려주면 통과
  5. `infra/env`: init → plan → apply
  6. 확인: `curl https://api.<도메인>/api/health` → `{"ok":true}`, 시뮬레이터 `API_URL=https://api.<도메인>/api WS_URL=wss://api.<도메인>/ws`로 한 바퀴
  7. GitHub 저장소 변수 `AWS_DEPLOY_ROLE_ARN` 설정 후 `main` push로 배포 확인
  8. 끝낼 때: env destroy → 다음 날 Cost Explorer → 마지막에 base destroy, 상태 버킷·스냅샷 손으로 삭제
- [ ] **Step 4: 전체 확인** — `terraform -chdir=infra/base test`, `terraform -chdir=infra/env test`, `docker compose run --rm --no-deps api pytest -q` 모두 통과
- [ ] **Step 5: 커밋** — `git add .github infra/README.md README.md && git commit -m "feat: 배포 워크플로와 AWS 실행 순서 문서"`
