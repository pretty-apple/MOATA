mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/nmm-platform-test" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:ap-northeast-2:111111111111:nmm-karpenter", url = "https://sqs.ap-northeast-2.amazonaws.com/111111111111/nmm-karpenter" }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }
}
mock_provider "helm" {}
mock_provider "kubectl" {}

override_data {
  target = data.terraform_remote_state.env
  values = {
    outputs = {
      vpc_id           = "vpc-1"
      cluster_name     = "nmm"
      cluster_endpoint = "https://example.eks.amazonaws.com"
      cluster_ca       = "Y2E="
      cluster_sg_id    = "sg-cluster"
      node_role_arn    = "arn:aws:iam::111111111111:role/nmm-eks-node"
      node_role_name   = "nmm-eks-node"
      node_sg_id       = "sg-node"
      loadgen_sg_id    = "sg-loadgen"
      tg_api_arn       = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-api/1"
      tg_realtime_arn  = "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-realtime/2"
      alerts_topic_arn = "arn:aws:sns:ap-northeast-2:111111111111:nmm-alerts"
      db_secret_arn    = "arn:aws:secretsmanager:ap-northeast-2:111111111111:secret:nmm/db-abc"
      db_host          = "nmm-db.abc.ap-northeast-2.rds.amazonaws.com"
      redis_url        = "rediss://nmm-redis.abc.cache.amazonaws.com:6379/0"
      documents_bucket = "nmm-documents-test"
      api_url          = "https://api.example.com"
    }
  }
}

variables {
  state_bucket = "nmm-tfstate-test"
}

run "charts" {
  command = apply

  assert {
    condition     = alltrue([for r in [helm_release.lb_controller, helm_release.external_secrets, helm_release.karpenter] : r.version != "" && r.version != null])
    error_message = "차트 버전은 고정한다"
  }
  assert {
    condition     = alltrue([for r in [helm_release.lb_controller, helm_release.external_secrets, helm_release.karpenter] : strcontains(join("", r.values), "CriticalAddonsOnly")])
    error_message = "공통 도구는 시스템 노드(CriticalAddonsOnly taint)에 올라간다"
  }
  assert {
    condition     = yamldecode(helm_release.karpenter.values[0]).settings.interruptionQueue == "nmm-karpenter" && yamldecode(helm_release.karpenter.values[0]).settings.clusterName == "nmm"
    error_message = "Karpenter는 클러스터 nmm, Spot 중단 큐 nmm-karpenter"
  }
  assert {
    condition     = toset([for a in aws_eks_pod_identity_association.this : "${a.namespace}/${a.service_account}"]) == toset(["kube-system/aws-load-balancer-controller", "external-secrets/external-secrets", "kube-system/karpenter", "nmm/api"])
    error_message = "LB 컨트롤러, External Secrets, Karpenter, api는 Pod Identity로 AWS를 부른다"
  }
  assert {
    condition     = yamldecode(helm_release.lb_controller.values[0]).enableServiceMutatorWebhook == false
    error_message = "LB 컨트롤러가 뜨기 전에 다른 차트가 Service를 만들어도 거절되지 않아야 한다"
  }
  assert {
    condition     = helm_release.k6_operator.create_namespace == true && yamldecode(helm_release.k6_operator.values[0]).namespace.create == false
    error_message = "k6-operator 네임스페이스는 Helm만 만든다 (차트도 만들면 충돌)"
  }
}

