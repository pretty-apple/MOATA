output "vpc_id" {
  value = aws_vpc.main.id
}

output "db_secret_arn" {
  value = aws_secretsmanager_secret.db.arn
}
