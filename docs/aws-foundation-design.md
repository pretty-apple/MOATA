# AWS 바닥층 설계 — 같이타 (택시 동승·분산 배차)

작성 2026-12-21 · 상태: 초안 (승인 전) · 범위: 계정, 네트워크, 데이터, 실행 터, 배포 길

## 1. 왜 만드나

목업(승객 앱, 기사 앱, 운영자 백오피스)과 v3 아키텍처를 AWS에서 돌릴 **공통 토대**를 깐다.
바닥층은 서비스 개수나 매칭 알고리즘과 상관없이 같으므로, 아키텍처가 다 확정되기 전에 먼저 깔고
그 위에 서비스(api, realtime, 워커…)를 하나씩 얹는다.

## 2. 목표 · 비목표 · 반목표

- **목표**
  - 한 달 동안 팀이 언제든 붙을 수 있는 데모 환경 하나
  - 앱 → ALB → api → Redis/RDS가 HTTPS로 이어지는 걸어 다니는 뼈대
  - `main`에 올리면 자동 배포
  - 부하 테스트(10분 5만 명)를 이 환경에서 돌릴 수 있음
- **비목표**
  - 고가용성(Multi-AZ RDS, NAT 2개, Aurora)
  - 개발/운영 환경 분리
  - 쿠버네티스
  - 결제·알림·AI 전화 같은 위층 기능 (이 문서 밖, 바닥 위에 나중에 얹음)
- **반목표** (동작은 해도 이러면 실패)
  - 콘솔에서 손으로 만든 자원이 남아 **지울 수 없거나 다시 만들 수 없음**
  - 프로젝트가 끝났는데 요금이 계속 나감
  - 비밀번호, 키가 git이나 로그에 노출됨
  - DB나 Redis가 인터넷에서 보임

## 3. 제약

| 항목 | 값 |
|---|---|
| 기간 | 1개월 |
| 예산 | $1,100 (현금인지 크레딧인지 확인 필요, 크레딧이면 만료일·제외 항목 확인) |
| 리전 | 서울 `ap-northeast-2` |
| 인프라 인원 | 1명 (PM 겸임) |
| 이미 해 본 것 | `nmm-skeleton`: ECR, ECS Express, GitHub OIDC 배포 역할, 로그 7일, S3 게이트웨이 엔드포인트, Budget |
| 로컬 기준 코드 | `nmm-platform/` (docker-compose: api, realtime, worker-match, worker-predict, redis, postgres+PostGIS, osrm) |

## 4. 접근 방식

| 방식 | 장점 | 단점 | 결과 |
|---|---|---|---|
| A. 한 달 계속 켜 두기 | 팀이 언제든 붙음, 운영 감각을 익힘 | 쉬는 시간에도 요금 (월 약 $180~300) | **선택** |
| B. 테스트·데모 때만 만들고 지우기 | 가장 쌈 | 매번 10~20분 기다림, 팀원이 혼자 못 붙음 | 탈락 (예산이 충분) |

A를 고르되 **Terraform으로 전부 코드화**한다. 프로젝트가 끝나면 `terraform destroy` 한 줄로 지울 수 있어야 한다(반목표 1, 2).

## 5. 설계

### 5.1 계정과 공통 규칙

- **루트 계정은 쓰지 않는다.** MFA를 걸고 금고에 넣는다. 사람은 IAM Identity Center 사용자(또는 MFA 걸린 IAM 사용자)로 들어온다.
- **이름**: `nmm-<역할>` (예: `nmm-vpc`, `nmm-api`)
- **태그**: 모든 자원에 `Project=nmm`, `Env=demo`, `ManagedBy=terraform`. 비용을 태그로 본다.
- **예산**: 월 $400. 알림은 50%, 80%, 100%에서 메일로. 알림은 브레이크가 아니다.
- **비용 확인**: 매주 한 번 Cost Explorer를 본다.

### 5.2 Terraform 구조와 상태 저장

- Terraform 상태 파일은 **S3 버킷**(`nmm-tfstate-<계정ID>`, 버전 관리 켬, 퍼블릭 차단)에 둔다. 잠금은 S3 잠금 파일(`use_lockfile`, Terraform 1.10 이상)을 쓴다.
- 층을 둘로 나눠 각각 따로 `apply`/`destroy`한다.

