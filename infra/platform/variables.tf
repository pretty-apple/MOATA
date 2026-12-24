variable "state_bucket" {
  description = "Terraform 상태 버킷 (nmm-tfstate-<계정ID>). env 출력을 여기서 읽는다"
  type        = string
}

variable "kakao_app_id" {
  description = "카카오 개발자 콘솔의 앱 ID. 로그인 토큰이 우리 앱 것인지 확인할 때 쓴다 (비밀 아님)"
  type        = string
  default     = ""
}

variable "osrm_host" {
  description = "길찾기(OSRM) 서버 주소. 기본값은 공개 데모 서버라 많이 부르면 막힌다. 직접 띄우면 바꾼다"
  type        = string
  default     = "https://router.project-osrm.org"
}
