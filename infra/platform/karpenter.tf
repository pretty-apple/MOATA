# 앱·부하 발생기 노드를 필요할 때 만들고 지운다. 시스템 노드는 env 층의 관리형 노드 그룹.

# Spot 회수 2분 전 알림을 받아 미리 파드를 옮긴다
resource "aws_sqs_queue" "karpenter" {
  name                      = "nmm-karpenter"
  message_retention_seconds = 300
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "karpenter" {
  queue_url = aws_sqs_queue.karpenter.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = ["events.amazonaws.com", "sqs.amazonaws.com"] }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.karpenter.arn
    }]
  })
}

locals {
  interruption_events = {
    spot_interruption = { source = ["aws.ec2"], detail-type = ["EC2 Spot Instance Interruption Warning"] }
    rebalance         = { source = ["aws.ec2"], detail-type = ["EC2 Instance Rebalance Recommendation"] }
    state_change      = { source = ["aws.ec2"], detail-type = ["EC2 Instance State-change Notification"] }
    scheduled_change  = { source = ["aws.health"], detail-type = ["AWS Health Event"] }
  }
}

resource "aws_cloudwatch_event_rule" "karpenter" {
  for_each      = local.interruption_events
  name          = "nmm-karpenter-${replace(each.key, "_", "-")}"
  event_pattern = jsonencode(each.value)
}

resource "aws_cloudwatch_event_target" "karpenter" {
  for_each = local.interruption_events
  rule     = aws_cloudwatch_event_rule.karpenter[each.key].name
  arn      = aws_sqs_queue.karpenter.arn
}

# shortcut: 공식 정책보다 조건(태그 범위)을 덜 건 판. 계정에 nmm만 있을 때 괜찮고, 다른 서비스와 계정을 나누면 공식 CloudFormation 정책으로 바꾼다
resource "aws_iam_role_policy" "karpenter" {
  name = "karpenter-controller"
  role = aws_iam_role.pod["karpenter"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:RunInstances", "ec2:CreateFleet", "ec2:CreateLaunchTemplate", "ec2:DeleteLaunchTemplate", "ec2:CreateTags",
          "ec2:TerminateInstances", "ec2:Describe*", "ssm:GetParameter", "pricing:GetProducts",
          "iam:GetInstanceProfile", "iam:ListInstanceProfiles", "iam:CreateInstanceProfile", "iam:TagInstanceProfile",
          "iam:AddRoleToInstanceProfile", "iam:RemoveRoleFromInstanceProfile", "iam:DeleteInstanceProfile",
        ]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = local.env.node_role_arn
      },
      {
        Effect   = "Allow"
        Action   = "eks:DescribeCluster"
        Resource = "arn:aws:eks:${local.region}:${local.account_id}:cluster/${local.env.cluster_name}"
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:DeleteMessage", "sqs:GetQueueUrl", "sqs:ReceiveMessage"]
        Resource = aws_sqs_queue.karpenter.arn
      },
    ]
  })
}

resource "helm_release" "karpenter" {
  name       = "karpenter"
  namespace  = "kube-system"
  repository = "oci://public.ecr.aws/karpenter"
  chart      = "karpenter"
  version    = "1.15.5" # 2026-12-21 기준 최신

  values = [yamlencode({
    settings = {
      clusterName       = local.env.cluster_name
      interruptionQueue = aws_sqs_queue.karpenter.name
    }
    serviceAccount = { name = "karpenter" }
    tolerations    = local.system_tolerations
    nodeSelector   = local.system_node_selector
  })]

  depends_on = [aws_eks_pod_identity_association.this]
}

locals {
  node_classes = {
    app = {
      subnets        = { "karpenter.sh/discovery" = local.env.cluster_name } # 앱 서브넷 (NAT)
      security_group = local.env.node_sg_id
      public_ip      = false
    }
    loadgen = {
      subnets        = { "nmm/loadgen" = "true" } # 퍼블릭 서브넷: 공인 IP로 바로 나가 NAT 요금·한도를 피한다
      security_group = local.env.loadgen_sg_id
      public_ip      = true # 포트 범위는 파드마다 다른 값이라 TestRun의 sysctl로 넓힌다 (loadtest/runs)
    }
  }

  node_pools = {
    app = {
      capacity   = ["spot", "on-demand"] # Spot이 없으면 온디맨드
      categories = ["c", "m"]
      cpu_limit  = "96"
      taints     = null
    }
    loadgen = {
      capacity   = ["spot"]
      categories = ["c", "m", "r"] # WebSocket 단계는 연결마다 메모리를 먹어 r이 싸다
      cpu_limit  = "64"
      taints     = [{ key = "nmm/loadgen", value = "true", effect = "NoSchedule" }] # k6만
    }
  }
}

resource "kubectl_manifest" "nodeclass" {
  for_each = local.node_classes
  yaml_body = yamlencode({
    apiVersion = "karpenter.k8s.aws/v1"
    kind       = "EC2NodeClass"
    metadata   = { name = each.key }
    spec = {
      role                       = local.env.node_role_name
      amiSelectorTerms           = [{ alias = "al2023@latest" }]
      subnetSelectorTerms        = [{ tags = each.value.subnets }]
      securityGroupSelectorTerms = [{ id = each.value.security_group }, { id = local.env.cluster_sg_id }]
      associatePublicIPAddress   = each.value.public_ip
      tags                       = { Project = "nmm", Env = "demo", ManagedBy = "karpenter" }
    }
  })

  # destroy 때 이것들이 Karpenter보다 먼저, 그리고 끝까지(finalizer) 지워져야 Karpenter가 만든 EC2·인스턴스 프로파일을 치운다
  wait       = true
  depends_on = [helm_release.karpenter]
}

resource "kubectl_manifest" "nodepool" {
  for_each = local.node_pools
  yaml_body = yamlencode({
    apiVersion = "karpenter.sh/v1"
    kind       = "NodePool"
    metadata   = { name = each.key }
    spec = {
      template = {
        metadata = { labels = { "nmm/pool" = each.key } }
        spec = merge({
          nodeClassRef = { group = "karpenter.k8s.aws", kind = "EC2NodeClass", name = each.key }
          requirements = [
            { key = "karpenter.sh/capacity-type", operator = "In", values = each.value.capacity },
            { key = "kubernetes.io/arch", operator = "In", values = ["amd64"] },
            { key = "karpenter.k8s.aws/instance-category", operator = "In", values = each.value.categories },
            { key = "karpenter.k8s.aws/instance-generation", operator = "Gt", values = ["5"] },
          ]
        }, each.value.taints == null ? {} : { taints = each.value.taints })
      }
      limits = { cpu = each.value.cpu_limit } # 비용 상한
      disruption = {
        consolidationPolicy = "WhenEmptyOrUnderutilized"
        consolidateAfter    = "10m"
        # 새 AMI가 나와도 테스트 도중 노드를 갈아엎지 않는다 (새 노드부터 새 AMI)
        budgets = [{ nodes = "10%" }, { nodes = "0", reasons = ["Drifted"] }]
      }
    }
  })

  wait       = true
  depends_on = [helm_release.karpenter, kubectl_manifest.nodeclass]
}