| 층 | 내용 | 지우는 시점 |
|---|---|---|
| `infra/base` (항상 두는 층) | 상태 버킷, GitHub OIDC 공급자와 배포 역할, ECR, Route 53 호스팅 영역과 ACM 인증서, Budget | 프로젝트가 완전히 끝날 때 |
| `infra/env` (켜고 끄는 층) | VPC, NAT, ALB, RDS, Redis, ECS 클러스터와 서비스, 로그 그룹, Secrets | 쉬는 기간·종료 시 |

- 상태 버킷은 Terraform이 자기 자신을 담을 수 없으므로 **처음 한 번만 손(CLI)으로 만든다**. 명령은 `infra/README.md`에 남긴다.
- **Terraform은 사람(인프라 담당)이 `plan`을 보고 `apply`한다.** CI는 앱 배포만 한다.

### 5.3 네트워크

가용 영역 2개 (`ap-northeast-2a`, `ap-northeast-2c`).

| 서브넷 | AZ a | AZ c | 들어가는 것 | 인터넷 경로 |
|---|---|---|---|---|
| 퍼블릭 | `10.0.0.0/24` | `10.0.1.0/24` | ALB, NAT | 인터넷 게이트웨이 |
| 앱 (프라이빗) | `10.0.16.0/20` | `10.0.32.0/20` | ECS 작업 | NAT (a에 1개) |
| 데이터 (프라이빗) | `10.0.100.0/24` | `10.0.101.0/24` | RDS, Redis | 없음 |

- VPC는 `10.0.0.0/16`.
- 앱 서브넷을 `/20`(IP 4,091개)으로 넉넉히 잡는다. Fargate는 작업마다 IP를 하나 쓰므로, 부하 테스트 때 작업이 늘어나도 부족하지 않다.
- **NAT는 AZ a에 1개만** 둔다. AZ a가 죽으면 AZ c의 작업도 외부(Supabase, 카카오 등)로 못 나간다. 한 달 데모라 받아들인다.
- **S3 게이트웨이 엔드포인트**(무료)를 앱 라우팅 테이블에 붙인다. 모델과 이미지 레이어를 받을 때 NAT 요금을 아낀다.
- ECR, CloudWatch용 인터페이스 엔드포인트는 **만들지 않는다**. 엔드포인트마다 시간당 요금이 나오는데, 데모 트래픽에서는 NAT보다 비싸다.

### 5.4 보안 그룹

| 이름 | 들어오는 것 | 붙는 곳 |
|---|---|---|
| `nmm-sg-alb` | 443, 80 ← 인터넷 (80은 443으로 돌려보냄) | ALB |
| `nmm-sg-app` | 8000(api), 8001(realtime) ← `nmm-sg-alb` / 5000(OSRM) ← `nmm-sg-app` 자신 | 모든 ECS 작업 |
| `nmm-sg-data` | 5432, 6379 ← `nmm-sg-app` | RDS, Redis |

나가는 방향은 모두 허용한다(기본값). 워커는 들어오는 연결이 없지만 같은 `nmm-sg-app`을 써서 단순하게 간다.

### 5.5 데이터

**RDS PostgreSQL**
- PostgreSQL 16, `db.t4g.micro`, 저장소 20GB gp3, 단일 AZ, 데이터 서브넷
- 자동 백업 7일. 지울 때 마지막 스냅샷을 남긴다(`skip_final_snapshot = false`).
- 마스터 비밀번호는 Terraform `random_password`로 만들어 Secrets Manager 비밀 `nmm/db`(`{"username","password"}`)에 넣고 RDS에 준다. 사람이 비밀번호를 보거나 적지 않는다.
  - RDS 자체 관리(`manage_master_user_password`)는 쓰지 않는다. 기본으로 비밀번호를 주기적으로 바꾸는데, ECS는 작업이 시작될 때만 비밀을 읽으므로 이미 떠 있는 작업이 바뀐 뒤 새 연결을 못 맺는다.
  - 대가: 비밀번호가 Terraform 상태 파일에도 들어간다. 상태 버킷은 암호화하고 퍼블릭 접근을 막는다.
- PostGIS는 첫 마이그레이션에서 `create extension postgis`로 켠다(로컬 `db/init.sql`과 같은 내용).
- 퍼블릭 접근은 끈다.

