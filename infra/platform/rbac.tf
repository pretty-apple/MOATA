# 팀원(쿠버네티스 그룹 nmm-team)이 하는 것: nmm 보기(env 층 접근 정책) + 부하 테스트 실행 + Grafana 포트 포워드

locals {
  team_rules = {
    loadtest = [
      { apiGroups = ["k6.io"], resources = ["testruns"], verbs = ["create", "delete", "get", "list", "watch"] },
      { apiGroups = [""], resources = ["configmaps"], verbs = ["create", "delete", "get", "list", "update", "patch"] }, # k6 스크립트
      { apiGroups = [""], resources = ["pods", "pods/log"], verbs = ["get", "list", "watch"] },
    ]
    monitoring = [
      { apiGroups = [""], resources = ["pods", "services"], verbs = ["get", "list"] },
      { apiGroups = [""], resources = ["pods/portforward"], verbs = ["create"] },
    ]
  }
}

resource "kubectl_manifest" "team_role" {
  for_each = local.team_rules
  yaml_body = yamlencode({
    apiVersion = "rbac.authorization.k8s.io/v1"
    kind       = "Role"
    metadata   = { name = "nmm-team", namespace = each.key }
    rules      = each.value
  })
  depends_on = [kubectl_manifest.namespace]
}

resource "kubectl_manifest" "team_binding" {
  for_each = local.team_rules
  yaml_body = yamlencode({
    apiVersion = "rbac.authorization.k8s.io/v1"
    kind       = "RoleBinding"
    metadata   = { name = "nmm-team", namespace = each.key }
    roleRef    = { apiGroup = "rbac.authorization.k8s.io", kind = "Role", name = "nmm-team" }
    subjects   = [{ apiGroup = "rbac.authorization.k8s.io", kind = "Group", name = "nmm-team" }]
  })
  depends_on = [kubectl_manifest.team_role]
}
