# AWS 바닥층 실행 순서 (EKS · 부하 테스트판)

설계: [`docs/aws-foundation-design.md`](../docs/aws-foundation-design.md) · CI/CD 담당에게: [`docs/cicd-handoff.md`](../docs/cicd-handoff.md)

| 층 | 내용 | 끄는 때 |
|---|---|---|
| `base/` | 배포 역할(OIDC), 팀 역할, ECR, 기사 서류 버킷(S3), 도메인·인증서, 예산 | 프로젝트가 끝날 때 |
| `env/` | VPC, NAT, ALB·대상 그룹, RDS, Redis, EKS 클러스터·시스템 노드, 접근 항목, 알람 | 안 쓰는 기간 |
| `platform/` | 클러스터 안: LB 컨트롤러, Karpenter·NodePool, External Secrets, Prometheus·Grafana, KEDA, k6-operator, 앱용 클러스터 객체 | env보다 먼저 |

Terraform은 **인프라 담당이 노트북에서** 돌린다. 앱 배포는 CI/CD 담당의 GitHub Actions 몫이다.
명령은 PowerShell 기준이고 **모두 저장소 루트(MOATA)에서** 실행한다. `<계정ID>`, `<도메인>`은 실제 값으로 바꾼다.
필요한 도구: AWS CLI v2, Terraform ≥ 1.10, kubectl, Docker.

## 코드만 확인 (AWS 없이)

```powershell
foreach ($l in "base","env","platform") { terraform "-chdir=infra/$l" init -backend=false; terraform "-chdir=infra/$l" test }
python -m pytest -q k8s loadtest
```

가짜 AWS·가짜 클러스터로 값(CIDR, 포트, 이름, 권한 범위, 노드 배치)만 확인한다. 실제로 설치되는지는 아래 순서로 apply해야 안다.

## 처음 만들기

### 0. 계정 준비 (사람, 며칠 전에)

- 루트 계정에 MFA. 루트로는 작업하지 않는다. 사람용 사용자는 IAM Identity Center 또는 MFA 걸린 IAM 사용자
- `aws configure sso`(또는 `aws configure`) → `aws sts get-caller-identity`로 계정 ID와 내 `Arn` 확인 (env의 `admin_principal_arn`)
- **EC2 vCPU 할당량 상향 신청** (승인까지 며칠): Service Quotas → EC2 → "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances"와 "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests"를 각각 **200**으로. 새 계정 기본값은 부하 테스트 4·5단계에 모자란다
- Spot을 처음 쓰는 계정이면 Spot 서비스 연결 역할을 만든다(이미 있으면 오류가 나고 그대로 두면 된다):

```powershell
aws iam create-service-linked-role --aws-service-name spot.amazonaws.com
```

### 1. 상태 버킷 (손으로 한 번)

```powershell
$B = "nmm-tfstate-<계정ID>"
aws s3api create-bucket --bucket $B --region ap-northeast-2 --create-bucket-configuration LocationConstraint=ap-northeast-2
aws s3api put-bucket-versioning --bucket $B --versioning-configuration Status=Enabled
aws s3api put-public-access-block --bucket $B --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
```

암호화는 S3가 기본으로 켠다. 확인: `aws s3api get-bucket-versioning --bucket $B` → `"Status": "Enabled"`

### 2. 도메인 (사람)

- Route 53에서 사면 → `create_hosted_zone = false`
- 다른 업체에서 사면 → `create_hosted_zone = true`, 3단계 뒤에 네임서버를 업체에 입력

### 3. base

```powershell
Copy-Item infra/base/terraform.tfvars.example infra/base/terraform.tfvars   # 값 채우기
terraform -chdir=infra/base init -backend-config="bucket=$B" -backend-config="key=base/terraform.tfstate" -backend-config="region=ap-northeast-2" -backend-config="use_lockfile=true"
terraform -chdir=infra/base plan
terraform -chdir=infra/base apply
```