run "karpenter" {
  command = apply

  assert {
    condition = (
      yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec.subnetSelectorTerms[0].tags["nmm/loadgen"] == "true" &&
      yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec.associatePublicIPAddress == true &&
      toset([for t in yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec.securityGroupSelectorTerms : t.id]) == toset(["sg-loadgen", "sg-cluster"])
    )
    error_message = "부하 발생기는 퍼블릭 서브넷, 공인 IP(NAT 우회), nmm-sg-loadgen + 클러스터 SG"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.nodeclass["app"].yaml_body).spec.subnetSelectorTerms[0].tags["karpenter.sh/discovery"] == "nmm" &&
      toset([for t in yamldecode(kubectl_manifest.nodeclass["app"].yaml_body).spec.securityGroupSelectorTerms : t.id]) == toset(["sg-node", "sg-cluster"]) &&
      yamldecode(kubectl_manifest.nodeclass["app"].yaml_body).spec.role == "nmm-eks-node"
    )
    error_message = "앱 노드는 앱 서브넷, nmm-sg-node + 클러스터 SG, 노드 역할 nmm-eks-node"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.nodepool["app"].yaml_body).spec.limits.cpu == "96" && yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.limits.cpu == "64"
    error_message = "비용 상한: app 96 vCPU, loadgen 64 vCPU"
  }
  assert {
    condition = alltrue([for k in ["app", "loadgen"] :
      yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.disruption.consolidationPolicy == "WhenEmptyOrUnderutilized" &&
      yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.disruption.consolidateAfter == "10m" &&
      yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.template.metadata.labels["nmm/pool"] == k
    ])
    error_message = "테스트가 끝나고 10분 뒤 노드를 모아 줄인다, 풀 라벨 nmm/pool"
  }
  assert {
    condition = (
      one([for r in yamldecode(kubectl_manifest.nodepool["app"].yaml_body).spec.template.spec.requirements : r.values if r.key == "karpenter.sh/capacity-type"]) == ["spot", "on-demand"] &&
      one([for r in yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.template.spec.requirements : r.values if r.key == "karpenter.sh/capacity-type"]) == ["spot"] &&
      alltrue([for k in ["app", "loadgen"] : one([for r in yamldecode(kubectl_manifest.nodepool[k].yaml_body).spec.template.spec.requirements : r.values if r.key == "kubernetes.io/arch"]) == ["amd64"]])
    )
    error_message = "app은 Spot 먼저(없으면 온디맨드), loadgen은 Spot만, 둘 다 x86"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.template.spec.taints[0].key == "nmm/loadgen"
    error_message = "부하 발생기 노드에는 k6만 올라간다"
  }
  assert {
    condition     = one([for r in yamldecode(kubectl_manifest.nodepool["loadgen"].yaml_body).spec.template.spec.requirements : r.values if r.key == "karpenter.k8s.aws/instance-category"]) == ["c", "m", "r"]
    error_message = "부하 발생기는 c·m·r: WebSocket이 많은 단계는 연결마다 메모리를 먹어 r이 싸다"
  }
  assert {
    condition     = !contains(keys(yamldecode(kubectl_manifest.nodeclass["loadgen"].yaml_body).spec), "userData")
    error_message = "포트 범위는 파드 네트워크 네임스페이스 값이라 노드 userData가 아니라 TestRun sysctl로 넓힌다"
  }
  assert {
    condition     = aws_sqs_queue.karpenter.name == "nmm-karpenter" && length(aws_cloudwatch_event_rule.karpenter) == 4 && alltrue([for t in aws_cloudwatch_event_target.karpenter : t.arn == aws_sqs_queue.karpenter.arn])
    error_message = "Spot 중단 알림: SQS 큐 + EventBridge 규칙 4개"
  }
}

run "teardown" {
  command = apply

  assert {
    # wait 없이 지우면 Karpenter가 EC2·인스턴스 프로파일을 치우기 전에 릴리스가 지워진다
    condition     = alltrue(concat([for r in values(kubectl_manifest.nodeclass) : r.wait], [for r in values(kubectl_manifest.nodepool) : r.wait], [for r in values(kubectl_manifest.tgb) : r.wait], [kubectl_manifest.worker_scaler.wait]))
    error_message = "finalizer가 있는 객체는 지울 때 끝날 때까지 기다린다 (wait = true)"
  }
}

