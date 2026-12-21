mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/nmm-platform-test" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:ap-northeast-2:111111111111:nmm-karpenter", url = "https://sqs.ap-northeast-2.amazonaws.com/111111111111/nmm-karpenter" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
}
mock_provider "helm" {}
mock_provider "kubectl" {}

override_data {
  target = data.terraform_remote_state.env
  values = {
    outputs = {
      vpc_id           = "vpc-1"
      cluster_name     = "nmm"
      cluster_endpoint = "https://example.eks.amazonaws.com"
      cluster_ca       = "Y2E="
      cluster_sg_id    = "sg-cluster"
      node_role_arn    = "arn:aws:iam::111111111111:role/nmm-eks-node"
      node_role_name   = "nmm-eks-node"
      node_sg_id       = "sg-node"
      loadgen_sg_id    = "sg-loadgen"
      tg_api_arn       = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-api/1"
      tg_realtime_arn  = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-realtime/2"
      alerts_topic_arn = "arn:aws:sns:ap-northeast-2:111111111111:nmm-alerts"
      db_secret_arn    = "arn:aws:secretsmanager:ap-northeast-2:111111111111:secret:nmm/db-abc"
      db_host          = "nmm-db.abc.ap-northeast-2.rds.amazonaws.com"
      redis_url        = "rediss://nmm-redis.abc.cache.amazonaws.com:6379/0"
    }
  }
}

variables {
  state_bucket = "nmm-tfstate-test"
}

run "charts" {
  command = apply

  assert {
    condition     = alltrue([for r in [helm_release.lb_controller, helm_release.external_secrets, helm_release.karpenter] : r.version != "" && r.version != null])
    error_message = "차트 버전은 고정한다"
  }
  assert {
    condition     = alltrue([for r in [helm_release.lb_controller, helm_release.external_secrets, helm_release.karpenter] : strcontains(join("", r.values), "CriticalAddonsOnly")])
    error_message = "공통 도구는 시스템 노드(CriticalAddonsOnly taint)에 올라간다"
  }
  assert {
    condition     = yamldecode(helm_release.karpenter.values[0]).settings.interruptionQueue == "nmm-karpenter" && yamldecode(helm_release.karpenter.values[0]).settings.clusterName == "nmm"
    error_message = "Karpenter는 클러스터 nmm, Spot 중단 큐 nmm-karpenter"
  }
  assert {
    condition     = toset([for a in aws_eks_pod_identity_association.this : "${a.namespace}/${a.service_account}"]) == toset(["kube-system/aws-load-balancer-controller", "external-secrets/external-secrets", "kube-system/karpenter"])
    error_message = "LB 컨트롤러, External Secrets, Karpenter는 Pod Identity로 AWS를 부른다"
  }
}

run "karpenter" {
  command = apply

  assert {
    condition = (
      yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec.subnetSelectorTerms[0].tags["nmm/loadgen"] == "true" &&
      yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec.associatePublicIPAddress == true &&
      toset([for t in yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec.securityGroupSelectorTerms : t.id]) == toset(["sg-loadgen", "sg-cluster"])
    )
    error_message = "부하 발생기는 퍼블릭 서브넷, 공인 IP(NAT 우회), nmm-sg-loadgen + 클러스터 SG"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.nodeclass["app"].yaml_body).spec.subnetSelectorTerms[0].tags["karpenter.sh/discovery"] == "nmm" &&
      toset([for t in yamldecode(kubectl_manifest.nodeclass["app"].yaml_body).spec.securityGroupSelectorTerms : t.id]) == toset(["sg-node", "sg-cluster"]) &&
      yamldecode(kubectl_manifest.nodeclass["app"].yaml_body).spec.role == "nmm-eks-node"
    )
    error_message = "앱 노드는 앱 서브넷, nmm-sg-node + 클러스터 SG, 노드 역할 nmm-eks-node"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.nodepool["app"].yaml_body).spec.limits.cpu == "96" && yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.limits.cpu == "64"
    error_message = "비용 상한: app 96 vCPU, loadgen 64 vCPU"
  }
  assert {
    condition = alltrue([for k in ["app", "loadgen"] :
      yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.disruption.consolidationPolicy == "WhenEmptyOrUnderutilized" &&
      yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.disruption.consolidateAfter == "10m" &&
      yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.template.metadata.labels["nmm/pool"] == k
    ])
    error_message = "테스트가 끝나고 10분 뒤 노드를 모아 줄인다, 풀 라벨 nmm/pool"
  }
  assert {
    condition = (
      one([for r in yamldecode(kubectl_manifest.nodepool["app"].yaml_body).spec.template.spec.requirements : r.values if r.key == "karpenter.sh/capacity-type"]) == ["spot", "on-demand"] &&
      one([for r in yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.template.spec.requirements : r.values if r.key == "karpenter.sh/capacity-type"]) == ["spot"] &&
      alltrue([for k in ["app", "loadgen"] : one([for r in yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.template.spec.requirements : r.values if r.key == "kubernetes.io/arch"]) == ["amd64"]])
    )
    error_message = "app은 Spot 먼저(없으면 온디맨드), loadgen은 Spot만, 둘 다 x86"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.template.spec.taints[0].key == "nmm/loadgen"
    error_message = "부하 발생기 노드에는 k6만 올라간다"
  }
  assert {
    condition     = aws_sqs_queue.karpenter.name == "nmm-karpenter" && length(aws_cloudwatch_event_rule.karpenter) == 4 && alltrue([for t in aws_cloudwatch_event_target.karpenter : t.arn == aws_sqs_queue.karpenter.arn])
    error_message = "Spot 중단 알림: SQS 큐 + EventBridge 규칙 4개"
  }
}

