# base 층(항상 두는 층)의 출력: ECR 주소, 인증서, 도메인 영역
data "terraform_remote_state" "base" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    key    = "base/terraform.tfstate"
    region = "ap-northeast-2"
  }
}

locals {
  base = data.terraform_remote_state.base.outputs
}
