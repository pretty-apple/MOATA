# AWS 바닥층 설계 — 같이타 (택시 동승·분산 배차), EKS · 부하 테스트판

작성 2026-12-21 · 상태: 초안 (빌더 검토 반영, 승인 전) · 이전판: ECS Fargate 설계 (git 기록 `feat/aws-foundation` 브랜치 20a0824까지)

## 1. 왜 만드나

목업(승객 앱, 기사 앱, 운영자 백오피스)과 v3 아키텍처를 AWS에서 **한 달 동안 켜 두고, 대형 플랫폼처럼 부하 테스트를 반복**할 토대를 깐다.
실행 터는 **쿠버네티스(EKS)** 로 한다. 이유는 두 가지다.

- 부하에 맞춰 **파드와 노드가 함께 늘고 줄어드는 것**을 실제로 겪어 보고, 그 과정을 숫자로 남긴다.
- 업계 표준인 쿠버네티스 운영 경험을 팀 포트폴리오에 남긴다.

ECS로도 같은 부하는 버틴다(병목은 Redis·매칭 설계 쪽). EKS는 위 두 가지를 위해 고른 것이다.

## 2. 목표 · 비목표 · 반목표

- **목표**
  - 한 달 동안 팀이 언제든 붙는 EKS 환경 하나
  - 앱 → ALB → api·realtime(파드) → Redis/RDS가 HTTPS·WSS로 이어짐
  - `main`에 올리면 자동 배포
  - **부하 테스트를 버튼 하나로 반복**: 부하 발생기도 클러스터 안에서 띄우고, 결과를 대시보드로 본다
  - 부하에 따라 파드(HPA·KEDA)와 노드(Karpenter)가 자동으로 늘고, 끝나면 줄어든다
  - 부하 단계 목표 (§5.12): 1단계 시나리오(10분 5만 명) → 5단계 대형(동시 접속 20만, 기사 위치 초당 3만 건)까지 올려 **어디서 무너지는지** 찾는다. 50만은 20만을 통과한 뒤 한도를 올릴지 다시 정한다
- **비목표**
  - 고가용성(Multi-AZ RDS, NAT 2개, Aurora), 개발/운영 분리
  - Argo CD, 서비스 메시, 중앙 로그 수집(Loki·CloudWatch Logs) — 파드 로그는 `kubectl logs`로 본다
  - 5단계 목표를 반드시 통과하는 것. 앱의 확장 구조(매칭 지역 분할, 대상 지정 전송)는 앱 담당 몫이고, 바닥은 그걸 **재는 도구**를 준다
  - 결제·알림·AI 전화 같은 위층 기능
- **반목표** (동작은 해도 이러면 실패)
  - 콘솔에서 손으로 만든 자원이 남아 지우거나 다시 만들 수 없음
  - 부하 테스트 뒤 **노드가 줄지 않고** 요금이 계속 나감
  - 프로젝트가 끝났는데 Karpenter가 만든 EC2나 EBS가 남음
  - 비밀번호, 키가 git·로그·매니페스트에 노출됨
  - DB나 Redis가 인터넷에서 보임
  - 부하 발생기 트래픽이 NAT를 지나 데이터 요금이 폭주함

## 3. 제약

| 항목 | 값 |
|---|---|
| 기간 | 1개월 (계속 켜 둠) |
| 예산 | $1,100 (현금인지 크레딧인지 확인 필요). 월 예산 알림 $800 |
| 리전 | 서울 `ap-northeast-2` |
| 인프라 인원 | 1명 (PM 겸임) |
| 코드 저장소 | `pretty-apple/MOATA` (공개). 배포는 `main` push에서만 |
| 로컬 기준 | docker-compose (api, realtime, worker-match, worker-predict, redis, postgres+PostGIS, osrm) |

## 4. 접근 방식

**실행 터**