run "objects" {
  command = apply

  assert {
    condition     = yamldecode(kubectl_manifest.namespace["nmm"].yaml_body).metadata.labels["elbv2.k8s.aws/pod-readiness-gate-inject"] == "enabled" && toset(keys(kubectl_manifest.namespace)) == toset(["nmm", "loadtest", "monitoring"])
    error_message = "네임스페이스 nmm(ALB 준비 게이트), loadtest, monitoring"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.config.yaml_body).data.DB_HOST == "nmm-db.abc.ap-northeast-2.rds.amazonaws.com" &&
      startswith(yamldecode(kubectl_manifest.config.yaml_body).data.REDIS_URL, "rediss://") &&
      yamldecode(kubectl_manifest.config.yaml_body).data.DB_NAME == "nmm" && yamldecode(kubectl_manifest.config.yaml_body).metadata.name == "nmm-config"
    )
    error_message = "ConfigMap nmm-config: env 출력의 DB·Redis 주소"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.config.yaml_body).data.SHARE_PAGE_URL == "https://api.example.com/admin/share.html"
    error_message = "보호자 공유 페이지는 api 주소의 /admin/share.html"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.tgb["api"].yaml_body).spec.targetGroupARN == "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-api/1" &&
      yamldecode(kubectl_manifest.tgb["api"].yaml_body).spec.serviceRef.name == "api" && yamldecode(kubectl_manifest.tgb["api"].yaml_body).spec.serviceRef.port == 8000 &&
      yamldecode(kubectl_manifest.tgb["realtime"].yaml_body).spec.targetGroupARN == "arn:aws:elasticloadbalancing:ap-northeast-2:111111111111:targetgroup/nmm-tg-realtime/2" &&
      yamldecode(kubectl_manifest.tgb["realtime"].yaml_body).spec.serviceRef.port == 8001
    )
    error_message = "TargetGroupBinding: Service api:8000 → nmm-tg-api, realtime:8001 → nmm-tg-realtime"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.db_secret.yaml_body).spec.target.name == "nmm-db" &&
      toset([for d in yamldecode(kubectl_manifest.db_secret.yaml_body).spec.data : "${d.secretKey}=${d.remoteRef.key}:${d.remoteRef.property}"]) == toset(["DB_USER=nmm/db:username", "DB_PASSWORD=nmm/db:password"])
    )
    error_message = "ExternalSecret: nmm/db의 username·password → Secret nmm-db의 DB_USER·DB_PASSWORD"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.app_secret.yaml_body).spec.target.name == "nmm-app" &&
      yamldecode(kubectl_manifest.app_secret.yaml_body).spec.dataFrom[0].extract.key == "nmm/app" &&
      yamldecode(kubectl_manifest.app_secret.yaml_body).spec.dataFrom[0].rewrite[0].transform.template == "{{ .value | upper }}"
    )
    error_message = "ExternalSecret: nmm/app의 모든 칸 → Secret nmm-app의 대문자 이름 (jwt_secret → JWT_SECRET)"
  }
}

run "voice" {
  command = apply

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.api_voice.policy).Statement[0].Action == "transcribe:StartStreamTranscription" &&
      jsondecode(aws_iam_role_policy.api_voice.policy).Statement[1].Action == "polly:SynthesizeSpeech" &&
      jsondecode(aws_iam_role_policy.api_voice.policy).Statement[2].Action == "bedrock:InvokeModel" &&
      length(jsondecode(aws_iam_role_policy.api_voice.policy).Statement) == 3 &&
      length(jsondecode(aws_iam_role_policy.api_voice.policy).Statement[2].Resource) == 7 &&
      alltrue([for arn in jsondecode(aws_iam_role_policy.api_voice.policy).Statement[2].Resource : endswith(arn, "amazon.nova-lite-v1:0")]) &&
      yamldecode(kubectl_manifest.config.yaml_body).data.VOICE_MODEL_ID == "apac.amazon.nova-lite-v1:0"
    )
    error_message = "api는 음성과 글을 서로 바꾸는 일과 Nova Lite 한 모델만 부른다"
  }
}

run "documents" {
  command = apply

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.api_documents.policy).Statement[0].Resource == "arn:aws:s3:::nmm-documents-test/*" &&
      toset(jsondecode(aws_iam_role_policy.api_documents.policy).Statement[0].Action) == toset(["s3:GetObject", "s3:PutObject"])
    )
    error_message = "api는 서류 버킷의 파일을 올리고 읽기만 한다"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.api_service_account.yaml_body).metadata.name == "api" &&
      yamldecode(kubectl_manifest.api_service_account.yaml_body).metadata.namespace == "nmm" &&
      yamldecode(kubectl_manifest.config.yaml_body).data.DOCUMENTS_BUCKET == "nmm-documents-test"
    )
    error_message = "ServiceAccount api와 ConfigMap의 DOCUMENTS_BUCKET"
  }
}

run "kakao_app_id" {
  command = apply
  variables {
    kakao_app_id = "1234"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.config.yaml_body).data.KAKAO_APP_ID == "1234"
    error_message = "카카오 앱 ID는 ConfigMap nmm-config로 들어간다"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.config.yaml_body).data.OSRM_HOST == "https://router.project-osrm.org"
    error_message = "OSRM_HOST는 비밀이 아니라 ConfigMap nmm-config로 들어간다"
  }
}

