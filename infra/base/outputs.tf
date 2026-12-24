output "ecr_repository_url" {
  value = aws_ecr_repository.services.repository_url
}

output "certificate_arn" {
  value = aws_acm_certificate_validation.api.certificate_arn
}

output "zone_id" {
  value = local.zone_id
}

output "domain_name" {
  value = var.domain_name
}

output "deploy_role_arn" {
  description = "CI/CD 담당에게 넘긴다 (저장소 변수 AWS_DEPLOY_ROLE_ARN)"
  value       = aws_iam_role.deploy.arn
}

output "team_role_arn" {
  description = "팀원이 aws configure의 role_arn으로 쓴다"
  value       = aws_iam_role.team.arn
}

output "name_servers" {
  description = "create_hosted_zone = true일 때 도메인 업체에 넣을 네임서버"
  value       = var.create_hosted_zone ? aws_route53_zone.this[0].name_servers : []
}

output "documents_bucket" {
  value = aws_s3_bucket.documents.id
}