다른 업체 도메인이면 `terraform -chdir=infra/base output name_servers`의 4개를 업체에 넣는다. 인증서 검증이 그때까지 기다린다.

### 4. env (EKS 클러스터)

쿠버네티스 버전은 **한 달 내내 표준 지원인 최신 버전**으로 고른다. 연장 지원으로 넘어가면 클러스터 요금이 시간당 $0.10 → $0.60이다.

```powershell
aws eks describe-cluster-versions --region ap-northeast-2 --query "clusterVersions[?versionStatus=='STANDARD_SUPPORT'].[clusterVersion,endOfStandardSupportDate]" --output table
Copy-Item infra/env/terraform.tfvars.example infra/env/terraform.tfvars   # state_bucket, alert_email, kubernetes_version, admin_principal_arn
terraform -chdir=infra/env init -backend-config="bucket=$B" -backend-config="key=env/terraform.tfstate" -backend-config="region=ap-northeast-2" -backend-config="use_lockfile=true"
terraform -chdir=infra/env plan
terraform -chdir=infra/env apply   # EKS·RDS 때문에 15~20분
aws eks update-kubeconfig --name nmm --region ap-northeast-2
kubectl get nodes                  # 시스템 노드 2대 Ready
```

- `admin_principal_arn`은 apply하는 바로 그 사람의 Arn이어야 한다(클러스터를 만든 사람에게 자동으로 관리자를 주지 않는다)
  - IAM 사용자면 `get-caller-identity`의 `arn:aws:iam::…:user/…` 그대로
  - IAM Identity Center(SSO)면 `get-caller-identity`가 주는 `assumed-role/…` 말고 **역할 ARN**을 넣는다: `aws iam list-roles --path-prefix /aws-reserved/sso.amazonaws.com/ --query "Roles[].Arn"`. 권한 세트를 다시 할당하면 역할 이름 끝이 바뀌므로 그때는 env를 다시 apply
- 알람 메일(SNS)은 받은 메일의 **Confirm subscription**을 눌러야 온다

### 5. platform (클러스터 안 도구)

```powershell
Copy-Item infra/platform/terraform.tfvars.example infra/platform/terraform.tfvars   # state_bucket
terraform -chdir=infra/platform init -backend-config="bucket=$B" -backend-config="key=platform/terraform.tfstate" -backend-config="region=ap-northeast-2" -backend-config="use_lockfile=true"
terraform -chdir=infra/platform apply   # 10분 안팎
kubectl get pods -A                     # 모두 Running
kubectl get nodepools,ec2nodeclasses    # app, loadgen
```

외부 API 키는 Terraform에 넣지 않는다. Secrets Manager 콘솔에서 `nmm/app`에 로컬 `.env`와 같은 이름(`KAKAO_REST_API_KEY`, `TMAP_APP_KEY` 등)으로 칸을 추가하고 값을 넣는다(`jwt_secret`은 그대로 둔다). 칸 이름은 대문자로 바뀌어 서버에 들어가므로, 대소문자만 다른 같은 이름을 두 개 만들지 않는다. 1시간 안에 Secret `nmm-app`에 들어오면 `kubectl -n nmm rollout restart deployment/api deployment/realtime`. 휴대폰 푸시 키 `fcm_service_account`(Firebase 서비스 계정 JSON 전체)를 넣었으면 `deployment/worker-outbox`를 다시 시작한다. 비밀이 아닌 `OSRM_HOST`는 `infra/platform/terraform.tfvars`의 `osrm_host`(기본값은 공개 데모 서버). 카카오 앱 ID는 `infra/platform/terraform.tfvars`의 `kakao_app_id`. AI 음성 모델은 `infra/platform/voice.tf`에서 정하고, 권한과 `VOICE_MODEL_ID`가 같이 바뀐다. 음성 코드를 `main`에 합치기 **전에** platform을 apply한다. 배포가 먼저 끝났으면 apply한 뒤 `kubectl -n nmm rollout restart deployment/api`를 해야 한다(그 전까지 AI 전화 요청은 모두 실패로 끝난다).