| 방식 | 장점 | 단점 | 결과 |
|---|---|---|---|
| ECS Fargate | 운영할 게 거의 없음 | 노드 자동 확장·KEDA·클러스터 안 부하 발생기 같은 경험이 없음 | 이전판. 기록으로 남김 |
| **EKS + 관리형 노드 그룹 + Karpenter** | 표준 쿠버네티스, 노드가 부하 따라 1분 안에 늘고 줄어듦, Spot 사용 | 노드·애드온 버전을 챙겨야 함, 월 +$140 | **선택** |
| EKS Fargate | 노드 관리 없음 | DaemonSet 안 됨, 파드 기동 약 1분이라 몰릴 때 늦음, Spot 없음 | 탈락 |

**데이터 저장소 크기**: 평소에는 작게 두고 부하 테스트 날만 크게 바꾼다(`load_profile` 변수, §5.5). 한 달 내내 크게 두면 월 약 +$250.

**코드화**: 전부 Terraform + 매니페스트(kustomize). 끝나면 정해진 순서(§5.13)로 지운다.

## 5. 설계

### 5.1 계정과 공통 규칙

- 루트 계정은 쓰지 않는다. 사람은 IAM Identity Center 사용자(또는 MFA 걸린 IAM 사용자)로 들어온다.
- 이름 `nmm-<역할>`. 태그 `Project=nmm`, `Env=demo`, `ManagedBy=terraform` (Karpenter가 만든 노드에도 같은 태그).
- 예산 월 $800(크레딧을 빼기 전 금액), 알림 50/80/100%. 부하 테스트 주간에는 매일 Cost Explorer를 본다.

### 5.2 Terraform 구조와 상태 저장

상태는 S3 버킷 `nmm-tfstate-<계정ID>`(버전 관리, 퍼블릭 차단, `use_lockfile`). 버킷은 처음 한 번 CLI로 만든다.
층을 셋으로 나눈다. 클러스터가 있어야 쿠버네티스·Helm 공급자를 쓸 수 있어서, 클러스터 안 설치물은 별도 층으로 뺀다.

| 층 | 내용 | 지우는 시점 |
|---|---|---|
| `infra/base` | GitHub OIDC·배포 역할, ECR, Route 53·ACM, Budget | 프로젝트 완전 종료 |
| `infra/env` | VPC·NAT·엔드포인트, 보안 그룹, RDS, Redis, 비밀, **EKS 클러스터·시스템 노드 그룹**, ALB·대상 그룹·DNS·알람 | 종료 시 |
| `infra/platform` | 클러스터 안 공통 도구(Helm): AWS Load Balancer Controller, Karpenter와 NodePool·Spot 중단 알림 큐(SQS·EventBridge), External Secrets, metrics-server, KEDA, kube-prometheus-stack, k6-operator. 그리고 **앱이 쓰는 클러스터 객체**: 네임스페이스 `nmm`(ALB 준비 게이트 라벨 포함), TargetGroupBinding 2개, ExternalSecret, ScaledObject, ServiceMonitor | 종료 시 (env보다 먼저) |

- 앱 매니페스트(Deployment, Service, HPA, PDB)는 `k8s/`(kustomize)에 두고 CI가 배포한다. CRD 객체는 대상 그룹 ARN 같은 Terraform 값이 필요하고 배포 역할 권한으로는 만들 수 없어서 platform 층에 둔다.
- platform 층 첫 apply: CRD를 설치하는 Helm과 그 CRD를 쓰는 객체가 같은 apply에 있으면 plan이 실패한다. 객체는 `kubectl_manifest`(alekc/kubectl 공급자)로 만들어 plan 때 CRD를 요구하지 않게 한다.
- Terraform은 사람이 `plan`을 보고 `apply`한다.

### 5.3 네트워크

이전판과 같다: VPC `10.0.0.0/16`, AZ 2a·2c, 퍼블릭 `10.0.0.0/24`·`10.0.1.0/24`, 앱 `10.0.16.0/20`·`10.0.32.0/20`, 데이터 `10.0.100.0/24`·`10.0.101.0/24`, NAT 1개(2a), S3 게이트웨이 엔드포인트. 바뀌는 점:

