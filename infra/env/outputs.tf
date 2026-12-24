# platform 층이 원격 상태로 읽는다
output "vpc_id" {
  value = aws_vpc.main.id
}

output "db_secret_arn" {
  value = aws_secretsmanager_secret.db.arn
}

output "db_host" {
  value = aws_db_instance.main.address
}

output "redis_url" {
  value = "rediss://${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/0"
}

output "api_url" {
  value = "https://api.${local.base.domain_name}"
}

output "alb_dns_name" {
  value = aws_lb.main.dns_name
}

output "cluster_name" {
  value = aws_eks_cluster.main.name
}

output "cluster_endpoint" {
  value = aws_eks_cluster.main.endpoint
}

output "cluster_ca" {
  value = aws_eks_cluster.main.certificate_authority[0].data
}

output "cluster_sg_id" {
  value = aws_eks_cluster.main.vpc_config[0].cluster_security_group_id
}

output "node_role_arn" {
  value = aws_iam_role.node.arn
}

output "node_role_name" {
  value = aws_iam_role.node.name
}

output "node_sg_id" {
  value = aws_security_group.node.id
}

output "loadgen_sg_id" {
  value = aws_security_group.loadgen.id
}

output "tg_api_arn" {
  value = aws_lb_target_group.api.arn
}

output "tg_realtime_arn" {
  value = aws_lb_target_group.realtime.arn
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "documents_bucket" {
  value = local.base.documents_bucket
}
