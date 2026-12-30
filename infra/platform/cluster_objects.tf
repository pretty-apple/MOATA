# 앱이 쓰는 클러스터 객체. CI(배포 역할)는 Deployment·Service·HPA·PDB만 만들 수 있어서 이것들은 여기 둔다.

resource "kubectl_manifest" "namespace" {
  for_each = {
    nmm        = { "elbv2.k8s.aws/pod-readiness-gate-inject" = "enabled" } # 새 파드가 ALB에서 건강해진 뒤에 옛 파드를 내린다
    loadtest   = {}
    monitoring = {}
  }
  yaml_body = yamlencode({
    apiVersion = "v1"
    kind       = "Namespace"
    metadata   = { name = each.key, labels = each.value }
  })
}

resource "kubectl_manifest" "config" {
  yaml_body = yamlencode({
    apiVersion = "v1"
    kind       = "ConfigMap"
    metadata   = { name = "nmm-config", namespace = "nmm" }
    data = {
      DB_HOST          = local.env.db_host
      DB_PORT          = "5432"
      DB_NAME          = "nmm"
      REDIS_URL        = local.env.redis_url
      KAKAO_APP_ID     = var.kakao_app_id
      DOCUMENTS_BUCKET = local.env.documents_bucket
      OSRM_HOST        = var.osrm_host
      VOICE_MODEL_ID   = local.voice_profile
      SHARE_PAGE_URL   = "${local.env.api_url}/admin/share.html"
    }
  })
  depends_on = [kubectl_manifest.namespace]
}

resource "kubectl_manifest" "tgb" {
  for_each = {
    api      = { port = 8000, arn = local.env.tg_api_arn }
    realtime = { port = 8001, arn = local.env.tg_realtime_arn }
  }
  yaml_body = yamlencode({
    apiVersion = "elbv2.k8s.aws/v1beta1"
    kind       = "TargetGroupBinding"
    metadata   = { name = each.key, namespace = "nmm" }
    spec = {
      serviceRef     = { name = each.key, port = each.value.port }
      targetGroupARN = each.value.arn
      targetType     = "ip"
    }
  })
  wait       = true # finalizer가 풀릴 때까지 (컨트롤러가 지워지기 전에)
  depends_on = [helm_release.lb_controller, kubectl_manifest.namespace]
}

resource "kubectl_manifest" "secret_store" {
  yaml_body = yamlencode({
    apiVersion = "external-secrets.io/v1"
    kind       = "SecretStore"
    metadata   = { name = "aws", namespace = "nmm" }
    spec       = { provider = { aws = { service = "SecretsManager", region = local.region } } } # 인증은 Pod Identity
  })
  depends_on = [helm_release.external_secrets, kubectl_manifest.namespace]
}

resource "kubectl_manifest" "db_secret" {
  yaml_body = yamlencode({
    apiVersion = "external-secrets.io/v1"
    kind       = "ExternalSecret"
    metadata   = { name = "nmm-db", namespace = "nmm" }
    spec = {
      refreshInterval = "1h"
      secretStoreRef  = { name = "aws", kind = "SecretStore" }
      target          = { name = "nmm-db" }
      data = [
        { secretKey = "DB_USER", remoteRef = { key = "nmm/db", property = "username" } },
        { secretKey = "DB_PASSWORD", remoteRef = { key = "nmm/db", property = "password" } },
      ]
    }
  })
  depends_on = [kubectl_manifest.secret_store]
}

resource "kubectl_manifest" "app_secret" {
  yaml_body = yamlencode({
    apiVersion = "external-secrets.io/v1"
    kind       = "ExternalSecret"
    metadata   = { name = "nmm-app", namespace = "nmm" }
    spec = {
      refreshInterval = "1h" # 콘솔에서 외부 API 키를 채우면 1시간 안에 들어온다 (파드는 다시 띄워야 읽는다)
      secretStoreRef  = { name = "aws", kind = "SecretStore" }
      target          = { name = "nmm-app" }
      # 칸을 모두 가져와 대문자 이름으로 넣는다. 하나씩 적으면 콘솔에 없는 칸 하나 때문에 전체 갱신이 멈춘다
      dataFrom = [{
        extract = { key = "nmm/app" }
        rewrite = [{ transform = { template = "{{ .value | upper }}" } }]
      }]
    }
  })
  depends_on = [kubectl_manifest.secret_store]
}