- 파드는 VPC IP를 하나씩 받는다(VPC CNI). 앱 서브넷 `/20` 두 개(약 8,000 IP)면 파드 수천 개까지 된다.
- 서브넷 태그: 앱 서브넷 `karpenter.sh/discovery=nmm`, 퍼블릭 서브넷 `kubernetes.io/role/elb=1`.
- **부하 발생기 노드는 퍼블릭 서브넷**에 공인 IP로 띄운다. 프라이빗에 두면 ALB(공개 주소)로 가는 트래픽이 전부 NAT를 지나 GB당 요금이 붙는다. 이 노드에는 들어오는 규칙이 없는 전용 보안 그룹을 붙인다.
- ECR 인터페이스 엔드포인트는 여전히 만들지 않는다(이미지 층은 S3 엔드포인트로 받음).

### 5.4 보안 그룹

| 이름 | 들어오는 것 | 붙는 곳 |
|---|---|---|
| `nmm-sg-alb` | 443, 80 ← 인터넷 | ALB |
| `nmm-sg-node` | 8000, 8001 ← `nmm-sg-alb` / 모든 포트 ← `nmm-sg-node` 자신 / 53(TCP·UDP, CoreDNS)·9090(Prometheus 원격 쓰기) ← `nmm-sg-loadgen` | 시스템·앱 노드 (EKS 클러스터 보안 그룹도 함께 붙음) |
| `nmm-sg-loadgen` | **인터넷에서는 없음.** 6565(k6 시작 신호) ← `nmm-sg-node` / 모든 포트 ← 클러스터 보안 그룹(kubelet 10250 등 컨트롤 플레인) | 부하 발생기 노드 (클러스터 보안 그룹도 함께 붙음) |
| `nmm-sg-data` | 5432, 6379 ← `nmm-sg-node` | RDS, Redis |

- 파드는 노드 보안 그룹을 그대로 쓴다(파드별 보안 그룹은 쓰지 않음, 단순화).
- 이전판의 `nmm-sg-app`은 `nmm-sg-node`로 바뀐다.

### 5.5 데이터

이전판 규칙 그대로(비밀번호는 Terraform `random_password` → `nmm/db`, 특수문자 `-_`만, 삭제 대기 0일, 마지막 스냅샷 이름에 무작위 접미사, 스키마는 배포 전 마이그레이션 Job(Alembic, `k8s/migrate/`), Redis는 `rediss://`, 영속성 없음). 바뀌는 점은 크기다.

| `load_profile` | RDS | Redis | 쓰는 때 |
|---|---|---|---|
| `normal` (기본) | `db.t4g.micro` | `cache.t4g.micro` | 평소, 1~2단계 테스트 |
| `load` | `db.m7g.large` | `cache.r7g.large` | 3단계 이상 테스트 날 |

- t4g 계열은 CPU 크레딧을 다 쓰면 느려져서, 몇 시간 이어지는 부하 테스트 결과가 왜곡된다. 그래서 큰 테스트는 `load`로 바꾼다.
- 바꾸는 데 RDS·Redis 각각 10~20분, 그동안 끊긴다. 테스트 전날 바꾸고 끝나면 되돌린다.
- api 시작 시 스키마 실행은 파드 여러 개가 동시에 뜨면 부딪힐 수 있어 `pg_advisory_xact_lock`으로 한 번에 하나만 실행한다(§5.11).

### 5.6 실행 터 (EKS)

**클러스터**
- EKS `nmm`, 쿠버네티스는 **만드는 시점 EKS 최신 버전**(한 달 내내 표준 지원 안에 있어야 함. 연장 지원으로 넘어가면 컨트롤 플레인 요금이 시간당 $0.10 → $0.60, 월 $438), 컨트롤 플레인 엔드포인트는 퍼블릭+프라이빗(퍼블릭은 팀 IP로 제한하지 않음 — 팀 IP가 고정이 아님, 접근은 IAM으로 막음).
- 접근은 **EKS 접근 항목**. `aws-auth` ConfigMap은 쓰지 않는다.