처음 apply에서 "no matches for kind ..."(CRD가 아직 등록 안 됨)로 실패하면 **한 번 더 apply** 한다. Helm이 CRD를 설치한 뒤 API 서버가 알아보기까지 몇 초 걸릴 때가 있다.

### 6. 첫 배포 (인프라 담당이 손으로 한 번)

```powershell
$ECR = terraform -chdir=infra/base output -raw ecr_repository_url
$IMG = "${ECR}:$(git rev-parse --short HEAD)"
aws ecr get-login-password --region ap-northeast-2 | docker login --username AWS --password-stdin $ECR.Split("/")[0]
docker build --platform linux/amd64 -t $IMG -f services/Dockerfile .
docker push $IMG
# DB 표를 먼저 만든다. 실패하면 앱을 올리지 않는다 (로그: kubectl -n nmm logs job/migrate)
kubectl -n nmm delete job migrate --ignore-not-found
(kubectl kustomize k8s/migrate) -replace "image: nmm-services$", "image: $IMG" | kubectl apply -f -
kubectl -n nmm wait --for=condition=complete job/migrate --timeout=5m
kubectl apply -k k8s/
foreach ($d in "api","realtime","worker-predict","worker-match","worker-outbox","worker-payments","worker-dispatch") { kubectl -n nmm set image deployment/$d "*=$IMG" }
foreach ($d in "api","realtime","worker-predict","worker-match","worker-outbox","worker-payments","worker-dispatch") { kubectl -n nmm rollout status deployment/$d --timeout=5m }
```

- Windows에서 `docker login`이 `The stub received bad data`로 실패하면 토큰이 Windows 자격 증명 저장소에 안 들어가는 것이다. 빈 `DOCKER_CONFIG` 폴더의 `config.json`에 `auths`를 직접 적어 push하고, 끝나면 그 파일을 지운다
- 배포 직후 `worker-match` ScaledObject가 잠시 `READY=False`인 것은 정상이다 (앱보다 먼저 만들어져서, KEDA가 몇 분 안에 다시 확인한다)

이후 배포는 CI/CD 담당이 한다. 넘길 값: `terraform -chdir=infra/base output -raw deploy_role_arn`과 도메인 → [`docs/cicd-handoff.md`](../docs/cicd-handoff.md)

### 7. 확인

```powershell
curl.exe https://api.<도메인>/api/health          # {"ok":true}
$env:API_URL="https://api.<도메인>/api"; $env:WS_URL="wss://api.<도메인>/ws"; python services/tools/simulator.py   # 한 바퀴 통과
kubectl -n monitoring get secret kube-prometheus-stack-grafana -o jsonpath="{.data.admin-password}"   # base64, Grafana 관리자 비밀번호 (설정을 바꿀 때 인프라 담당만 쓴다. 보기는 로그인 없이 된다)
kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80   # http://localhost:3000 → "nmm 부하 테스트"
```

### 8. 팀원 접근 (보기·로그·Grafana)

팀원은 자기 IAM 사용자(MFA)로 `nmm-team` 역할을 맡는다. 팀원의 `~/.aws/config`:

```ini
[profile nmm]
role_arn = <terraform -chdir=infra/base output -raw team_role_arn>
source_profile = default
mfa_serial = <팀원 자기 MFA 장치 ARN>
region = ap-northeast-2
```

```powershell
aws eks update-kubeconfig --name nmm --region ap-northeast-2 --profile nmm
kubectl -n nmm get pods; kubectl -n nmm logs deploy/api --tail 50
kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80   # http://localhost:3000, 로그인 없이 보기만
```

## 길찾기 지도 올리기

