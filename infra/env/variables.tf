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