**ElastiCache Redis**
- Redis 7, `cache.t4g.micro`, 노드 1개, 데이터 서브넷
- 전송 중 암호화를 켠다. 앱은 `rediss://`로 붙는다.
- 영속성은 없다. 재시작하면 대기 풀이 사라지는 걸 받아들인다. 확정은 RDS에 있다.

### 5.6 실행 터

**ECR**
- 저장소 `nmm-services` 1개. api, realtime, 워커가 같은 이미지를 쓰고 명령만 다르다.
- 태그는 git 커밋 해시. 최근 10개만 남기는 수명 주기 규칙을 건다.

**ECS**
- 클러스터 `nmm`, Fargate 전용. Container Insights는 끈다(비용).
- 실행 역할(`nmm-ecs-exec`) 하나를 모든 서비스가 같이 쓴다. ECR에서 받기, 로그 쓰기, 필요한 비밀 읽기만 허용한다.
- 작업 역할은 서비스별로 둔다. 지금은 권한 없음. 예측 워커만 나중에 S3 모델 읽기를 받는다.
- 로그 그룹 `/nmm/<서비스>`, 보관 7일.
- **이 바닥층에서 띄우는 서비스는 `api` 하나**(0.25 vCPU, 0.5GB, 작업 1개). 나머지는 바닥 확인 뒤 위층에서 얹는다.

**ALB**
- 퍼블릭 서브넷 2개, 대상 유형 `ip`(Fargate)
- 리스너: 443(HTTPS, ACM 인증서), 80 → 443 리다이렉트
- **유휴 시간 제한 300초**(기본 60초). WebSocket이 끊기지 않게 하려는 것이다. 앱은 30초마다 ping을 보낸다.

| 경로 | 대상 | 헬스체크 |
|---|---|---|
| `/ws*` | `nmm-tg-realtime` (8001) | `/ws-health` |
| `/api/*`, `/webhooks/*`, `/admin*` | `nmm-tg-api` (8000) | `/api/health` |
| 그 외 | 404 고정 응답 | — |

- **ALB는 경로 앞부분을 떼지 않는다.** `/api/requests`가 그대로 api에 간다. 그래서 api의 경로를 `/api`로 시작하게 바꿔야 한다(§5.11).
- realtime 대상 그룹은 위층에서 서비스와 함께 만든다. 바닥층에서는 규칙 자리만 정해 둔다.

**도메인과 인증서**
- 도메인 하나를 산다. **구매(결제)는 사람이 콘솔에서** 한다.
  - Route 53에서 사면 호스팅 영역이 저절로 하나 생긴다. Terraform에서 새로 만들지 말고 그 영역을 데이터 소스로 읽어 쓴다(`create_hosted_zone = false`). 새로 만들면 영역이 둘이 되고, 도메인이 가리키는 네임서버와 어긋나 인증서 검증이 멈춘다.
  - 외부 업체에서 사면 Terraform이 호스팅 영역을 만들고, 그 네임서버 4개를 업체 화면에 손으로 적는다.
- `api.<도메인>` → ALB (별칭 레코드)
- ACM 인증서는 DNS 검증으로 받는다.

### 5.7 비밀

- 지금 필요한 비밀은 RDS 마스터 비밀번호 하나이고, RDS가 관리한다.
- 나머지는 **기능이 생길 때 하나씩** 만든다: Supabase JWT 검증 정보, 카카오 REST 키, PG 키, FCM 키.
- 작업 정의에서 `secrets`로 환경 변수에 주입한다. `.env` 파일이나 이미지 안에 넣지 않는다.

### 5.8 배포 길

```
main에 push
  → GitHub Actions: 테스트(pytest)
  → OIDC로 nmm-github-deploy 역할 얻기 (main 브랜치만 허용)
  → 이미지 빌드, ECR에 push (태그 = 커밋 해시)
  → 작업 정의의 이미지 태그만 바꿔 새 버전 등록
  → ECS 서비스 갱신, 안정될 때까지 대기
```

- 배포 역할 권한: ECR push(`nmm-services`만), 작업 정의 등록, `nmm` 클러스터의 서비스 갱신, 실행·작업 역할 `PassRole`.
- **Terraform과 CI가 같은 서비스를 건드리는 충돌**을 막는다. Terraform의 `aws_ecs_service`에 `lifecycle { ignore_changes = [task_definition] }`를 건다. 안 걸면 다음 `terraform apply`가 CI가 배포한 이미지를 처음 버전으로 되돌린다.
  - 처음 이미지는 Terraform이 넣고(`nmm-services:bootstrap`), 그 뒤로는 CI만 바꾼다.
