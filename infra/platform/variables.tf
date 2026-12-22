variable "state_bucket" {
  description = "Terraform 상태 버킷 (nmm-tfstate-<계정ID>). env 출력을 여기서 읽는다"
  type        = string
}
