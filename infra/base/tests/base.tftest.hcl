mock_provider "aws" {
  # 진짜 AWS는 인증서를 만들면 검증용 레코드 정보를 하나 돌려준다
  mock_resource "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:ap-northeast-2:111111111111:certificate/test"
      domain_validation_options = [{
        domain_name           = "api.example.com"
        resource_record_name  = "_x.api.example.com."
        resource_record_type  = "CNAME"
        resource_record_value = "_y.acm-validations.aws."
      }]
    }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::111111111111:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:ap-northeast-2:111111111111:repository/nmm-services" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
}

variables {
  github_repo = "team/nmm-platform"
  domain_name = "example.com"
  alert_email = "a@example.com"

  monthly_budget_usd = 800 # 내 terraform.tfvars 값이 섞이지 않게 고정
}

run "ecr" {
  command = apply

  assert {
    condition     = aws_ecr_repository.services.name == "nmm-services"
    error_message = "ECR 저장소 이름은 nmm-services"
  }
  assert {
    condition     = aws_ecr_repository.services.force_delete == true
    error_message = "base를 지울 수 있게 force_delete = true"
  }
  assert {
    condition     = jsondecode(aws_ecr_lifecycle_policy.services.policy).rules[0].selection.tagPrefixList == ["bootstrap"]
    error_message = "bootstrap 이미지는 10개 정리에서 빠져야 env를 다시 만들 수 있다"
  }
  assert {
    condition     = jsondecode(aws_ecr_lifecycle_policy.services.policy).rules[1].selection.tagStatus == "any" && jsondecode(aws_ecr_lifecycle_policy.services.policy).rules[1].selection.countNumber == 10
    error_message = "나머지 이미지는 최근 10개만 남긴다"
  }
}

run "documents" {
  command = apply

  assert {
    condition = (
      aws_s3_bucket.documents.bucket_prefix == "nmm-documents-" && aws_s3_bucket.documents.force_destroy != true &&
      aws_s3_bucket_public_access_block.documents.block_public_acls && aws_s3_bucket_public_access_block.documents.block_public_policy &&
      aws_s3_bucket_public_access_block.documents.ignore_public_acls && aws_s3_bucket_public_access_block.documents.restrict_public_buckets
    )
    error_message = "서류 버킷은 비공개, 파일이 남아 있으면 지워지지 않는다"
  }
}

run "deploy_role" {
  command = apply

  assert {
    condition     = jsondecode(aws_iam_role.deploy.assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == "repo:team/nmm-platform:ref:refs/heads/main"
    error_message = "main 브랜치에서만 배포 역할을 쓸 수 있어야 한다"
  }
  assert {
    condition     = jsondecode(aws_iam_role.deploy.assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    error_message = "aud는 sts.amazonaws.com"
  }
  assert {
    condition     = aws_iam_role.deploy.name == "nmm-github-deploy"
    error_message = "역할 이름은 nmm-github-deploy"
  }
  assert {
    condition     = length([for a in flatten([for st in jsondecode(aws_iam_role_policy.deploy.policy).Statement : flatten([st.Action])]) : a if startswith(a, "ecs:") || a == "iam:PassRole"]) == 0
    error_message = "EKS판 배포 역할에는 ECS·PassRole 권한이 없다"
  }
  assert {
    condition     = anytrue([for st in jsondecode(aws_iam_role_policy.deploy.policy).Statement : contains(flatten([st.Action]), "eks:DescribeCluster") && st.Resource == "arn:aws:eks:ap-northeast-2:111111111111:cluster/nmm"])
    error_message = "배포 역할은 클러스터 nmm만 조회 (kubeconfig용)"
  }
}

run "team_role" {
  command = apply

  assert {
    condition     = aws_iam_role.team.name == "nmm-team"
    error_message = "팀 역할 이름은 nmm-team"
  }
  assert {
    condition     = jsondecode(aws_iam_role.team.assume_role_policy).Statement[0].Condition.Bool["aws:MultiFactorAuthPresent"] == "true"
    error_message = "팀 역할은 MFA 로그인한 사람만 맡는다"
  }
  assert {
    condition     = flatten([for st in jsondecode(aws_iam_role_policy.team.policy).Statement : flatten([st.Action])]) == ["eks:DescribeCluster"]
    error_message = "팀 역할의 AWS 권한은 클러스터 조회뿐 (클러스터 안 권한은 접근 항목이 준다)"
  }
}

run "budget" {
  command = apply

  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "800"
    error_message = "월 예산 800달러 (설계 §3)"
  }
  assert {
    condition     = toset([for n in aws_budgets_budget.monthly.notification : n.threshold]) == toset([50, 80, 100])
    error_message = "알림은 50/80/100%"
  }
  assert {
    condition     = aws_budgets_budget.monthly.cost_types[0].include_credit == false
    error_message = "크레딧을 빼기 전 금액으로 세야 크레딧만 쓰는 계정에서도 알림이 온다"
  }
}

run "new_zone" {
  command = apply

  variables {
    create_hosted_zone = true
  }

  assert {
    condition     = length(aws_route53_zone.this) == 1
    error_message = "외부에서 산 도메인이면 영역을 만든다"
  }
  assert {
    condition     = aws_acm_certificate.api.domain_name == "api.example.com"
    error_message = "인증서는 api.<도메인>"
  }
  assert {
    condition     = aws_acm_certificate.api.validation_method == "DNS"
    error_message = "DNS 검증"
  }
}

run "existing_zone" {
  command = apply

  variables {
    create_hosted_zone = false
  }

  override_data {
    target = data.aws_route53_zone.existing[0]
    values = {
      zone_id = "Z123"
    }
  }

  assert {
    condition     = length(aws_route53_zone.this) == 0
    error_message = "Route 53에서 산 도메인이면 영역을 새로 만들지 않는다"
  }
  assert {
    condition     = output.zone_id == "Z123"
    error_message = "기존 영역 ID를 그대로 쓴다"
  }
}
