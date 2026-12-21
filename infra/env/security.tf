resource "aws_security_group" "alb" {
  name        = "nmm-sg-alb"
  description = "ALB: internet 80/443"
  vpc_id      = aws_vpc.main.id
}

resource "aws_security_group" "app" {
  name        = "nmm-sg-app"
  description = "ECS tasks"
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

resource "aws_vpc_security_group_ingress_rule" "app_from_alb" {
  for_each                     = toset(["8000", "8001"]) # api, realtime
  security_group_id            = aws_security_group.app.id
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = tonumber(each.key)
  to_port                      = tonumber(each.key)
}

# 서비스끼리 (예: OSRM 5000)
resource "aws_vpc_security_group_ingress_rule" "app_self" {
  security_group_id            = aws_security_group.app.id
  referenced_security_group_id = aws_security_group.app.id
  ip_protocol                  = "tcp"
  from_port                    = 5000
  to_port                      = 5000
}

resource "aws_vpc_security_group_ingress_rule" "data_from_app" {
  for_each                     = toset(["5432", "6379"]) # Postgres, Redis
  security_group_id            = aws_security_group.data.id
  referenced_security_group_id = aws_security_group.app.id
  ip_protocol                  = "tcp"
  from_port                    = tonumber(each.key)
  to_port                      = tonumber(each.key)
}

resource "aws_vpc_security_group_egress_rule" "all" {
  for_each = {
    alb  = aws_security_group.alb.id
    app  = aws_security_group.app.id
    data = aws_security_group.data.id
  }
  security_group_id = each.value
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}