| 누구 | 할 수 있는 것 | 방법 |
|---|---|---|
| 인프라 담당 | 전부 | `AmazonEKSClusterAdminPolicy` |
| 배포 역할 `nmm-github-deploy` | `nmm`에서 Deployment·Service·HPA·PDB 편집 | `AmazonEKSEditPolicy`, 네임스페이스 `nmm` |
| 팀원 4명 (IAM 역할 `nmm-team` 하나를 같이 맡음) | `nmm` 보기·로그, Grafana `port-forward` | `AmazonEKSViewPolicy`(`nmm`) + 쿠버네티스 그룹 `nmm-team`에 묶은 Role(포트 포워드) — Role은 platform 층 |

- 팀원은 앱을 클러스터에서 직접 바꾸지 못한다. 앱 변경은 `main` 배포로만.
- 팀원 AWS 로그인(IAM Identity Center 사용자 → `nmm-team` 역할)은 계정이 정해지면 인프라 담당이 만든다.
- 파드가 AWS를 부를 때는 **EKS Pod Identity**: External Secrets(`nmm/*` 읽기), Karpenter, LB 컨트롤러, EBS CSI, Grafana(CloudWatch 읽기), Alertmanager(SNS 발행).
- 애드온: VPC CNI, CoreDNS, kube-proxy, Pod Identity 에이전트, EBS CSI 드라이버(Prometheus 저장소용).

**노드**

| 묶음 | 만드는 것 | 종류 | 개수 | 올라가는 것 |
|---|---|---|---|---|
| 시스템 | 관리형 노드 그룹 (Terraform) | `m6i.large` 온디맨드 (t3는 CPU 크레딧이 떨어지면 느려짐) | 2 (AZ마다 1) | Karpenter, LB 컨트롤러, External Secrets, KEDA, metrics-server, Prometheus·Grafana |
| 앱 | Karpenter NodePool `app` | `c`·`m` 계열 x86, Spot 우선 + 온디맨드 대체 | 0~ (한도 vCPU 96) | api, realtime, 워커 |
| 부하 발생기 | Karpenter NodePool `loadgen` | `c` 계열 x86 Spot, 퍼블릭 서브넷 | 0~ (한도 vCPU 64) | k6 파드만 (taint로 격리) |

- 시스템 노드에는 `CriticalAddonsOnly` taint를 걸어 앱이 올라가지 않게 한다. platform 층의 모든 차트에 이 taint 허용(toleration)과 시스템 노드 선택을 넣는다.
- 앱·부하 발생기 NodePool은 통합 정책 `WhenEmptyOrUnderutilized`, `consolidateAfter` 10분. 테스트가 끝나 파드가 줄면 흩어진 파드를 모아 노드를 줄인다. 테스트 중에는 부하가 이어져 재배치가 거의 없고, k6 파드에는 `karpenter.sh/do-not-disrupt`를 붙여 테스트 도중 옮겨지지 않게 한다. 한도(vCPU)가 비용 상한이다.
- **새 계정의 EC2 vCPU 할당량(온디맨드·Spot)은 이 합계보다 낮을 수 있다.** 계정이 정해지면 바로 상향 신청한다(며칠 걸림).
- x86만 쓴다. GitHub 빌드가 x86이고, 다중 아키텍처 빌드는 이번 범위 밖이다.

**앱 워크로드** (`k8s/`, 네임스페이스 `nmm`, 이미지 하나·명령만 다름)

| 이름 | 종류 | 처음 개수 | 확장 | 비고 |
|---|---|---|---|---|
| `api` | Deployment | 2 | HPA: CPU 60%, 2~40 | `/api/health` 준비 검사 |
| `realtime` | Deployment | 2 | HPA: CPU 60%, 2~40 | 종료 유예 60초(WebSocket이 다른 파드로 옮겨갈 시간) |
| `worker-predict` | Deployment | 1 | 없음 | |
| `worker-match` | Deployment | 1 | KEDA (Prometheus 지표 `nmm_pool_waiting`), 1~1 지금은 고정 | 지역 분할이 생기면 최대값을 올린다. 배포 전략 `Recreate`(동시에 2개 금지) |
| `worker-outbox` | Deployment | 1 | 없음 | DB `outbox` 표의 이벤트를 Redis로 보낸다. 순서를 지키려고 1대만, `Recreate` |
| `worker-payments` | Deployment | 1 | 없음 | 끝난 운행을 정산하고 환불·카드 변경·재확인을 처리한다. 1대만, `Recreate` |

