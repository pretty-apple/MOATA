mock_provider "aws" {}
mock_provider "random" {}

override_data {
  target = data.terraform_remote_state.base
  values = {
    outputs = {
      ecr_repository_url = "111111111111.dkr.ecr.ap-northeast-2.amazonaws.com/nmm-services"
      certificate_arn    = "arn:aws:acm:ap-northeast-2:111111111111:certificate/x"
      zone_id            = "Z123"
      domain_name        = "example.com"
      deploy_role_arn    = "arn:aws:iam::111111111111:role/nmm-github-deploy"
    }
  }
}

variables {
  state_bucket = "nmm-tfstate-test"
  alert_email  = "a@example.com"
}

run "network" {
  command = apply

  assert {
    condition     = aws_vpc.main.cidr_block == "10.0.0.0/16"
    error_message = "VPC는 10.0.0.0/16"
  }
  assert {
    condition     = aws_subnet.public["a"].cidr_block == "10.0.0.0/24" && aws_subnet.public["c"].cidr_block == "10.0.1.0/24"
    error_message = "퍼블릭 서브넷 CIDR"
  }
  assert {
    condition     = aws_subnet.app["a"].cidr_block == "10.0.16.0/20" && aws_subnet.app["c"].cidr_block == "10.0.32.0/20"
    error_message = "앱 서브넷 CIDR"
  }
  assert {
    condition     = aws_subnet.data["a"].cidr_block == "10.0.100.0/24" && aws_subnet.data["c"].cidr_block == "10.0.101.0/24"
    error_message = "데이터 서브넷 CIDR"
  }
  assert {
    condition = alltrue([
      for s in [aws_subnet.public, aws_subnet.app, aws_subnet.data] :
      s["a"].availability_zone == "ap-northeast-2a" && s["c"].availability_zone == "ap-northeast-2c"
    ])
    error_message = "a는 2a, c는 2c"
  }
  assert {
    condition     = length(aws_nat_gateway.main) == 1 && aws_nat_gateway.main[0].subnet_id == aws_subnet.public["a"].id
    error_message = "NAT는 하나, 퍼블릭 a에"
  }
  assert {
    condition     = alltrue([for r in [aws_route.public_internet, aws_route.app_nat] : r.route_table_id != aws_route_table.data.id])
    error_message = "데이터 서브넷은 인터넷으로 나가는 길이 없다"
  }
  assert {
    condition     = aws_vpc_endpoint.s3.vpc_endpoint_type == "Gateway" && contains(aws_vpc_endpoint.s3.route_table_ids, aws_route_table.app.id)
    error_message = "S3 게이트웨이 엔드포인트가 앱 라우팅 테이블에 붙는다"
  }
}

run "security_groups" {
  command = apply

  assert {
    condition     = toset([for r in aws_vpc_security_group_ingress_rule.alb : r.from_port]) == toset([80, 443]) && alltrue([for r in aws_vpc_security_group_ingress_rule.alb : r.cidr_ipv4 == "0.0.0.0/0"])
    error_message = "ALB는 80, 443을 인터넷에서 받는다"
  }
  assert {
    condition     = toset([for r in aws_vpc_security_group_ingress_rule.app_from_alb : r.from_port]) == toset([8000, 8001]) && alltrue([for r in aws_vpc_security_group_ingress_rule.app_from_alb : r.referenced_security_group_id == aws_security_group.alb.id && r.security_group_id == aws_security_group.app.id])
    error_message = "앱은 8000, 8001을 ALB에서만 받는다"
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.app_self.from_port == 5000 && aws_vpc_security_group_ingress_rule.app_self.referenced_security_group_id == aws_security_group.app.id
    error_message = "앱끼리 5000"
  }
  assert {
    condition     = toset([for r in aws_vpc_security_group_ingress_rule.data_from_app : r.from_port]) == toset([5432, 6379]) && alltrue([for r in aws_vpc_security_group_ingress_rule.data_from_app : r.referenced_security_group_id == aws_security_group.app.id && r.security_group_id == aws_security_group.data.id])
    error_message = "데이터는 5432, 6379를 앱에서만 받는다"
  }
}

run "data_stores" {
  command = apply

  assert {
    condition = (
      aws_db_instance.main.engine == "postgres" && aws_db_instance.main.engine_version == "16" &&
      aws_db_instance.main.instance_class == "db.t4g.micro" && aws_db_instance.main.allocated_storage == 20 &&
      aws_db_instance.main.storage_type == "gp3"
    )
    error_message = "RDS는 PostgreSQL 16, db.t4g.micro, 20GB gp3"
  }
  assert {
    condition     = aws_db_instance.main.multi_az == false && aws_db_instance.main.publicly_accessible == false
    error_message = "단일 AZ, 인터넷에 공개하지 않음"
  }
  assert {
    condition     = aws_db_instance.main.backup_retention_period == 7 && aws_db_instance.main.skip_final_snapshot == false
    error_message = "백업 7일, 지울 때 마지막 스냅샷을 남김"
  }
  assert {
    condition     = aws_db_instance.main.db_name == "nmm" && aws_db_instance.main.username == "nmm"
    error_message = "DB 이름과 사용자는 nmm"
  }
  assert {
    condition     = startswith(aws_db_instance.main.final_snapshot_identifier, "nmm-db-final-") && aws_db_instance.main.final_snapshot_identifier != "nmm-db-final-"
    error_message = "마지막 스냅샷 이름에 무작위 접미사 (두 번째 destroy 충돌 방지)"
  }
  assert {
    condition     = random_password.db.length == 32 && random_password.db.special == true && random_password.db.override_special == "-_"
    error_message = "비밀번호에 주소를 깨는 특수문자(@ / : #)가 들어가지 않게"
  }
  assert {
    condition     = aws_secretsmanager_secret.db.name == "nmm/db" && aws_secretsmanager_secret.db.recovery_window_in_days == 0
    error_message = "비밀 nmm/db는 지우면 바로 사라져야 다시 만들 수 있다"
  }
  assert {
    condition     = jsondecode(aws_secretsmanager_secret_version.db.secret_string).username == "nmm"
    error_message = "비밀 JSON에 username"
  }
  assert {
    condition = (
      aws_elasticache_replication_group.main.engine == "redis" &&
      aws_elasticache_replication_group.main.node_type == "cache.t4g.micro" &&
      aws_elasticache_replication_group.main.num_cache_clusters == 1 &&
      aws_elasticache_replication_group.main.transit_encryption_enabled == true &&
      aws_elasticache_replication_group.main.automatic_failover_enabled == false
    )
    error_message = "Redis는 cache.t4g.micro 1대, 전송 암호화"
  }
  assert {
    condition     = toset(aws_db_subnet_group.main.subnet_ids) == toset([aws_subnet.data["a"].id, aws_subnet.data["c"].id])
    error_message = "RDS는 데이터 서브넷에"
  }
}
