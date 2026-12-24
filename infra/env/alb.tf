resource "aws_lb" "main" {
  name               = "nmm-alb"
  load_balancer_type = "application"
  internal           = false
  subnets            = [for s in aws_subnet.public : s.id]
  security_groups    = [aws_security_group.alb.id]
  idle_timeout       = 300 # 기본 60초면 조용한 WebSocket이 끊긴다
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = local.base.certificate_arn

  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "application/json"
      message_body = "{\"detail\":\"Not Found\"}"
      status_code  = "404"
    }
  }
}

resource "aws_lb_target_group" "api" {
  name        = "nmm-tg-api"
  port        = 8000
  protocol    = "HTTP"
  target_type = "ip" # 파드 IP로 바로 붙는다 (TargetGroupBinding, platform 층)
  vpc_id      = aws_vpc.main.id

  deregistration_delay = 30

  health_check {
    path                = "/api/health"
    matcher             = "200"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 15
  }
}

resource "aws_lb_target_group" "realtime" {
  name        = "nmm-tg-realtime"
  port        = 8001
  protocol    = "HTTP"
  target_type = "ip"
  vpc_id      = aws_vpc.main.id

  deregistration_delay = 60 # 파드가 내려갈 때 WebSocket에 다시 붙을 시간 (파드 종료 유예와 같게)

  health_check {
    path                = "/ws-health"
    matcher             = "200"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 15
  }
}

# 앱별 stream은 /api/* 에도 걸린다. 이 규칙의 priority가 api보다 작아야 realtime으로 간다
resource "aws_lb_listener_rule" "realtime" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 10

  condition {
    path_pattern {
      values = ["/ws*", "/api/v1/customer/stream", "/api/v1/driver/stream"]
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.realtime.arn
  }
}

# ALB는 경로 앞부분을 떼지 않는다: /api/health 그대로 api에 간다
resource "aws_lb_listener_rule" "api" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 20

  condition {
    path_pattern {
      values = ["/api/*", "/webhooks/*", "/admin*"]
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
}

resource "aws_route53_record" "api" {
  zone_id = local.base.zone_id
  name    = "api.${local.base.domain_name}"
  type    = "A"

  alias {
    name                   = aws_lb.main.dns_name
    zone_id                = aws_lb.main.zone_id
    evaluate_target_health = false
  }
}
