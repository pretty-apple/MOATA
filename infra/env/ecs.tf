resource "aws_ecs_cluster" "main" {
  name = "nmm"

  setting {
    name  = "containerInsights"
    value = "disabled" # 켜면 지표당 요금이 붙는다
  }
}

locals {
  ecs_assume = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# 실행 역할: ECS가 이미지를 받고, 로그를 쓰고, 비밀을 꺼내 컨테이너에 넣을 때 쓴다
resource "aws_iam_role" "ecs_exec" {
  name               = "nmm-ecs-exec"
  assume_role_policy = local.ecs_assume
}

resource "aws_iam_role_policy_attachment" "ecs_exec" {
  role       = aws_iam_role.ecs_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "ecs_exec_secrets" {
  name = "read-db-secret"
  role = aws_iam_role.ecs_exec.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = aws_secretsmanager_secret.db.arn
    }]
  })
}

# 작업 역할: 앱 코드가 AWS를 부를 때 쓴다. 지금은 부르는 게 없어 권한이 비어 있다
resource "aws_iam_role" "ecs_task_api" {
  name               = "nmm-ecs-task-api"
  assume_role_policy = local.ecs_assume
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/nmm/api"
  retention_in_days = 7
}

resource "aws_ecs_task_definition" "api" {
  family                   = "nmm-api"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = aws_iam_role.ecs_exec.arn
  task_role_arn            = aws_iam_role.ecs_task_api.arn

  container_definitions = jsonencode([{
    name         = "api"
    image        = "${local.base.ecr_repository_url}:bootstrap" # 처음 한 번만. 이후 이미지는 GitHub Actions가 바꾼다
    essential    = true
    command      = ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
    portMappings = [{ containerPort = 8000, protocol = "tcp" }]
    environment = [
      { name = "DB_HOST", value = aws_db_instance.main.address },
      { name = "DB_PORT", value = "5432" },
      { name = "DB_NAME", value = "nmm" },
      { name = "DB_USER", value = "nmm" },
      { name = "REDIS_URL", value = "rediss://${aws_elasticache_replication_group.main.primary_endpoint_address}:6379/0" },
    ]
    secrets = [
      { name = "DB_PASSWORD", valueFrom = "${aws_secretsmanager_secret.db.arn}:password::" },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.api.name
        awslogs-region        = "ap-northeast-2"
        awslogs-stream-prefix = "api"
      }
    }
  }])
}

resource "aws_ecs_service" "api" {
  name                              = "nmm-api"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.api.arn
  desired_count                     = 1
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60

  network_configuration {
    subnets          = [for s in aws_subnet.app : s.id]
    security_groups  = [aws_security_group.node.id]
    assign_public_ip = false
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  # 배포는 GitHub Actions가 새 작업 정의로 한다. 여기서 되돌리지 않게 무시한다
  lifecycle {
    ignore_changes = [task_definition]
  }

  depends_on = [aws_lb_listener_rule.api]
}
