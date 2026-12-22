variable "state_bucket" {
  description = "Terraform 상태 버킷 (nmm-tfstate-<계정ID>). env 출력을 여기서 읽는다"
  type        = string
}

variable "kakao_app_id" {
  description = "카카오 개발자 콘솔의 앱 ID. 로그인 토큰이 우리 앱 것인지 확인할 때 쓴다 (비밀 아님)"
  type        = string
  default     = ""
}

variable "loadtest_auth" {
  description = "k6용 가짜 로그인(/api/auth/loadtest). 공개 주소에서 누구나 토큰을 만들 수 있게 되므로 부하 테스트 주간에만 켠다"
  type        = bool
  default     = false
}
