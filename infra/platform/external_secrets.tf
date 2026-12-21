resource "aws_iam_role_policy" "external_secrets" {
  name = "read-nmm-secrets"
  role = aws_iam_role.pod["external_secrets"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
      Resource = "arn:aws:secretsmanager:${local.region}:${local.account_id}:secret:nmm/*"
    }]
  })
}

resource "helm_release" "external_secrets" {
  name             = "external-secrets"
  namespace        = "external-secrets"
  create_namespace = true
  repository       = "https://charts.external-secrets.io"
  chart            = "external-secrets"
  version          = "2.15.0" # 3.0.0(2026-12-19)은 갓 나온 메이저라 2.x 최신

  values = [yamlencode({
    serviceAccount = { name = "external-secrets" }
    tolerations    = local.system_tolerations
    nodeSelector   = local.system_node_selector
    webhook        = { tolerations = local.system_tolerations, nodeSelector = local.system_node_selector }
    certController = { tolerations = local.system_tolerations, nodeSelector = local.system_node_selector }
  })]

  depends_on = [aws_eks_pod_identity_association.this]
}
