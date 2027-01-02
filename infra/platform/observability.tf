# Prometheus + Grafana + Alertmanager. 앱 지표, k6 결과(원격 쓰기), Redis·RDS(CloudWatch)를 대시보드 하나에서 본다.

locals {
  monitoring_roles = {
    grafana      = { policy_arn = "arn:aws:iam::aws:policy/CloudWatchReadOnlyAccess", statement = null }
    alertmanager = { policy_arn = null, statement = { Effect = "Allow", Action = "sns:Publish", Resource = local.env.alerts_topic_arn } }
  }
}

resource "aws_iam_role" "monitoring" {
  for_each           = local.monitoring_roles
  name               = "nmm-${each.key}"
  assume_role_policy = local.pod_assume
}

resource "aws_iam_role_policy_attachment" "grafana" {
  role       = aws_iam_role.monitoring["grafana"].name
  policy_arn = local.monitoring_roles.grafana.policy_arn
}

resource "aws_iam_role_policy" "alertmanager" {
  name   = "publish-alerts"
  role   = aws_iam_role.monitoring["alertmanager"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [local.monitoring_roles.alertmanager.statement] })
}

resource "aws_eks_pod_identity_association" "monitoring" {
  for_each        = local.monitoring_roles
  cluster_name    = local.env.cluster_name
  namespace       = "monitoring"
  service_account = each.key
  role_arn        = aws_iam_role.monitoring[each.key].arn
}

# EKS 기본 StorageClass(gp2)를 쓰지 않고 gp3로
resource "kubectl_manifest" "gp3" {
  yaml_body = yamlencode({
    apiVersion           = "storage.k8s.io/v1"
    kind                 = "StorageClass"
    metadata             = { name = "gp3" }
    provisioner          = "ebs.csi.aws.com"
    parameters           = { type = "gp3" }
    volumeBindingMode    = "WaitForFirstConsumer"
    reclaimPolicy        = "Delete" # PVC를 지우면 EBS도 지운다 (끝낼 때 볼륨이 남지 않게)
    allowVolumeExpansion = true
  })
}

