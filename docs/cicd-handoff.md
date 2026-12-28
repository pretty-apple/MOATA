# CI/CD 담당에게 넘기는 것 (EKS 배포)

GitHub Actions 워크플로는 CI/CD 담당이 쓴다. 인프라는 아래 값·권한·규칙만 준다.

- [`ci.yml`](../.github/workflows/ci.yml): `dev`·`main`으로 가는 PR마다 테스트, 이미지 빌드, 매니페스트·Terraform 검사
- [`deploy.yml`](../.github/workflows/deploy.yml): `main`에 `services/`·`web/`·`k8s/`·워크플로 변경이 합쳐지면 아래 "배포 순서"대로 배포

설계: [`aws-foundation-design.md`](aws-foundation-design.md) §5.8

## 저장소 변수 (Settings → Secrets and variables → Actions → Variables)

공개 저장소라 계정 ID·ARN은 워크플로 파일에 적지 않고 변수로 둔다. 비밀(secret)은 필요 없다(OIDC).

| 변수 | 값 | 어디서 |
|---|---|---|
| `AWS_REGION` | `ap-northeast-2` | 고정 |
| `AWS_DEPLOY_ROLE_ARN` | 배포 역할 `nmm-github-deploy`의 ARN | 인프라 담당이 `terraform -chdir=infra/base output -raw deploy_role_arn`으로 알려 줌 |
| `EKS_CLUSTER_NAME` | `nmm` | 고정 |
| `K8S_NAMESPACE` | `nmm` | 고정 |
| `ECR_REPOSITORY` | `nmm-services` | 고정 (레지스트리 주소는 `aws-actions/amazon-ecr-login`의 출력 `registry`) |

워크플로에 `permissions: id-token: write`가 있어야 역할을 맡을 수 있다.

이 저장소는 2026-07-15 이후에 만들어져서 OIDC `sub`에 ID가 붙는다: `repo:pretty-apple@367692532/MOATA@1505536258:ref:refs/heads/main`.
그래서 `infra/base/terraform.tfvars`의 `github_repo`는 `pretty-apple@367692532/MOATA@1505536258`이어야 한다. `pretty-apple/MOATA`면 역할을 맡을 때 거부된다.

## 배포 역할이 할 수 있는 것

- ECR `nmm-services`에 이미지 push
- `eks:DescribeCluster` (클러스터 `nmm`) — `aws eks update-kubeconfig --name nmm --region ap-northeast-2`용
- 클러스터 안에서는 **네임스페이스 `nmm`의 Deployment·Service·HPA·PDB·Job·ConfigMap 편집만** (`AmazonEKSEditPolicy`)
- **`pretty-apple/MOATA`의 `main` 브랜치에서만** 맡을 수 있다. PR·다른 브랜치에서 AWS를 써야 하면 인프라에 요청(신뢰 조건을 바꿔야 함)

못 하는 것: 네임스페이스 만들기, ServiceAccount `api`(없으면 `api` 파드가 안 뜬다)·TargetGroupBinding·ExternalSecret·ScaledObject·ServiceMonitor(이건 인프라 Terraform의 platform 층), 다른 네임스페이스.
`nmm`의 Secret은 권한상 건드릴 수 있지만(쿠버네티스 기본 edit 역할) 건드리지 않는다: `nmm-db`(DB 계정)와 `nmm-app`(JWT 서명 키·카카오 REST 키·Expo 토큰)은 External Secrets가 Secrets Manager에서 채운다.

## 배포 대상 (`k8s/`)

| Deployment | 컨테이너 | 비고 |
|---|---|---|
| `api` | `app` | HPA 2~40 |
| `realtime` | `app` | HPA 2~40, 종료에 최대 60초 |
| `worker-predict` | `app` | 1개 |
| `worker-match` | `app` | 1개, `Recreate` (동시에 2개 금지) |
| `worker-outbox` | `app` | 1개, `Recreate` (두 대면 이벤트 순서가 섞인다) |
| `worker-payments` | `app` | 1개, `Recreate` (정산·환불·재확인) |

여섯 Deployment 모두 같은 이미지 하나를 쓴다(`services/Dockerfile`, 명령만 다름). 매니페스트의 이미지 이름은 자리표시자 `nmm-services`다.

DB 마이그레이션은 Job `migrate`(`k8s/migrate/`, 같은 이미지로 `alembic upgrade head`)가 **앱보다 먼저** 한 번 돈다. 실패하면 앱을 올리지 않는다.

## 배포 순서 (한 번에 이것만)

```bash
cd services && pytest -q                     # 테스트 (Python 3.12, pip install -r requirements.txt)
docker build --platform linux/amd64 -t $REGISTRY/nmm-services:$GITHUB_SHA -f services/Dockerfile .   # 노드가 x86
docker push $REGISTRY/nmm-services:$GITHUB_SHA
aws eks update-kubeconfig --name nmm --region ap-northeast-2
cd k8s && kustomize edit set image nmm-services=$REGISTRY/nmm-services:$GITHUB_SHA && cd ..
cd k8s/migrate && kustomize edit set image nmm-services=$REGISTRY/nmm-services:$GITHUB_SHA && cd ../..
kubectl -n nmm delete job migrate --ignore-not-found     # Job은 고칠 수 없어서 지우고 다시 만든다
kubectl apply -k k8s/migrate/
kubectl -n nmm wait --for=condition=complete job/migrate --timeout=5m   # 실패하면 여기서 멈춘다 (로그: kubectl -n nmm logs job/migrate)
kubectl apply -k k8s/
for d in api realtime worker-predict worker-match worker-outbox worker-payments; do kubectl -n nmm rollout status deployment/$d --timeout=5m; done
```

확인: `curl -fsS https://api.<도메인>/api/health` → `{"ok":true}`

`kustomize edit`가 바꾼 `k8s/kustomization.yaml`, `k8s/migrate/kustomization.yaml`은 커밋하지 않는다(러너에서만 바뀜).

## 되돌리기 (롤백)

Actions → Deploy → Run workflow에서 브랜치는 `main`, `rollback_tag`에는 잘 돌던 커밋 해시를 넣는다.
앱 이미지만 바뀌고 **DB는 되돌리지 않는다.** `k8s/`는 지금 `main`의 것을 쓴다. ECR에 최근 이미지 10개만 남으므로 그보다 오래된 것은 revert PR로 되돌린다.

## 지킬 것

- 태그는 커밋 해시. `latest`를 쓰지 않는다(무엇이 떠 있는지 알 수 없게 됨)
- `k8s/`에서 이미지 말고 다른 것(요청량, 개수, 노드 배치, HPA)은 인프라와 합의하고 바꾼다. 특히 `api`·`realtime`에 `replicas`를 적지 않는다(배포 때마다 HPA가 늘린 개수가 되돌아감)
- `k8s/`에 Namespace·Secret·CRD 객체를 넣지 않는다(배포 역할 권한 밖이라 배포가 실패한다). 테스트 `python -m pytest -q k8s`가 이걸 막는다
- 클러스터가 꺼져 있는 기간(인프라가 env를 destroy한 동안)에는 배포가 실패한다. 그때는 이미지 push까지만 성공하면 된다

## 인프라에 물어볼 것

- 배포 역할 ARN, 도메인
- 클러스터가 켜져 있는지 (부하 테스트 기간 외에는 꺼 둘 수 있음)
