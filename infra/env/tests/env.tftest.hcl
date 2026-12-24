mock_provider "aws" {
  # 가짜 AWS가 만드는 ARN은 형식이 틀려 검사에 걸리므로 진짜 모양을 준다
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:ap-northeast-2:111111111111:nmm-alerts" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:ap-northeast-2:111111111111:secret:nmm/db-abc" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:loadbalancer/app/nmm-alb/1" }
  }
  mock_resource "aws_lb_listener" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:listener/app/nmm-alb/1/2" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-api/3" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/nmm-eks-test" }
  }
  mock_resource "aws_eks_cluster" {
    defaults = {
      arn                   = "arn:aws:eks:ap-northeast-2:111111111111:cluster/nmm"
      certificate_authority = [{ data = "Y2E=" }]
    }
  }
  mock_resource "aws_launch_template" {
    defaults = { id = "lt-0123456789abcdef0", latest_version = 1 }
  }
}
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
      team_role_arn      = "arn:aws:iam::111111111111:role/nmm-team"
      documents_bucket   = "nmm-documents-test"
    }
  }
}

variables {
  state_bucket        = "nmm-tfstate-test"
  alert_email         = "a@example.com"
  kubernetes_version  = "1.35"
  admin_principal_arn = "arn:aws:iam::111111111111:user/infra"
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
    condition     = toset([for r in aws_vpc_security_group_ingress_rule.node_from_alb : r.from_port]) == toset([8000, 8001]) && alltrue([for r in aws_vpc_security_group_ingress_rule.node_from_alb : r.referenced_security_group_id == aws_security_group.alb.id && r.security_group_id == aws_security_group.node.id])
    error_message = "노드는 8000, 8001을 ALB에서 받는다"
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.node_self.ip_protocol == "-1" && aws_vpc_security_group_ingress_rule.node_self.referenced_security_group_id == aws_security_group.node.id
    error_message = "노드끼리(파드끼리)는 모든 포트"
  }
  assert {
    condition     = toset([for r in aws_vpc_security_group_ingress_rule.node_from_loadgen : "${r.ip_protocol}/${r.from_port}"]) == toset(["tcp/53", "udp/53", "tcp/9090"]) && alltrue([for r in aws_vpc_security_group_ingress_rule.node_from_loadgen : r.referenced_security_group_id == aws_security_group.loadgen.id && r.security_group_id == aws_security_group.node.id])
    error_message = "부하 발생기 → 노드는 CoreDNS(53)와 Prometheus 원격 쓰기(9090)만"
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.loadgen_from_node.from_port == 6565 && aws_vpc_security_group_ingress_rule.loadgen_from_node.referenced_security_group_id == aws_security_group.node.id
    error_message = "k6 시작 신호 6565는 노드(k6-operator)에서"
  }
  assert {
    condition     = length([for r in [aws_vpc_security_group_ingress_rule.loadgen_from_node] : r if r.cidr_ipv4 != null]) == 0 && aws_security_group.loadgen.name == "nmm-sg-loadgen"
    error_message = "부하 발생기는 퍼블릭 서브넷에 있어도 인터넷에서 들어오는 규칙이 없다"
  }
  assert {
    condition     = toset([for r in aws_vpc_security_group_ingress_rule.data_from_node : r.from_port]) == toset([5432, 6379]) && alltrue([for r in aws_vpc_security_group_ingress_rule.data_from_node : r.referenced_security_group_id == aws_security_group.node.id && r.security_group_id == aws_security_group.data.id])
    error_message = "데이터는 5432, 6379를 노드에서만 받는다"
  }
}

run "subnet_tags" {
  command = apply

  assert {
    condition     = alltrue([for s in aws_subnet.app : s.tags["karpenter.sh/discovery"] == "nmm"])
    error_message = "Karpenter 앱 노드는 앱 서브넷을 태그로 찾는다"
  }
  assert {
    condition     = alltrue([for s in aws_subnet.public : s.tags["kubernetes.io/role/elb"] == "1" && s.tags["nmm/loadgen"] == "true"])
    error_message = "퍼블릭 서브넷: ALB용 태그와 부하 발생기용 태그"
  }
}

run "load_profile" {
  command = apply

  variables {
    load_profile = "load"
  }

  assert {
    condition     = aws_db_instance.main.instance_class == "db.m7g.large" && aws_elasticache_replication_group.main.node_type == "cache.r7g.large"
    error_message = "load일 때 RDS db.m7g.large, Redis cache.r7g.large"
  }
}

