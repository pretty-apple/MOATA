# 평소엔 가장 작게, 큰 부하 테스트 주간에만 load로 올린다 (apply 한 번, 몇 분 끊김)
locals {
  sizes = {
    normal = { db = "db.t4g.micro", cache = "cache.t4g.micro" }
    load   = { db = "db.m7g.large", cache = "cache.r7g.large" }
  }
}

# 비밀번호는 Terraform이 만들어 nmm/db에 넣는다. RDS가 직접 관리하게 하면 자동 교체 때 떠 있는 작업이 옛 비밀번호를 들고 있다.
# 대가: 비밀번호가 Terraform 상태 파일에 남는다 (상태 버킷은 암호화·비공개).
resource "random_password" "db" {
  length           = 32
  special          = true
  override_special = "-_" # @ / : # 는 접속 주소를 깨뜨린다
}

resource "aws_secretsmanager_secret" "db" {
  name                    = "nmm/db"
  recovery_window_in_days = 0 # 기본 7~30일 대기면 env를 지웠다 다시 만들 때 이름이 충돌한다
}

resource "aws_secretsmanager_secret_version" "db" {
  secret_id     = aws_secretsmanager_secret.db.id
  secret_string = jsonencode({ username = "nmm", password = random_password.db.result })
}

# 앱 비밀값 nmm/app. JWT 서명 키만 Terraform이 만든다 (DB 비밀번호와 같은 대가: 상태 파일에 남음).
# 카카오·Expo·지도·공공데이터 같은 외부 API 키는 발급받은 뒤 콘솔에서 채운다 → Terraform 상태에 남지 않게 이후 값은 무시한다.
resource "random_password" "jwt" {
  length  = 48
  special = false
}

resource "aws_secretsmanager_secret" "app" {
  name                    = "nmm/app"
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id     = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({ jwt_secret = random_password.jwt.result, kakao_rest_api_key = "", expo_access_token = "" })
  lifecycle {
    ignore_changes = [secret_string]
  }
}

resource "aws_db_subnet_group" "main" {
  name       = "nmm-db"
  subnet_ids = [for s in aws_subnet.data : s.id]
}

# 고정 이름이면 두 번째 destroy 때 같은 이름의 스냅샷이 이미 있어 실패한다
resource "random_id" "snapshot" {
  byte_length = 4
}

resource "aws_db_instance" "main" {
  identifier                = "nmm-db"
  engine                    = "postgres"
  engine_version            = "16"
  instance_class            = local.sizes[var.load_profile].db
  allocated_storage         = 20
  storage_type              = "gp3"
  storage_encrypted         = true
  db_name                   = "nmm"
  username                  = "nmm"
  password                  = random_password.db.result
  db_subnet_group_name      = aws_db_subnet_group.main.name
  vpc_security_group_ids    = [aws_security_group.data.id]
  multi_az                  = false # shortcut: 단일 AZ라 장애 때 몇 분 멈춘다, 실서비스면 true
  publicly_accessible       = false
  backup_retention_period   = 7
  skip_final_snapshot       = false
  final_snapshot_identifier = "nmm-db-final-${random_id.snapshot.hex}"
  apply_immediately         = true
}

resource "aws_elasticache_subnet_group" "main" {
  name       = "nmm-redis"
  subnet_ids = [for s in aws_subnet.data : s.id]
}

# 대기 풀·임시 확보·이벤트만 담는다. 날아가도 다시 채워지므로 저장(persistence)은 끈다
resource "aws_elasticache_replication_group" "main" {
  replication_group_id       = "nmm-redis"
  description                = "nmm waiting pool and events"
  engine                     = "redis"
  engine_version             = "7.1"
  node_type                  = local.sizes[var.load_profile].cache
  num_cache_clusters         = 1
  automatic_failover_enabled = false
  transit_encryption_enabled = true # 앱은 rediss:// 로 붙는다
  at_rest_encryption_enabled = true
  subnet_group_name          = aws_elasticache_subnet_group.main.name
  security_group_ids         = [aws_security_group.data.id]
  apply_immediately          = true
}
