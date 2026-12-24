# env 층의 출력: 클러스터 주소, 노드 역할·보안 그룹, 대상 그룹, DB·Redis 주소
data "terraform_remote_state" "env" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    key    = "env/terraform.tfstate"
    region = "ap-northeast-2"
  }
}

data "aws_caller_identity" "current" {}

locals {
  env        = data.terraform_remote_state.env.outputs
  region     = "ap-northeast-2"
  account_id = data.aws_caller_identity.current.account_id

  # 공통 도구는 모두 시스템 노드(CriticalAddonsOnly taint)에 올린다
  system_tolerations = [{ key = "CriticalAddonsOnly", operator = "Exists" }]
  # toleration은 시스템 노드에 "올라가도 된다"일 뿐: 고정하려면 노드 그룹 선택이 같이 있어야 한다
  system_node_selector = { "eks.amazonaws.com/nodegroup" = "nmm-system" }

  pod_assume = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "pods.eks.amazonaws.com" }, Action = ["sts:AssumeRole", "sts:TagSession"] }]
  })

  # 파드가 AWS를 부를 때 쓰는 역할. 정책은 각 도구 파일에 있다
  pod_roles = {
    lb_controller    = { namespace = "kube-system", service_account = "aws-load-balancer-controller" }
    external_secrets = { namespace = "external-secrets", service_account = "external-secrets" }
    karpenter        = { namespace = "kube-system", service_account = "karpenter" }
    api              = { namespace = "nmm", service_account = "api" }
  }
}

resource "aws_iam_role" "pod" {
  for_each           = local.pod_roles
  name               = "nmm-${replace(each.key, "_", "-")}"
  assume_role_policy = local.pod_assume
}

resource "aws_eks_pod_identity_association" "this" {
  for_each        = local.pod_roles
  cluster_name    = local.env.cluster_name
  namespace       = each.value.namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.pod[each.key].arn
}