run "rbac" {
  command = apply

  assert {
    condition     = keys(kubectl_manifest.team_role) == ["monitoring"] && keys(kubectl_manifest.team_binding) == ["monitoring"]
    error_message = "팀은 loadtest 권한이 없다"
  }
  assert {
    condition     = anytrue([for r in yamldecode(kubectl_manifest.team_role["monitoring"].yaml_body).rules : contains(r.resources, "pods/portforward") && contains(r.verbs, "create")])
    error_message = "팀은 monitoring에서 Grafana로 포트 포워드"
  }
  assert {
    condition     = alltrue([for k, b in kubectl_manifest.team_binding : yamldecode(b.yaml_body).subjects[0].kind == "Group" && yamldecode(b.yaml_body).subjects[0].name == "nmm-team"])
    error_message = "Role은 쿠버네티스 그룹 nmm-team(env 층 접근 항목)에 묶는다"
  }
}

run "observability" {
  command = apply

  assert {
    condition = (
      yamldecode(helm_release.monitoring.values[0]).prometheus.prometheusSpec.retention == "7d" &&
      yamldecode(helm_release.monitoring.values[0]).prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.resources.requests.storage == "50Gi" &&
      yamldecode(helm_release.monitoring.values[0]).prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.storageClassName == "gp3" &&
      yamldecode(kubectl_manifest.gp3.yaml_body).parameters.type == "gp3"
    )
    error_message = "Prometheus 보관 7일, EBS gp3 50GB"
  }
  assert {
    condition     = yamldecode(helm_release.monitoring.values[0]).prometheus.prometheusSpec.enableRemoteWriteReceiver == true
    error_message = "k6 결과를 원격 쓰기로 받는다"
  }
  assert {
    condition     = yamldecode(helm_release.monitoring.values[0]).prometheus.prometheusSpec.resources.limits.memory != null
    error_message = "Prometheus 메모리 상한 (시스템 노드를 잡아먹지 않게)"
  }
  assert {
    condition     = one([for r in yamldecode(helm_release.monitoring.values[0]).alertmanager.config.receivers : r.sns_configs[0].topic_arn if r.name == "sns"]) == "arn:aws:sns:ap-northeast-2:111111111111:nmm-alerts"
    error_message = "Alertmanager는 SNS 주제 nmm-alerts로 보낸다"
  }
  assert {
    condition = (
      strcontains(yamldecode(helm_release.monitoring.values[0]).additionalPrometheusRulesMap.nmm.groups[0].rules[0].expr, "kube_node_labels{label_nmm_pool=\"loadgen\"}") &&
      yamldecode(helm_release.monitoring.values[0]).additionalPrometheusRulesMap.nmm.groups[0].rules[0].for == "2h" &&
      yamldecode(helm_release.monitoring.values[0])["kube-state-metrics"].metricLabelsAllowlist == ["nodes=[nmm/pool]"]
    )
    error_message = "부하 발생기 노드가 2시간 넘게 남으면 알림 (앱 노드는 평소에도 있으므로 제외)"
  }
  assert {
    condition = anytrue([for r in yamldecode(helm_release.monitoring.values[0]).additionalPrometheusRulesMap.nmm.groups[0].rules :
      r.alert == "NmmMapDownload" && r.for == "5m" &&
      r.expr == "kube_pod_init_container_status_ready{namespace=\"nmm\",container=\"map\"} == 0"
    ])
    error_message = "api 파드가 지도 파일을 5분 넘게 받지 못하면 알림"
  }
  assert {
    condition = { for r in yamldecode(helm_release.monitoring.values[0]).additionalPrometheusRulesMap.nmm.groups[0].rules : r.alert => r.for } == {
      NmmExtraNodes = "2h", NmmMapDownload = "5m", NmmAppDown = "5m", NmmCronFailing = "30m", NmmTrafficLost = "30m"
    }
    error_message = "앱·워커 중단, 정기 작업 실패, 교통 끊김을 알린다"
  }
  assert {
    condition = yamldecode(helm_release.monitoring.values[0]).alertmanager.config.route.routes[0].matchers == [
      "alertname =~ \"${join("|", [for r in yamldecode(helm_release.monitoring.values[0]).additionalPrometheusRulesMap.nmm.groups[0].rules : r.alert])}\""
    ]
    error_message = "nmm 규칙만 모두 메일로 간다"
  }
  assert {
    condition     = strcontains(join("", helm_release.monitoring.values), "CriticalAddonsOnly")
    error_message = "관측 도구도 시스템 노드에"
  }
  assert {
    condition = (
      yamldecode(helm_release.monitoring.values[0]).grafana["grafana.ini"]["auth.anonymous"].enabled == true &&
      yamldecode(helm_release.monitoring.values[0]).grafana["grafana.ini"]["auth.anonymous"].org_role == "Viewer" &&
      !can(yamldecode(helm_release.monitoring.values[0]).grafana.ingress) &&
      !can(yamldecode(helm_release.monitoring.values[0]).grafana.service)
    )
    error_message = "Grafana는 로그인 없이 보기만 되고, 클러스터 밖으로 열지 않는다"
  }
  assert {
    condition     = yamldecode(kubectl_manifest.dashboard.yaml_body).metadata.labels.grafana_dashboard == "1" && yamldecode(kubectl_manifest.dashboard.yaml_body).data["loadtest.json"] == file("dashboards/loadtest.json")
    error_message = "대시보드 ConfigMap이 dashboards/loadtest.json을 담는다"
  }
  assert {
    condition     = toset([for a in aws_eks_pod_identity_association.monitoring : "${a.namespace}/${a.service_account}"]) == toset(["monitoring/grafana", "monitoring/alertmanager"])
    error_message = "Grafana(CloudWatch 읽기), Alertmanager(SNS 발행)는 Pod Identity"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.service_monitor["api"].yaml_body).spec.endpoints[0].port == "http" &&
      yamldecode(kubectl_manifest.service_monitor["realtime"].yaml_body).spec.endpoints[0].path == "/metrics" &&
      yamldecode(kubectl_manifest.worker_monitor.yaml_body).spec.podMetricsEndpoints[0].port == "metrics"
    )
    error_message = "api·realtime은 Service 포트 http, worker-match는 파드 포트 metrics(9100)"
  }
}