- 모든 파드: 요청량(requests) 필수(HPA·Karpenter 계산 근거), PodDisruptionBudget(api·realtime 최소 1), `topologySpreadConstraints`로 AZ에 고르게.
- uvicorn 접근 로그는 끈다(부하 때 로그가 CPU를 먹음). 오류만 남긴다.

**ALB와 연결**
- ALB·리스너·대상 그룹·DNS·알람은 **Terraform이 만든다**(이전판과 같음). 파드를 대상 그룹에 붙이는 건 LB 컨트롤러의 `TargetGroupBinding`(platform 층, env 출력에서 대상 그룹 ARN을 읽음)이 한다. CI와 공개 저장소에는 ARN이 나오지 않는다. 그래서 컨트롤러가 ALB를 몰래 만들지 않고, `terraform destroy`로 다 지워진다.
- 대상 그룹: `nmm-tg-api`(8000, `/api/health`), `nmm-tg-realtime`(8001, `/ws-health`), 둘 다 대상 유형 `ip`.

| 경로 | 대상 |
|---|---|
| `/ws*`, `/api/v1/customer/stream`, `/api/v1/driver/stream` (`/api/*`보다 먼저) | `nmm-tg-realtime` |
| `/api/*`, `/webhooks/*`, `/admin*` | `nmm-tg-api` |
| 그 외 | 404 |

- 유휴 시간 300초, 80 → 443.
- 큰 테스트(4단계 이상) 전에는 **ALB 용량 예약(LCU 예약)** 을 테스트 시간에만 건다. 갑자기 몰리면 ALB가 늘어나는 동안 503이 날 수 있다. 요금이 붙으므로 테스트 뒤 해제한다.

**도메인·인증서**: 이전판과 같다(`api.<도메인>` → ALB, ACM DNS 검증, Route 53에서 샀으면 기존 영역을 읽음). 추가로 `grafana.<도메인>`은 만들지 않는다 — Grafana는 `kubectl port-forward`로 본다(공개하지 않음).

### 5.7 비밀

- 원본은 Secrets Manager(`nmm/db`, 나중에 카카오 REST 키 등). **External Secrets Operator**가 읽어 쿠버네티스 Secret `nmm-db`로 만든다. 매니페스트·git에는 비밀값이 없다.
- External Secrets는 Pod Identity로 `nmm/*` 비밀만 읽는다.
- 비밀이 바뀌면 1시간 안에 Secret이 갱신된다. 파드는 재시작해야 새 값을 읽는다(비밀번호를 자동 교체하지 않으므로 문제없음).

### 5.8 배포 길 — CI/CD는 다른 팀원이 맡는다

GitHub Actions 워크플로는 **CI/CD 담당이 쓴다.** 인프라는 그 사람이 쓸 값·권한·규칙을 만들고 `docs/cicd-handoff.md` 한 장으로 넘긴다. 이전판의 `.github/workflows/deploy.yml`(ECS용)은 지운다.

**인프라가 넘기는 것**

| 항목 | 값 | 어디서 |
|---|---|---|
| 리전 | `ap-northeast-2` | 고정 |
| 배포 역할 | `nmm-github-deploy`의 ARN (GitHub OIDC, `pretty-apple/MOATA`의 `main`만) | `terraform -chdir=infra/base output deploy_role_arn` |
| ECR 저장소 | `nmm-services` (주소는 `amazon-ecr-login`이 돌려주는 레지스트리 + 이름) | 고정 |
| EKS 클러스터 | `nmm` | 고정 |
| 네임스페이스 | `nmm` | 고정 |
| 배포 대상 | Deployment `api`, `realtime`, `worker-predict`, `worker-match`, `worker-outbox`, `worker-payments` (컨테이너 이름 `app`) | `k8s/` |
| 이미지 자리표시자 | kustomize 이미지 이름 `nmm-services` → CI가 실제 주소:커밋 해시로 바꿈 | `k8s/kustomization.yaml` |
| 확인 주소 | `https://api.<도메인>/api/health` → `{"ok":true}` | |

