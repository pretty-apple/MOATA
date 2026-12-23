terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "~> 2.17"
    }
    kubectl = {
      source  = "alekc/kubectl" # plan 때 CRD를 요구하지 않아 CRD 설치와 같은 apply에 넣을 수 있다
      version = "~> 2.1"
    }
  }

  # 값은 init 때 넣는다 (infra/README.md 5단계)
  backend "s3" {}
}

provider "aws" {
  region = local.region

  default_tags {
    tags = {
      Project   = "nmm"
      Env       = "demo"
      ManagedBy = "terraform"
    }
  }
}

# kubectl·helm 모두 aws CLI로 토큰을 받는다 (인프라 담당의 관리자 접근 항목)
locals {
  kube_exec = {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", local.env.cluster_name, "--region", local.region]
  }
}

provider "helm" {
  kubernetes {
    host                   = local.env.cluster_endpoint
    cluster_ca_certificate = base64decode(local.env.cluster_ca)
    exec {
      api_version = local.kube_exec.api_version
      command     = local.kube_exec.command
      args        = local.kube_exec.args
    }
  }
}

provider "kubectl" {
  host                   = local.env.cluster_endpoint
  cluster_ca_certificate = base64decode(local.env.cluster_ca)
  load_config_file       = false
  exec {
    api_version = local.kube_exec.api_version
    command     = local.kube_exec.command
    args        = local.kube_exec.args
  }
}