- 장기 액세스 키는 만들지 않는다.
- 롤링 배포의 기본값(최소 100%, 최대 200%)을 쓴다. **매칭 워커는 위층에서 최소 0%, 최대 100%로 둔다**(배포 중 2개가 되지 않게).

### 5.9 관측

- 알람 2개 (위층 서비스가 붙으면 추가)
  - ALB 5xx 응답이 5분 동안 10건 이상
  - ALB 대상 중 정상인 것이 0개
- 알림은 SNS → 인프라 담당 메일.

### 5.10 비용 (추정, 계산기로 확인 필요)

| 항목 | 월 |
|---|---|
| NAT 1개 + 공인 IP | 약 $50 |
| ALB | 약 $20 |
| RDS `db.t4g.micro` + 20GB | 약 $22 |
| Redis `cache.t4g.micro` | 약 $18 |
| Fargate (바닥: api 1개) | 약 $10 |
| 로그, ECR, 비밀, Route 53 | 약 $5 |
| 도메인 (1년) | 약 $15 (한 번) |
| **바닥층 합계** | **약 $140** |
| 위층 서비스 전부 + 부하 테스트 | +$100~160 |

### 5.11 바닥에 맞추려고 앱 코드에서 바꿀 것

| 바꿀 것 | 이유 |
|---|---|
| api 경로 전체에 `/api` 앞부분 (`/api/requests`, `/api/health` …) | ALB가 경로를 떼지 않음 (§5.6) |
| realtime에 `/ws-health` 추가 | ALB가 `/ws*`만 realtime으로 보냄 |
| DB 주소를 `DB_HOST`, `DB_USER`, `DB_PASSWORD`로 받아 조립 (`DATABASE_URL`이 있으면 그것 우선) | 비밀번호는 Secrets Manager에서 따로 주입됨 (§5.5) |
| Redis 주소 `rediss://` | 전송 중 암호화 (§5.5) |
| 시뮬레이터·부하 테스트의 주소를 `https://api.<도메인>/api`, `wss://api.<도메인>/ws`로 | 노트북에서 AWS로 붙을 때 |

로컬 compose도 같은 경로로 바꿔서, 로컬과 AWS의 주소 모양을 맞춘다.

### 5.12 끝낼 때

1. `infra/env`에서 `terraform destroy` (RDS 마지막 스냅샷이 남는다)
2. 다음 날 Cost Explorer에서 요금이 0에 가까운지 확인
3. 프로젝트가 완전히 끝나면 `infra/base`도 지운다. 상태 버킷과 RDS 스냅샷은 마지막에 손으로 지운다.

## 6. 만드는 순서

1. 상태 버킷 손으로 만들기
2. `infra/base`: OIDC, 배포 역할, ECR, 호스팅 영역, 인증서, Budget
3. `infra/env` 네트워크: VPC, 서브넷, NAT, 엔드포인트, 보안 그룹
4. `infra/env` 데이터: RDS, Redis
5. `infra/env` 실행 터: ECS 클러스터, ALB, api 서비스 1개
6. GitHub Actions 배포 연결
7. **확인**: 노트북에서 `https://api.<도메인>/api/health`가 `{"ok": true}` (api → Redis·RDS까지 확인하는 엔드포인트)
8. 확인: 노트북에서 시뮬레이터를 이 주소로 돌려 신청 → 확정 한 바퀴

## 7. 만드는 사람에게 맡기는 것

- Terraform 파일·모듈 나누는 방식 (공식 `terraform-aws-modules/vpc`를 써도 되고 직접 써도 됨)
- 정확한 Terraform·provider 버전 (provider 5.x 이상, Terraform 1.10 이상)
- 알람 기준값 조정

## 8. 아직 정하지 않은 것

- [ ] AWS 계정: 누구 계정인지, $1,100이 현금인지 크레딧인지
- [ ] 도메인 이름
- [x] 코드 저장소: `pretty-apple/MOATA` (공개). 배포는 `main` push에서만
- [ ] 백오피스 `/admin` 접근을 IP로 막을지 (팀 IP가 고정이 아니면 로그인·역할 검사로만 막음)