**배포 역할이 할 수 있는 것**: ECR `nmm-services`에 push, `eks:DescribeCluster`(클러스터 `nmm`), 클러스터 안에서는 네임스페이스 `nmm`의 Deployment·Service·HPA·PDB·ConfigMap 편집(`AmazonEKSEditPolicy`). 네임스페이스·CRD 객체·다른 네임스페이스는 못 건드린다(그건 platform 층). `nmm`의 Secret은 edit 역할상 가능하지만 건드리지 않는 규칙으로 둔다.

**CI가 지킬 규칙**
- 이미지는 `--platform linux/amd64`로 빌드한다(노드가 x86). 태그는 커밋 해시.
- `kustomize edit set image nmm-services=<레지스트리>/nmm-services:<해시>` → `kubectl apply -k k8s/` → 네 Deployment `rollout status`.
- `k8s/`의 이미지 외 내용(요청량, 개수, 노드 배치)은 인프라와 합의 없이 바꾸지 않는다.
- `main` 말고 다른 브랜치나 PR에서 AWS를 써야 하면 인프라에 요청한다(OIDC 신뢰 조건을 바꿔야 함).
- 공개 저장소다: 계정 ID·ARN은 워크플로에 적지 않고 저장소 변수로 둔다.

### 5.9 관측

- **kube-prometheus-stack**(Prometheus + Grafana + Alertmanager)을 시스템 노드에. Prometheus 보관 7일, EBS gp3 50GB.
- 앱은 `/metrics`(Prometheus 형식)를 연다. 최소 지표:
  - api: 요청 수·지연(엔드포인트별), 오류 수
  - realtime: 현재 WebSocket 연결 수, 보낸 이벤트 수
  - worker-match: 한 번 도는 시간, 만든 조 수, **대기 인원 `nmm_pool_waiting`**
  - Redis·RDS: CloudWatch 지표를 Grafana의 CloudWatch 데이터 소스로 같이 본다
- 대시보드 하나 "부하 테스트": 초당 요청, p50/p95/p99, 오류율, WebSocket 연결 수, 파드 수, 노드 수(종류별), Redis CPU·명령 수, RDS CPU·연결 수, 대기 인원.
- k6 결과도 Prometheus로 보내(원격 쓰기) 같은 대시보드에 겹쳐 본다.
- 알람: 이전판 2개(ALB 5xx, 정상 대상 0) + Alertmanager 규칙 "부하 발생기 노드가 2시간 넘게 남음"(부하 테스트 뒤 줄지 않은 경우. 앱 노드는 평소에도 있어 기준이 못 된다). Alertmanager는 기존 SNS 주제 `nmm-alerts`로 보낸다(메일 서버 설정 불필요).
- Prometheus 부담을 줄이려고 k6는 요청별 태그를 줄여(시나리오·상태 코드만) 보낸다. Prometheus 보관은 7일, 메모리 상한을 둔다.

### 5.10 부하 테스트 도구

- **k6 + k6-operator**. `TestRun` 하나에 `parallelism: N`을 주면 부하 발생기 파드 N개가 `loadgen` 노드에 퍼져 같이 쏜다.
- 스크립트는 `loadtest/` 폴더(JavaScript). 기존 `services/tools/loadtest.py`는 로컬·소규모용으로 남긴다.
- 시나리오 세 가지:
  1. **승객 몰림**: 합승 신청 → WebSocket으로 제안 받기 → 확정 (기존 loadtest.py와 같은 흐름)
  2. **기사 위치**: 기사 N명이 3초마다 위치 전송 (기사 API가 생기면 활성화, 그전엔 자리만)
  3. **연결 유지**: WebSocket만 대량으로 열고 유지 (연결 한도 측정)
