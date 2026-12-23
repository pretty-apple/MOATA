resource "aws_security_group" "alb" {
  name        = "nmm-sg-alb"
  description = "ALB: internet 80/443"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "node" {
  name        = "nmm-sg-node"
  description = "EKS system and app nodes"
  vpc_id      = aws_vpc.main.id
}

# 부하 발생기는 퍼블릭 서브넷(공인 IP)에 있으므로 인터넷에서 들어오는 규칙을 두지 않는다
resource "aws_security_group" "loadgen" {
  name        = "nmm-sg-loadgen"
  description = "k6 load generator nodes"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "data" {
  name        = "nmm-sg-data"
  description = "RDS and Redis"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_ingress_rule" "alb" {
  for_each          = toset(["80", "443"])
  security_group_id = aws_security_group.alb.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = tonumber(each.key)
  to_port           = tonumber(each.key)
}

resource "aws_vpc_security_group_ingress_rule" "node_from_alb" {
  for_each                     = toset(["8000", "8001"]) # api, realtime (대상 유형 ip라 파드로 바로 온다)
  security_group_id            = aws_security_group.node.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = tonumber(each.key)
  to_port                      = tonumber(each.key)
}

resource "aws_vpc_security_group_ingress_rule" "node_self" {
  security_group_id            = aws_security_group.node.id
  referenced_security_group_id = aws_security_group.node.id
  ip_protocol                  = "-1"
}

resource "aws_vpc_security_group_ingress_rule" "node_from_loadgen" {
  for_each = {
    dns_tcp = { protocol = "tcp", port = 53 } # CoreDNS
    dns_udp = { protocol = "udp", port = 53 }
    prom    = { protocol = "tcp", port = 9090 } # k6 결과를 Prometheus로
  }
  security_group_id            = aws_security_group.node.id
  referenced_security_group_id = aws_security_group.loadgen.id
  ip_protocol                  = each.value.protocol
  from_port                    = each.value.port
  to_port                      = each.value.port
}

resource "aws_vpc_security_group_ingress_rule" "loadgen_from_node" {
  security_group_id            = aws_security_group.loadgen.id
  referenced_security_group_id = aws_security_group.node.id
  ip_protocol                  = "tcp"
  from_port                    = 6565 # k6-operator가 러너에 시작 신호를 보낸다
  to_port                      = 6565
}

resource "aws_vpc_security_group_ingress_rule" "data_from_node" {
  for_each                     = toset(["5432", "6379"]) # Postgres, Redis
  security_group_id            = aws_security_group.data.id
  referenced_security_group_id = aws_security_group.node.id
  ip_protocol                  = "tcp"
  from_port                    = tonumber(each.key)
  to_port                      = tonumber(each.key)
}

resource "aws_vpc_security_group_egress_rule" "all" {
  for_each = {
    alb     = aws_security_group.alb.id
    node    = aws_security_group.node.id
    loadgen = aws_security_group.loadgen.id
    data    = aws_security_group.data.id
  }
  security_group_id = each.value
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}