`api`와 `worker-dispatch` 파드는 켜지기 전에 서류 버킷의 `maps/` 아래 한 폴더에서 지도(`roads.graph`)와 교통 짝짓기 파일(`traffic_links.csv`, `traffic_links.json`)을 받고 지도의 SHA-256을 확인한다. 하나라도 받지 못하거나 값이 다르면 계속 다시 시도하고, 그 파드는 켜지지 않는다. 배포 중이면 `api`는 기존 파드가 계속 요청을 받지만, `worker-dispatch`는 기존 파드를 먼저 끄므로 배차가 멈춘다. **배포하기 전에 세 파일을 먼저 올린다.** 5분 넘게 받지 못한 파드가 있으면 알람 메일(`NmmMapDownload`)이 온다. 지도 만들기는 [`README.md`](../README.md)에 있다.

```powershell
$DOCS = terraform -chdir=infra/base output -raw documents_bucket
foreach ($name in "roads.graph", "traffic_links.csv", "traffic_links.json") { aws s3 cp "osrm/$name" "s3://$DOCS/maps/2026-12-28/$name" }
aws s3 ls "s3://$DOCS/maps/2026-12-28/"   # 세 파일이 모두 보여야 한다
(Get-FileHash osrm/roads.graph -Algorithm SHA256).Hash.ToLower()
```

짝짓기 파일은 올리는 `roads.graph`로 만든 것이어야 한다. 다른 지도로 만든 파일이면 파드는 켜지지만 교통 없이 고정 속도로 길을 찾는다.

지도를 바꿀 때는 덮어쓰지 말고 새 날짜 폴더에 먼저 올린 뒤(같은 날이면 `2026-12-28-2`), `k8s/api.yaml`과 `k8s/workers.yaml`(`worker-dispatch`)의 `MAP_KEY`, `MAP_SHA256`을 같은 값으로 바꾸고 `DISPATCH_ROUTE_COST_VERSION`도 두 곳 모두 새 값으로 맞춰 배포한다. 되돌릴 때는 모두 이전 값으로 바꾼다. 쓰고 있는 폴더를 지우거나 덮어쓰면 새 `api` 파드가 켜지지 않는다.
지도 형식을 바꾼 코드로 배포할 때도 새 지도를 먼저 올린다. 배포가 실패하면 `kubectl -n nmm get pods -l app=api`에서 `Init`이 붙은 파드를 찾아 `kubectl -n nmm logs <파드 이름> -c map`을 보고, 성공해도 `kubectl -n nmm logs -l app=api -c app --prefix --tail=-1`에 `도로 파일을 읽지 못함`이 없는지 본다.

실시간 교통은 `k8s/api.yaml`과 `k8s/workers.yaml`(`worker-dispatch`)의 `NAV_TRAFFIC`으로 켜고 끈다. **두 곳을 항상 함께 바꾼다.** 한쪽만 켜면 두 서버의 계산이 어긋나는데 `DISPATCH_ROUTE_COST_VERSION`은 같아서 검사에 걸리지 않는다. 켜려면 둘 다 `'1'`로 두고, 끄려면 둘 다 `'0'`으로 바꾸고 `k8s/test_manifests.py`의 기대값도 맞춰 배포한다. 키는 `nmm/app`의 `ITS_API_KEY` 칸이다. 서버는 켜질 때만 키를 읽으므로, 키를 넣거나 바꾸면 Secret `nmm-app`에 들어온 뒤(1시간 안) `kubectl -n nmm rollout restart deployment/api deployment/worker-dispatch`로 둘 다 다시 시작한다. `worker-dispatch`는 다시 켜질 때까지 배차가 잠시 멈춘다. 켠 뒤에는 `api`와 `worker-dispatch` 로그에 `고정 속도로 길을 찾음`이나 `교통 정보를 받지 못함`이 없는지 본다. 파드마다 ITS를 하루 288번쯤 부르므로 `api`가 늘면 호출도 함께 는다.

