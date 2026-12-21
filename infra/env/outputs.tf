output "vpc_id" {
  value = aws_vpc.main.id
}

output "db_secret_arn" {
  value = aws_secretsmanager_secret.db.arn
}

output "api_url" {
  value = "https://api.${local.base.domain_name}"
}

output "alb_dns_name" {
  value = aws_lb.main.dns_name
}

output "cluster_name" {
  value = aws_ecs_cluster.main.name
}

output "api_service_name" {
  value = aws_ecs_service.api.name
}