- 부하 발생기 파드에서 나가는 트래픽은 노드의 공인 IP 하나로 나간다. 그래서 **연결 수의 한계는 파드 수가 아니라 노드 수**다(노드 IP 하나 × ALB 주소 하나당 약 2.8만 연결, 리눅스 기본 포트 범위). 포트 범위는 파드마다 따로라 TestRun의 sysctl로 넓히고, 러너를 노드마다 하나씩 퍼뜨려 큰 단계는 노드 수를 늘린다.
- k6는 WebSocket 연결 하나를 가상 사용자 하나로 연다. 연결당 메모리가 수백 KB~1MB라, 연결 수가 곧 부하 발생기 메모리다.
- k6 `TestRun`은 네임스페이스 `loadtest`에 만든다(인프라 담당만 실행, §5.6).
- 실행: `kubectl apply -n loadtest -f loadtest/run-<단계>.yaml` → Grafana에서 보기 → 끝나면 `TestRun` 삭제 → 노드는 통합으로 자동 축소.

### 5.11 바닥에 맞추려고 앱 코드에서 바꿀 것

이미 한 것(이전판): `/api` 경로, `/ws-health`, `DB_*` 조립·URL 인코딩, `rediss://`, 시작 시 스키마.
이번에 추가:

| 바꿀 것 | 이유 |
|---|---|
| `/metrics` (prometheus-client) — api, realtime, worker-match | 관측·KEDA (§5.9) |
| 스키마 실행 앞에 `pg_advisory_xact_lock` | 파드 여러 개 동시 시작 (§5.5) |
| uvicorn `--no-access-log` | 부하 때 로그 비용 |
| SIGTERM 시 WebSocket을 닫는 처리 | 파드 교체 때 앱이 다시 붙게 |

이번 범위 밖(앱 담당, 대형 단계 통과에 필요): Redis 키 지역 분할, 매칭 워커 지역 분할, realtime 대상 지정 전송.

### 5.12 부하 단계와 비용

| 단계 | 부하 | `load_profile` | 예상 노드 | 1회 비용(대략) |
|---|---|---|---|---|
| 1 | 10분 5만 명 신청 (시나리오) | normal | 앱 2~3, 발생기 1~2 | $1 미만 |
| 2 | 1단계 × 5 | normal | 앱 4~6, 발생기 3 | 약 $2 |
| 3 | 동시 WebSocket 5만 + 신청 초당 500 | load | 앱 8, 발생기 5 | 약 $5 |
| 4 | 동시 WebSocket 10만 + 기사 위치 초당 1만 | load + ALB 예약 | 앱 12, 발생기 6 | 약 $10 |
| 5 | 동시 WebSocket 20만 + 기사 위치 초당 3만 | load + ALB 예약 | 앱 16, 발생기 10 (한도 안) | 약 $15 |

50만(이전 5단계)은 부하 발생기 메모리 수백 GB와 큰 vCPU 할당량이 필요해 이번 범위에서 뺐다. 20만을 통과하면 r 계열·한도 상향(1회 약 $60~100)을 다시 정한다.

**월 비용 (추정, 계산기로 확인 필요)**

| 항목 | 월 |
|---|---|
| EKS 컨트롤 플레인 | 약 $73 |
| 시스템 노드 `m6i.large` × 2 | 약 $175 |
| NAT + 공인 IP | 약 $50 |
| ALB | 약 $20 |
| RDS·Redis (normal) | 약 $40 |
| EBS(Prometheus), ECR, 비밀, Route 53 | 약 $10 |
| 평소 앱 노드 (Spot 1~2대) | 약 $30 |
| **켜 두기만 해도** | **약 $400** |
| `load` 프로필 (테스트 날 10일 × 24시간 가정) | +약 $110 |
| 부하 테스트 실행 (단계별 여러 번) | +약 $150~250 |
| **한 달 합계** | **약 $680~780** ($1,100 안) |

### 5.13 끝낼 때 (순서가 중요)

1. 부하 테스트 `TestRun` 모두 삭제, 앱 매니페스트 삭제(`kubectl delete -k k8s/`) → Karpenter가 노드를 지울 때까지 대기(`kubectl get nodes`에 시스템 2대만)
2. Prometheus 저장소(PVC) 삭제 → EBS 볼륨이 사라졌는지 확인
3. `infra/platform` destroy. 이 층 안에서도 NodePool·EC2NodeClass가 Karpenter Helm 릴리스보다 **먼저** 지워지게 의존 관계를 건다. 거꾸로면 Karpenter가 만든 EC2·인스턴스 프로파일·시작 템플릿이 남고 삭제가 finalizer에서 멈춘다.
4. `infra/env` destroy → 다음 날 Cost Explorer → 마지막에 `infra/base`
5. 남은 것 확인: EC2(태그 `karpenter.sh/nodepool`), EBS, 로드밸런서, 상태 버킷·RDS 스냅샷(손으로)

