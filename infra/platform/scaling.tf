# HPA가 CPU를 보려면 metrics-server, 대기 인원으로 늘리려면 KEDA

resource "helm_release" "metrics_server" {
  name       = "metrics-server"
  namespace  = "kube-system"
  repository = "https://kubernetes-sigs.github.io/metrics-server/"
  chart      = "metrics-server"
  version    = "3.14.0" # 2026-12-21 기준 최신

  values = [yamlencode({ tolerations = local.system_tolerations, nodeSelector = local.system_node_selector })]
}

resource "helm_release" "keda" {
  name             = "keda"
  namespace        = "keda"
  create_namespace = true
  repository       = "https://kedacore.github.io/charts"
  chart            = "keda"
  version          = "2.21.2" # 2026-12-21 기준 최신

  values = [yamlencode({ tolerations = local.system_tolerations, nodeSelector = local.system_node_selector })]
}

# shortcut: 매칭 워커는 대기 풀 전체를 한 번에 보므로 2대가 되면 같은 사람을 두 조에 넣는다. 지역별로 나누면 maxReplicaCount를 올린다
resource "kubectl_manifest" "worker_scaler" {
  yaml_body = yamlencode({
    apiVersion = "keda.sh/v1alpha1"
    kind       = "ScaledObject"
    metadata   = { name = "worker-match", namespace = "nmm" }
    spec = {
      scaleTargetRef  = { name = "worker-match" }
      minReplicaCount = 1
      maxReplicaCount = 1
      triggers = [{
        type = "prometheus"
        metadata = {
          serverAddress = "http://prometheus-operated.monitoring:9090"
          query         = "max(nmm_pool_waiting)"
          threshold     = "5000" # 워커 한 대가 맡을 대기 인원
        }
      }]
    }
  })
  wait       = true # finalizer가 풀릴 때까지 (컨트롤러가 지워지기 전에)
  depends_on = [helm_release.keda, helm_release.monitoring]
}