resource "helm_release" "monitoring" {
  name       = "kube-prometheus-stack"
  namespace  = "monitoring"
  repository = "https://prometheus-community.github.io/helm-charts"
  chart      = "kube-prometheus-stack"
  version    = "96.9.1" # 2026-12-21 기준 최신

  values = [yamlencode({
    # EKS는 컨트롤 플레인 지표를 열지 않는다
    kubeControllerManager = { enabled = false }
    kubeScheduler         = { enabled = false }
    kubeEtcd              = { enabled = false }

    prometheusOperator = {
      tolerations       = local.system_tolerations
      nodeSelector      = local.system_node_selector
      admissionWebhooks = { patch = { tolerations = local.system_tolerations, nodeSelector = local.system_node_selector } }
    }
    prometheus = {
      prometheusSpec = {
        tolerations                             = local.system_tolerations
        nodeSelector                            = local.system_node_selector
        retention                               = "7d"
        enableRemoteWriteReceiver               = true # k6가 결과를 밀어 넣는다
        serviceMonitorSelectorNilUsesHelmValues = false
        podMonitorSelectorNilUsesHelmValues     = false
        resources                               = { requests = { cpu = "500m", memory = "2Gi" }, limits = { memory = "4Gi" } }
        storageSpec = {
          volumeClaimTemplate = {
            spec = { storageClassName = "gp3", accessModes = ["ReadWriteOnce"], resources = { requests = { storage = "50Gi" } } }
          }
        }
      }
    }
    "kube-state-metrics" = {
      tolerations           = local.system_tolerations
      nodeSelector          = local.system_node_selector
      metricLabelsAllowlist = ["nodes=[nmm/pool]"] # kube_node_labels에 label_nmm_pool이 생긴다
    }
    alertmanager = {
      serviceAccount   = { name = "alertmanager" }
      alertmanagerSpec = { tolerations = local.system_tolerations, nodeSelector = local.system_node_selector }
      config = {
        # 차트 기본 규칙은 Alertmanager 화면에서만 보고, 메일은 nmm 규칙만
        route = {
          receiver = "null"
          group_by = ["alertname"]
          routes   = [{ matchers = ["alertname =~ \"NmmExtraNodes|NmmMapDownload|NmmAppDown|NmmCronFailing|NmmTrafficLost\""], receiver = "sns" }]
        }
        receivers = [
          { name = "null" },
          { name = "sns", sns_configs = [{ topic_arn = local.env.alerts_topic_arn, sigv4 = { region = local.region }, subject = "nmm 알림" }] },
        ]
      }
    }
    additionalPrometheusRulesMap = {
      nmm = {
        groups = [{
          name = "nmm"
          rules = [{
            alert       = "NmmExtraNodes"
            expr        = "count(kube_node_labels{label_nmm_pool=\"loadgen\"}) > 0"
            for         = "2h"
            labels      = { severity = "warning" }
            annotations = { summary = "부하 발생기 노드가 2시간 넘게 남아 있어요. 끝난 TestRun을 지웠는지 보세요 (kubectl -n loadtest get testrun)." }
            }, {
            alert       = "NmmMapDownload"
            expr        = "kube_pod_init_container_status_ready{namespace=\"nmm\",container=\"map\"} == 0"
            for         = "5m"
            labels      = { severity = "warning" }
            annotations = { summary = "새 api 파드가 지도 파일을 5분 넘게 받지 못해 켜지지 않아요. kubectl -n nmm logs {{ $labels.pod }} -c map 으로 까닭을 보세요." }
            }, {
            alert       = "NmmAppDown"
            expr        = "kube_deployment_status_replicas_available{namespace=\"nmm\"} == 0"
            for         = "5m"
            labels      = { severity = "critical" }
            annotations = { summary = "{{ $labels.deployment }}가 5분 넘게 한 대도 켜져 있지 않아요. kubectl -n nmm get pods -l app={{ $labels.deployment }} 로 보세요." }
            }, {
            alert       = "NmmCronFailing"
            expr        = "kube_cronjob_status_last_schedule_time{namespace=\"nmm\"} - on(namespace, cronjob) kube_cronjob_status_last_successful_time{namespace=\"nmm\"} > 3600 or (kube_cronjob_status_last_schedule_time{namespace=\"nmm\"} unless on(namespace, cronjob) kube_cronjob_status_last_successful_time{namespace=\"nmm\"})"
            for         = "30m"
            labels      = { severity = "warning" }
            annotations = { summary = "정기 작업 {{ $labels.cronjob }}이 계속 실패해요. kubectl -n nmm get jobs 에서 찾아 로그를 보세요." }
            }, {
            alert       = "NmmTrafficLost"
            expr        = "min(nmm_traffic_links{job=\"api\"}) == 0"
            for         = "30m"
            labels      = { severity = "warning" }
            annotations = { summary = "실시간 교통을 30분 넘게 받지 못해 고정 속도로 길을 찾아요. api 로그의 '교통 정보를 받지 못함'을 보세요." }
          }]
        }]
      }
    }
    grafana = {
      tolerations    = local.system_tolerations
      nodeSelector   = local.system_node_selector
      serviceAccount = { name = "grafana" }
      "grafana.ini"  = { "auth.anonymous" = { enabled = true, org_role = "Viewer" } }
      # 관리자 비밀번호는 차트가 무작위로 만든다: kubectl -n monitoring get secret kube-prometheus-stack-grafana
      additionalDataSources = [{
        name     = "CloudWatch"
        uid      = "cloudwatch"
        type     = "cloudwatch"
        jsonData = { authType = "default", defaultRegion = local.region }
      }]
    }
  })]

  depends_on = [kubectl_manifest.namespace, kubectl_manifest.gp3, aws_eks_pod_identity_association.monitoring]
}

resource "kubectl_manifest" "dashboard" {
  yaml_body = yamlencode({
    apiVersion = "v1"
    kind       = "ConfigMap"
    metadata   = { name = "nmm-loadtest-dashboard", namespace = "monitoring", labels = { grafana_dashboard = "1" } }
    data       = { "loadtest.json" = file("${path.module}/dashboards/loadtest.json") }
  })
  depends_on = [kubectl_manifest.namespace]
}

resource "kubectl_manifest" "service_monitor" {
  for_each = toset(["api", "realtime"])
  yaml_body = yamlencode({
    apiVersion = "monitoring.coreos.com/v1"
    kind       = "ServiceMonitor"
    metadata   = { name = each.key, namespace = "nmm" }
    spec = {
      selector  = { matchLabels = { app = each.key } }
      endpoints = [{ port = "http", path = "/metrics", interval = "15s" }]
    }
  })
  depends_on = [helm_release.monitoring]
}

# worker-match는 Service가 없어서 파드를 바로 긁는다
resource "kubectl_manifest" "worker_monitor" {
  yaml_body = yamlencode({
    apiVersion = "monitoring.coreos.com/v1"
    kind       = "PodMonitor"
    metadata   = { name = "worker-match", namespace = "nmm" }
    spec = {
      selector            = { matchLabels = { app = "worker-match" } }
      podMetricsEndpoints = [{ port = "metrics", interval = "15s" }]
    }
  })
  depends_on = [helm_release.monitoring]
}