ITS를 받지 못하면 같은 회차에 서울시 실시간 도시데이터(`SEOUL_API_KEY`)에서 잠실·올림픽공원 주변 도로 속도를 받는다. 2027-01-02에는 AWS에서 ITS 연결이 모두 시간 초과였고 서울시는 연결됐다(#622). 이때 로그에 `교통 정보를 받지 못함`이 5분마다 남지만 길찾기는 서울시 속도를 쓴다. 쓰는 도로 수는 `api`의 지표 `nmm_traffic_links`로 본다. 서울시 호출은 회차마다 장소 수만큼(5번) 는다.

## 부하 테스트

방법은 [`loadtest/README.md`](../loadtest/README.md). 큰 단계 전후로 인프라 담당이 할 것:

```powershell
# 3단계 이상 전: infra/env/terraform.tfvars의 load_profile = "load" 로 바꾸고
terraform -chdir=infra/env apply        # RDS·Redis 크기 변경, 몇 분 끊긴다
# 4·5단계 전: ALB 용량 예약 (LCU 단위, 비용이 붙으니 끝나면 바로 푼다)
$ALB = aws elbv2 describe-load-balancers --names nmm-alb --query "LoadBalancers[0].LoadBalancerArn" --output text
aws elbv2 modify-capacity-reservation --load-balancer-arn $ALB --minimum-load-balancer-capacity CapacityUnits=100
# 끝나면
aws elbv2 modify-capacity-reservation --load-balancer-arn $ALB --reset-capacity-reservation
# load_profile = "normal" 로 되돌리고 terraform -chdir=infra/env apply
```

테스트가 끝나고 `TestRun`을 지우면 10분 뒤 Karpenter가 노드를 줄인다. 부하 발생기 노드가 2시간 넘게 남아 있으면 알람 메일(`NmmExtraNodes`)이 온다.

## 끝낼 때 (순서가 중요)

Karpenter가 만든 EC2는 Terraform 밖에 있다. 순서를 건너뛰면 EC2가 남아 VPC 삭제가 실패하고 요금이 계속 나간다.

```powershell
kubectl -n loadtest delete testrun --all
kubectl delete -k k8s/
kubectl get nodes -w                                     # 시스템 노드 2대만 남을 때까지 (몇 분)
terraform -chdir=infra/platform destroy                  # NodePool·EC2NodeClass가 끝까지 지워진 뒤 Karpenter를 지운다
kubectl get pv -w                                        # 비면(No resources) 다음: Prometheus EBS를 EBS CSI가 지우는 중
terraform -chdir=infra/env destroy
aws ec2 describe-instances --filters Name=tag-key,Values=karpenter.sh/nodepool Name=instance-state-name,Values=running,pending --query "Reservations[].Instances[].InstanceId"   # [] 이어야 한다
aws ec2 describe-volumes --filters Name=status,Values=available --query "Volumes[].VolumeId"                                                                          # 남은 EBS
```

- 이미 켜져 있는 AWS에 `documents_bucket`(서류 버킷)을 더할 때는 **base → env → platform 순서로 apply한 뒤** `main`에 합친다. 뒤 층이 앞 층의 출력을 읽고, `api` 파드는 platform이 만드는 ServiceAccount `api`가 있어야 뜬다
- 다시 켤 때는 4·5·6단계(env → platform → 배포)
- 다음 날 Cost Explorer에서 하루 비용이 0에 가까운지 확인
- 프로젝트가 완전히 끝나면 `terraform -chdir=infra/base destroy`. 서류 버킷은 파일이 남아 있으면 지워지지 않으니 먼저 비운다. 손으로 지울 것: 상태 버킷(버전까지), RDS 마지막 스냅샷(`nmm-db-final-*`)

## 알아 둘 것

- DB 비밀번호는 Terraform이 만들어 Secrets Manager `nmm/db`에 넣고, External Secrets가 쿠버네티스 Secret `nmm-db`로 옮긴다. 상태 파일에도 남으므로 상태 버킷은 비공개 그대로 둔다
- `terraform.tfvars`, `*.tfstate`는 git에 올라가지 않는다 (`.gitignore`)
- 차트 버전은 `infra/platform/*.tf`에 2026-12-21 기준 최신으로 고정했다. 올릴 때는 한 번에 하나씩
