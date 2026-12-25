# 인프라 담당이 loadtest 네임스페이스에 TestRun을 만들면 k6-operator가 부하 발생기 노드에 러너를 띄운다
resource "helm_release" "k6_operator" {
  name             = "k6-operator"
  namespace        = "k6-operator-system"
  create_namespace = true
  repository       = "https://grafana.github.io/helm-charts"
  chart            = "k6-operator"
  version          = "4.8.0" # 2026-12-21 기준 최신

  values = [yamlencode({
    namespace    = { create = false } # 위 create_namespace가 만든다
    tolerations  = local.system_tolerations
    nodeSelector = local.system_node_selector
  })]
}
