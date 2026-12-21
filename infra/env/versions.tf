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

  # 값은 init 때 넣는다: terraform init -backend-config=../backend.hcl -backend-config="key=env/terraform.tfstate"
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