run "objects" {
  command = apply

  assert {
    condition     = yamldecode(kubectl_manifest.namespace["nmm"].yaml_body).metadata.labels["elbv2.k8s.aws/pod-readiness-gate-inject"] == "enabled" && toset(keys(kubectl_manifest.namespace)) == toset(["nmm", "loadtest", "monitoring"])
    error_message = "네임스페이스 nmm(ALB 준비 게이트), loadtest, monitoring"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.config.yaml_body).data.DB_HOST == "nmm-db.abc.ap-northeast-2.rds.amazonaws.com" &&
      startswith(yamldecode(kubectl_manifest.config.yaml_body).data.REDIS_URL, "rediss://") &&
      yamldecode(kubectl_manifest.config.yaml_body).data.DB_NAME == "nmm" && yamldecode(kubectl_manifest.config.yaml_body).metadata.name == "nmm-config"
    )
    error_message = "ConfigMap nmm-config: env 출력의 DB·Redis 주소"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.tgb["api"].yaml_body).spec.targetGroupARN == "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-api/1" &&
      yamldecode(kubectl_manifest.tgb["api"].yaml_body).spec.serviceRef.name == "api" && yamldecode(kubectl_manifest.tgb["api"].yaml_body).spec.serviceRef.port == 8000 &&
      yamldecode(kubectl_manifest.tgb["realtime"].yaml_body).spec.targetGroupARN == "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-realtime/2" &&
      yamldecode(kubectl_manifest.tgb["realtime"].yaml_body).spec.serviceRef.port == 8001
    )
    error_message = "TargetGroupBinding: Service api:8000 → nmm-tg-api, realtime:8001 → nmm-tg-realtime"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.db_secret.yaml_body).spec.target.name == "nmm-db" &&
      toset([for d in yamldecode(kubectl_manifest.db_secret.yaml_body).spec.data : "${d.secretKey}=${d.remoteRef.key}:${d.remoteRef.property}"]) == toset(["DB_USER=nmm/db:username", "DB_PASSWORD=nmm/db:password"])
    )
    error_message = "ExternalSecret: nmm/db의 username·password → Secret nmm-db의 DB_USER·DB_PASSWORD"
  }
}

run "rbac" {
  command = apply

  assert {
    condition     = anytrue([for r in yamldecode(kubectl_manifest.team_role["loadtest"].yaml_body).rules : contains(r.apiGroups, "k6.io") && contains(r.resources, "testruns") && toset(r.verbs) == toset(["create", "delete", "get", "list", "watch"])])
    error_message = "팀은 loadtest에서 k6 TestRun을 만들고 지운다"
  }
  assert {
    condition     = anytrue([for r in yamldecode(kubectl_manifest.team_role["monitoring"].yaml_body).rules : contains(r.resources, "pods/portforward") && contains(r.verbs, "create")])
    error_message = "팀은 monitoring에서 Grafana로 포트 포워드"
  }
  assert {
    condition     = alltrue([for k, b in kubectl_manifest.team_binding : yamldecode(b.yaml_body).subjects[0].kind == "Group" && yamldecode(b.yaml_body).subjects[0].name == "nmm-team"])
    error_message = "Role은 쿠버네티스 그룹 nmm-team(env 층 접근 항목)에 묶는다"
  }
}
