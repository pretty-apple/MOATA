variable "github_repo" {
  description = "배포를 허용할 GitHub 저장소. 2026-07-15 이후 만든 저장소는 owner@소유자ID/name@저장소ID"
  type        = string
}

variable "domain_name" {
  description = "산 도메인 (예: example.com). api.<도메인>으로 서비스한다"
  type        = string
}

variable "create_hosted_zone" {
  description = "Route 53에서 도메인을 샀으면 false (영역이 이미 있음). 다른 곳에서 샀으면 true"
  type        = bool
  default     = false
}

variable "alert_email" {
  description = "예산 알림을 받을 메일"
  type        = string
  sensitive   = true
}

variable "monthly_budget_usd" {
  description = "월 예산 (달러)"
  type        = number
  default     = 800
}

variable "team_member_arns" {
  description = "nmm-team 역할을 맡을 IAM 주체 ARN. 비우면 이 계정에서 MFA로 로그인한 누구나"
  type        = list(string)
  default     = []
}
