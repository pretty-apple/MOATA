# ALB는 Terraform(env 층)이 만들고, 컨트롤러는 TargetGroupBinding으로 파드 IP를 대상 그룹에 붙이기만 한다.
# shortcut: 대상 등록에 필요한 권한만 준다. Ingress로 ALB를 컨트롤러가 만들게 바꾸면 공식 iam_policy.json으로 바꾼다
resource "aws_iam_role_policy" "lb_controller" {
  name = "target-group-binding"
  role = aws_iam_role.pod["lb_controller"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["elasticloadbalancing:Describe*", "ec2:DescribeInstances", "ec2:DescribeVpcs", "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups", "ec2:DescribeAvailabilityZones", "ec2:DescribeNetworkInterfaces"]
        Resource = "*" # 조회는 자원 단위로 좁힐 수 없다
      },
      {
        Effect   = "Allow"
        Action   = ["elasticloadbalancing:RegisterTargets", "elasticloadbalancing:DeregisterTargets"]
        Resource = [local.env.tg_api_arn, local.env.tg_realtime_arn]
      },
    ]
  })
}

resource "helm_release" "lb_controller" {
  name       = "aws-load-balancer-controller"
  namespace  = "kube-system"
  repository = "https://aws.github.io/eks-charts"
  chart      = "aws-load-balancer-controller"
  version    = "3.8.0" # 2026-12-21 기준 최신

  values = [yamlencode({
    clusterName    = local.env.cluster_name
    region         = local.region
    vpcId          = local.env.vpc_id
    serviceAccount = { name = "aws-load-balancer-controller" }
    # LoadBalancer 타입 Service를 안 쓴다. 켜 두면 컨트롤러가 뜨기 전에 만드는 모든 Service가 거절된다
    enableServiceMutatorWebhook = false
    tolerations                 = local.system_tolerations
    nodeSelector                = local.system_node_selector
  })]

  depends_on = [aws_eks_pod_identity_association.this]
}