1번을 건너뛰면 Karpenter가 만든 EC2가 Terraform 밖에 남아 VPC 삭제가 실패하고 요금이 계속 나간다.

## 6. 만드는 순서

0. 계정이 정해지면 바로 EC2 vCPU 할당량(온디맨드·Spot) 상향 신청
1. 상태 버킷 → `infra/base` (이전판 그대로)
2. `infra/env`: 네트워크·데이터(이전판) + EKS 클러스터·시스템 노드 그룹 + ALB·대상 그룹 2개·DNS·알람
3. `infra/platform`: LB 컨트롤러 → External Secrets → Karpenter와 NodePool → metrics-server·KEDA → kube-prometheus-stack → k6-operator
4. 앱 코드 추가분(§5.11) → `k8s/` 매니페스트 → 첫 배포는 인프라 담당이 손으로(§5.8과 같은 명령) → `docs/cicd-handoff.md`를 CI/CD 담당에게
5. **확인**: `https://api.<도메인>/api/health`가 `{"ok": true}`, `wss://api.<도메인>/ws` 연결, Grafana 대시보드에 숫자가 보임
6. 1단계 부하 테스트를 클러스터 안에서 돌려 기존 노트북 결과와 비교, 끝나고 노드가 시스템 2대로 돌아오는지 확인

## 7. 만드는 사람에게 맡기는 것

- Terraform 모듈 사용 여부(`terraform-aws-modules/eks`·`vpc`를 써도 됨, 네트워크는 이미 직접 쓴 것을 유지)
- Helm 차트·애드온의 정확한 버전(설치 시점 최신 안정판, 버전은 고정해서 적음)
- HPA·KEDA 기준값, NodePool 인스턴스 종류 목록, 알람 기준값
- 대시보드 배치

## 8. 아직 정하지 않은 것

기술 스택 결정 (2026-12-22): ① React Native(Expo 개발용 빌드) ② React + Vite, 같은 레포 `web/`, api가 `/admin`으로 서빙 ③ FastAPI ④ FastAPI WebSocket ⑦ Redis Streams ⑧ PostGIS + SQL 직접 + Alembic ⑨ 지도·장소 검색은 카카오, 길찾기·길안내는 직접 구현 ⑩ Expo 푸시 ⑪ 카카오 로그인 + 자체 JWT.
비밀값은 Secrets Manager `nmm/app`(JWT 서명 키는 Terraform이 만들고, 외부 API 키는 콘솔에서 칸을 추가함) → ExternalSecret `nmm-app`(모든 칸을 대문자 이름으로). 카카오 앱 ID는 platform 변수 `kakao_app_id`. 로그인·푸시·Streams·장소 검색 코드는 아직 없다(개발 단계에서 만든다). 부하 테스트(k6)는 로그인이 생기면 토큰을 받는 단계를 더해야 한다.

- [ ] ⑤ 매칭 알고리즘, ⑥ 수요 예측 방식, ⑨ 길찾기 엔진(OSRM·Valhalla)

- [ ] AWS 계정: 누구 계정인지, $1,100이 현금인지 크레딧인지 (크레딧이면 EKS·Spot이 포함되는지)
- [x] 이전 ECS판은 AWS에 apply된 적 없음 → `ecs.tf`를 그냥 EKS로 바꾼다
- [ ] 도메인 이름
- [x] 코드 저장소: `pretty-apple/MOATA`
- [ ] 백오피스 `/admin` 접근을 IP로 막을지
- [ ] 4·5단계에 필요한 앱 쪽 확장 작업(지역 분할 등)을 언제 누가 할지 — 없으면 3단계 근처에서 무너지는 것을 확인하는 데서 끝남