run "bad_profile" {
  command = plan

  variables {
    load_profile = "big"
  }

  expect_failures = [var.load_profile]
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
      aws_secretsmanager_secret.app.name == "nmm/app" && aws_secretsmanager_secret.app.recovery_window_in_days == 0 &&
      toset(keys(jsondecode(aws_secretsmanager_secret_version.app.secret_string))) == toset(["expo_access_token", "jwt_secret", "kakao_rest_api_key"]) &&
      random_password.jwt.length == 48 && random_password.jwt.special == false &&
      jsondecode(aws_secretsmanager_secret_version.app.secret_string).kakao_rest_api_key == ""
    )
    error_message = "비밀 nmm/app: JWT 키만 Terraform이 만들고 카카오·Expo 키는 빈칸 (콘솔에서 채움)"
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

run "eks" {
  command = apply

  assert {
    condition     = aws_eks_cluster.main.name == "nmm" && aws_eks_cluster.main.version == "1.35" && aws_eks_cluster.main.access_config[0].authentication_mode == "API"
    error_message = "클러스터 nmm, 변수로 준 버전, 접근은 접근 항목(API)만"
  }
  assert {
    condition     = toset(aws_eks_cluster.main.vpc_config[0].subnet_ids) == toset([aws_subnet.app["a"].id, aws_subnet.app["c"].id]) && aws_eks_cluster.main.vpc_config[0].endpoint_public_access && aws_eks_cluster.main.vpc_config[0].endpoint_private_access
    error_message = "컨트롤 플레인은 앱 서브넷, 공개+사설 엔드포인트"
  }
  assert {
    condition = (
      tolist(aws_eks_node_group.system.instance_types) == tolist(["m6i.large"]) && aws_eks_node_group.system.capacity_type == "ON_DEMAND" &&
      aws_eks_node_group.system.scaling_config[0].desired_size == 2 && aws_eks_node_group.system.scaling_config[0].min_size == 2 && aws_eks_node_group.system.scaling_config[0].max_size == 2
    )
    error_message = "시스템 노드 m6i.large 온디맨드 2대"
  }
  assert {
    condition     = one(aws_eks_node_group.system.taint).key == "CriticalAddonsOnly" && one(aws_eks_node_group.system.taint).effect == "NO_SCHEDULE"
    error_message = "시스템 노드에는 앱이 올라가지 않는다"
  }
  assert {
    condition     = toset(aws_eks_node_group.system.subnet_ids) == toset([aws_subnet.app["a"].id, aws_subnet.app["c"].id])
    error_message = "시스템 노드는 앱 서브넷 두 AZ에"
  }
  assert {
    condition     = toset(aws_launch_template.system.vpc_security_group_ids) == toset([aws_security_group.node.id, aws_eks_cluster.main.vpc_config[0].cluster_security_group_id])
    error_message = "시스템 노드 보안 그룹: nmm-sg-node + 클러스터 보안 그룹"
  }
  assert {
    condition     = toset(keys(aws_eks_addon.this)) == toset(["vpc-cni", "coredns", "kube-proxy", "eks-pod-identity-agent", "aws-ebs-csi-driver"])
    error_message = "애드온 5개"
  }
  assert {
    condition     = one(aws_eks_addon.this["aws-ebs-csi-driver"].pod_identity_association).service_account == "ebs-csi-controller-sa"
    error_message = "EBS CSI는 Pod Identity로 AWS를 부른다"
  }
}

