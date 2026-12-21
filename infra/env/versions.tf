terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # 값은 init 때 넣는다 (infra/README.md 2단계)
  backend "s3" {}
}

provider "aws" {
  region = "ap-northeast-2"

  default_tags {
    tags = {
      Project   = "nmm"
      Env       = "demo"
      ManagedBy = "terraform"
    }
  }
}
