# AWS 바닥층 실행 순서

설계: [`docs/aws-foundation-design.md`](../docs/aws-foundation-design.md)

- `base/`: 항상 두는 층. 배포 역할(OIDC), ECR, 도메인·인증서, 예산
- `env/`: 켜고 끄는 층. VPC, NAT, ALB, RDS, Redis, ECS(api), 알람

Terraform은 **사람이 노트북에서** 돌린다. GitHub Actions는 앱 이미지만 배포한다.
명령은 PowerShell 기준이고 **모두 저장소 루트(MOATA)에서** 실행한다. `<계정ID>`, `<도메인>`은 실제 값으로 바꾼다.

## 코드만 확인 (AWS 없이)

```powershell
terraform -chdir=infra/base init -backend=false; terraform -chdir=infra/base test
terraform -chdir=infra/env init -backend=false; terraform -chdir=infra/env test
```

가짜 AWS로 값(CIDR, 포트, 이름, 비밀번호 규칙)만 확인한다. 실제로 만들어지는지는 아래 순서로 apply해야 안다.

## 처음 만들기

### 0. 계정 준비 (사람)

- 루트 계정에 MFA. 루트로는 작업하지 않는다
- 사람용 사용자: IAM Identity Center 또는 MFA 걸린 IAM 사용자
- `aws configure sso` 또는 `aws configure`로 CLI 로그인 → `aws sts get-caller-identity`로 계정 ID 확인

### 1. 상태 버킷 (손으로 한 번)

Terraform 상태를 담을 버킷. Terraform이 자기 상태 버킷을 만들 수는 없어서 CLI로 만든다.

```powershell
$B = "nmm-tfstate-<계정ID>"
aws s3api create-bucket --bucket $B --region ap-northeast-2 --create-bucket-configuration LocationConstraint=ap-northeast-2
aws s3api put-bucket-versioning --bucket $B --versioning-configuration Status=Enabled
aws s3api put-public-access-block --bucket $B --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
```

암호화는 S3가 기본으로 켠다(SSE-S3).

확인: `aws s3api get-bucket-versioning --bucket $B` → `"Status": "Enabled"`

### 2. 도메인 (사람)

- Route 53에서 사면: 호스팅 영역이 저절로 생긴다 → `create_hosted_zone = false`
- 다른 업체에서 사면: `create_hosted_zone = true` → 3단계 뒤에 네임서버를 업체에 입력

### 3. base

```powershell
Copy-Item infra/base/terraform.tfvars.example infra/base/terraform.tfvars   # 값 채우기
terraform -chdir=infra/base init -backend-config="bucket=$B" -backend-config="key=base/terraform.tfstate" -backend-config="region=ap-northeast-2" -backend-config="use_lockfile=true"
terraform -chdir=infra/base plan    # 만들 목록을 눈으로 확인
terraform -chdir=infra/base apply
```

- 다른 업체 도메인이면 `terraform -chdir=infra/base output name_servers`의 4개를 업체 관리 화면에 넣는다. 인증서 검증(`aws_acm_certificate_validation`)이 그때까지 기다린다(최대 수십 분)
- 예산 알림 메일은 따로 확인할 필요 없음

### 4. 부트스트랩 이미지 push

env의 api 작업은 처음에 `nmm-services:bootstrap` 이미지로 뜬다. **없으면 api가 계속 재시작한다.**

```powershell
$ECR = terraform -chdir=infra/base output -raw ecr_repository_url
aws ecr get-login-password --region ap-northeast-2 | docker login --username AWS --password-stdin $ECR.Split("/")[0]
docker build -t "${ECR}:bootstrap" services
docker push "${ECR}:bootstrap"
```

확인: `aws ecr describe-images --repository-name nmm-services --image-ids imageTag=bootstrap`이 결과를 돌려준다

### 5. env

```powershell
Copy-Item infra/env/terraform.tfvars.example infra/env/terraform.tfvars   # state_bucket, alert_email
terraform -chdir=infra/env init -backend-config="bucket=$B" -backend-config="key=env/terraform.tfstate" -backend-config="region=ap-northeast-2" -backend-config="use_lockfile=true"
terraform -chdir=infra/env plan
terraform -chdir=infra/env apply   # RDS 때문에 10~15분
```

알람 메일(SNS)은 받은 메일의 **Confirm subscription**을 눌러야 온다.

### 6. 확인

```powershell
curl.exe https://api.<도메인>/api/health          # {"ok":true}
$env:API_URL="https://api.<도메인>/api"; $env:WS_URL="wss://api.<도메인>/ws"; python services/simulator.py
```

지금은 api만 떠 있어서 `/ws`(realtime)는 404다. 시뮬레이터 한 바퀴는 realtime 서비스를 올린 뒤에 된다.

### 7. GitHub 배포 연결

```powershell
gh variable set AWS_DEPLOY_ROLE_ARN --repo pretty-apple/MOATA --body (terraform -chdir=infra/base output -raw deploy_role_arn)
```

이후 `main`에 합쳐지면 `.github/workflows/deploy.yml`이 테스트 → 이미지 push → api 교체까지 한다. 변수가 비어 있으면 배포 단계는 건너뛴다.

## 끝낼 때

```powershell
terraform -chdir=infra/env destroy    # 돈이 나가는 건 거의 다 여기
```

- 다시 켤 때는 5단계 apply만 하면 된다. 배포할 때마다 `bootstrap` 태그가 최신 main 이미지로 옮겨지므로 마지막 배포 상태로 뜬다
- 다음 날 Cost Explorer에서 하루 비용이 0에 가까운지 확인
- 프로젝트가 완전히 끝나면 `terraform -chdir=infra/base destroy`
- 손으로 지울 것: 상태 버킷(버전까지), RDS 마지막 스냅샷(`nmm-db-final-*`)

## 알아 둘 것

- DB 비밀번호는 Terraform이 만들어 Secrets Manager `nmm/db`에 넣는다. 상태 파일에도 남으므로 상태 버킷은 비공개·암호화 그대로 둔다
- `terraform.tfvars`, `*.tfstate`는 git에 올라가지 않는다 (`.gitignore`)
- ECS 서비스의 작업 정의는 Terraform이 되돌리지 않는다(`ignore_changes`). 이미지 교체는 GitHub Actions 몫