run "access" {
  command = apply

  assert {
    condition     = endswith(aws_eks_access_policy_association.this["admin"].policy_arn, "/AmazonEKSClusterAdminPolicy") && aws_eks_access_policy_association.this["admin"].access_scope[0].type == "cluster" && aws_eks_access_entry.this["admin"].principal_arn == "arn:aws:iam::111111111111:user/infra"
    error_message = "인프라 담당은 클러스터 관리자"
  }
  assert {
    condition     = endswith(aws_eks_access_policy_association.this["deploy"].policy_arn, "/AmazonEKSEditPolicy") && aws_eks_access_policy_association.this["deploy"].access_scope[0].type == "namespace" && toset(aws_eks_access_policy_association.this["deploy"].access_scope[0].namespaces) == toset(["nmm"]) && aws_eks_access_entry.this["deploy"].principal_arn == "arn:aws:iam::111111111111:role/nmm-github-deploy"
    error_message = "배포 역할은 네임스페이스 nmm에서만 편집"
  }
  assert {
    condition     = endswith(aws_eks_access_policy_association.this["team"].policy_arn, "/AmazonEKSViewPolicy") && aws_eks_access_policy_association.this["team"].access_scope[0].type == "namespace" && toset(aws_eks_access_policy_association.this["team"].access_scope[0].namespaces) == toset(["nmm"]) && toset(aws_eks_access_entry.this["team"].kubernetes_groups) == toset(["nmm-team"])
    error_message = "팀은 nmm 보기 + 쿠버네티스 그룹 nmm-team(부하 테스트·포트 포워드 Role은 platform 층)"
  }
}

run "alb" {
  command = apply

  assert {
    condition     = aws_lb.main.idle_timeout == 300 && aws_lb.main.internal == false && toset(aws_lb.main.subnets) == toset([aws_subnet.public["a"].id, aws_subnet.public["c"].id])
    error_message = "ALB는 공개, 퍼블릭 서브넷, 유휴 300초 (WebSocket이 끊기지 않게)"
  }
  assert {
    condition     = aws_lb_listener.http.default_action[0].type == "redirect" && aws_lb_listener.http.default_action[0].redirect[0].port == "443"
    error_message = "80은 443으로 돌린다"
  }
  assert {
    condition     = aws_lb_listener.https.certificate_arn == "arn:aws:acm:ap-northeast-2:111111111111:certificate/x" && aws_lb_listener.https.default_action[0].fixed_response[0].status_code == "404"
    error_message = "443은 base 인증서, 모르는 경로는 404"
  }
  assert {
    condition = (
      aws_lb_target_group.api.name == "nmm-tg-api" && aws_lb_target_group.api.port == 8000 && aws_lb_target_group.api.target_type == "ip" && aws_lb_target_group.api.health_check[0].path == "/api/health" &&
      aws_lb_target_group.realtime.name == "nmm-tg-realtime" && aws_lb_target_group.realtime.port == 8001 && aws_lb_target_group.realtime.target_type == "ip" && aws_lb_target_group.realtime.health_check[0].path == "/ws-health"
    )
    error_message = "대상 그룹 두 개: api(8000, /api/health), realtime(8001, /ws-health), 둘 다 ip"
  }
  assert {
    condition     = toset(one(aws_lb_listener_rule.api.condition).path_pattern[0].values) == toset(["/api/*", "/webhooks/*", "/admin*"]) && aws_lb_listener_rule.api.action[0].target_group_arn == aws_lb_target_group.api.arn
    error_message = "api 경로 규칙"
  }
  assert {
    condition     = toset(one(aws_lb_listener_rule.realtime.condition).path_pattern[0].values) == toset(["/ws*", "/api/v1/customer/stream", "/api/v1/driver/stream"]) && aws_lb_listener_rule.realtime.action[0].target_group_arn == aws_lb_target_group.realtime.arn
    error_message = "/ws* 와 앱별 stream은 realtime으로"
  }
  assert {
    condition     = aws_lb_listener_rule.realtime.priority < aws_lb_listener_rule.api.priority
    error_message = "/api/v1/*/stream은 /api/* 에도 걸리므로 realtime 규칙이 먼저여야 한다"
  }
  assert {
    condition     = output.documents_bucket == "nmm-documents-test"
    error_message = "platform 층이 읽는 서류 버킷 이름"
  }
  assert {
    condition     = aws_route53_record.api.name == "api.example.com" && length(aws_route53_record.api.alias) == 1
    error_message = "api.<도메인> → ALB 별칭"
  }
  assert {
    condition     = toset([for a in aws_cloudwatch_metric_alarm.api : a.metric_name]) == toset(["HTTPCode_Target_5XX_Count", "HealthyHostCount"])
    error_message = "알람 두 개: 5xx, 건강한 대상 수"
  }
  assert {
    condition     = output.db_host == aws_db_instance.main.address && startswith(output.redis_url, "rediss://") && output.tg_realtime_arn == aws_lb_target_group.realtime.arn && output.cluster_sg_id == aws_eks_cluster.main.vpc_config[0].cluster_security_group_id
    error_message = "platform 층이 읽는 출력"
  }
}
