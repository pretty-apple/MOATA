# 팀원이 맡는 역할. 클러스터 안에서 무엇을 할 수 있는지는 env 층의 접근 항목(보기·로그)과 platform 층 Role(Grafana 포트 포워드)이 정한다.
resource "aws_iam_role" "team" {
  name = "nmm-team"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = length(var.team_member_arns) > 0 ? var.team_member_arns : ["arn:aws:iam::${local.account_id}:root"] }
      Action    = "sts:AssumeRole"
      Condition = { Bool = { "aws:MultiFactorAuthPresent" = "true" } }
    }]
  })
}

resource "aws_iam_role_policy" "team" {
  name = "describe-cluster"
  role = aws_iam_role.team.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "eks:DescribeCluster", Resource = local.cluster_arn }]
  })
}
