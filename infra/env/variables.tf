variable "state_bucket" {
  description = "Terraform 상태 버킷 (nmm-tfstate-<계정ID>). base 출력을 여기서 읽는다"
  type        = string
}

variable "alert_email" {
  description = "알람을 받을 메일"
  type        = string
  sensitive   = true
}
