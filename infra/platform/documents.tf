# api 파드만 서류 버킷을 쓴다. ServiceAccount api(k8s/api.yaml)에 역할이 붙는다 (Pod Identity)
resource "aws_iam_role_policy" "api_documents" {
  name = "documents"
  role = aws_iam_role.pod["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetObject", "s3:PutObject"]
      Resource = "arn:aws:s3:::${local.env.documents_bucket}/*"
    }]
  })
}

resource "kubectl_manifest" "api_service_account" {
  yaml_body = yamlencode({
    apiVersion = "v1"
    kind       = "ServiceAccount"
    metadata   = { name = "api", namespace = "nmm" }
  })
  depends_on = [kubectl_manifest.namespace]
}