run "scaling" {
  command = apply

  assert {
    condition     = alltrue([for r in [helm_release.metrics_server, helm_release.keda, helm_release.k6_operator, helm_release.monitoring] : r.version != "" && r.version != null && strcontains(join("", r.values), "CriticalAddonsOnly")])
    error_message = "차트 버전 고정, 시스템 노드에"
  }
  assert {
    # toleration은 "올라가도 된다"일 뿐이라, 노드 선택이 없으면 Karpenter 앱 노드로 샌다
    condition = alltrue([for r in [helm_release.lb_controller, helm_release.external_secrets, helm_release.karpenter, helm_release.metrics_server, helm_release.keda, helm_release.k6_operator, helm_release.monitoring] :
      length(regexall("eks.amazonaws.com/nodegroup", join("", r.values))) == length(regexall("CriticalAddonsOnly", join("", r.values)))
    ])
    error_message = "toleration을 준 곳마다 시스템 노드 그룹 선택(nodeSelector)도 준다"
  }
  assert {
    condition     = yamldecode(helm_release.monitoring.values[0]).prometheus.prometheusSpec.nodeSelector["eks.amazonaws.com/nodegroup"] == "nmm-system"
    error_message = "Prometheus(EBS가 한 AZ에 묶임)는 시스템 노드에 고정"
  }
  assert {
    condition = (
      yamldecode(kubectl_manifest.worker_scaler.yaml_body).spec.minReplicaCount == 1 &&
      yamldecode(kubectl_manifest.worker_scaler.yaml_body).spec.maxReplicaCount == 1 &&
      strcontains(yamldecode(kubectl_manifest.worker_scaler.yaml_body).spec.triggers[0].metadata.query, "nmm_pool_waiting") &&
      yamldecode(kubectl_manifest.worker_scaler.yaml_body).spec.triggers[0].metadata.serverAddress == "http://prometheus-operated.monitoring:9090"
    )
    error_message = "worker-match는 대기 인원으로 늘리는 자리만 두고 지금은 1대 (지역 나누기 전까지)"
  }
}
