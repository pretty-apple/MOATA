variable "state_bucket" {
  description = "Terraform 상태 버킷 (nmm-tfstate-<계정ID>). base 출력을 여기서 읽는다"
  type        = string
}

variable "alert_email" {
  description = "알람을 받을 메일"
  type        = string
  sensitive   = true
}

variable "load_profile" {
  description = "데이터 저장소 크기: normal(평소) 또는 load(큰 부하 테스트)"
  type        = string
  default     = "normal"
  validation {
    condition     = contains(["normal", "load"], var.load_profile)
    error_message = "load_profile은 normal 또는 load"
  }
}

variable "kubernetes_version" {
  description = "만드는 날 EKS 표준 지원인 최신 버전 (infra/README.md 4단계의 확인 명령). 연장 지원으로 넘어가면 클러스터 요금이 6배"
  type        = string
}

variable "admin_principal_arn" {
  description = "클러스터 관리자가 될 인프라 담당의 IAM 주체 ARN (aws sts get-caller-identity의 Arn)"
  type        = string
}
