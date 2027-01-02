# EKS 클러스터와 시스템 노드. 앱·부하 발생기 노드는 platform 층의 Karpenter가 필요할 때 만든다.

locals {
  app_subnet_ids = [for s in aws_subnet.app : s.id]
  assume = {
    eks = jsonencode({
      Version   = "2012-10-17"
      Statement = [{ Effect = "Allow", Principal = { Service = "eks.amazonaws.com" }, Action = ["sts:AssumeRole", "sts:TagSession"] }]
    })
    ec2 = jsonencode({
      Version   = "2012-10-17"
      Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
    })
    pod = jsonencode({
      Version   = "2012-10-17"
      Statement = [{ Effect = "Allow", Principal = { Service = "pods.eks.amazonaws.com" }, Action = ["sts:AssumeRole", "sts:TagSession"] }]
    })
  }
}

resource "aws_iam_role" "cluster" {
  name               = "nmm-eks-cluster"
  assume_role_policy = local.assume.eks
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "main" {
  name     = "nmm"
  version  = var.kubernetes_version
  role_arn = aws_iam_role.cluster.arn

  vpc_config {
    subnet_ids              = local.app_subnet_ids
    endpoint_public_access  = true # 팀원·CI가 kubectl로 붙는다 (인증은 IAM)
    endpoint_private_access = true
  }

  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = false # 관리자는 아래 접근 항목으로만
  }

  depends_on = [aws_iam_role_policy_attachment.cluster]
}

# 시스템 노드와 Karpenter 노드가 같이 쓰는 역할
resource "aws_iam_role" "node" {
  name               = "nmm-eks-node"
  assume_role_policy = local.assume.ec2
}

resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
    "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
    "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
    "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore", # SSH 없이 노드에 들어갈 때
  ])
  role       = aws_iam_role.node.name
  policy_arn = each.value
}

# 시작 템플릿에 보안 그룹을 적으면 EKS가 클러스터 보안 그룹을 자동으로 붙이지 않으므로 둘 다 적는다
resource "aws_launch_template" "system" {
  name                   = "nmm-system"
  vpc_security_group_ids = [aws_security_group.node.id, aws_eks_cluster.main.vpc_config[0].cluster_security_group_id]
}

resource "aws_eks_node_group" "system" {
  cluster_name    = aws_eks_cluster.main.name
  node_group_name = "nmm-system"
  node_role_arn   = aws_iam_role.node.arn
  subnet_ids      = local.app_subnet_ids
  instance_types  = ["m6i.large"] # t3는 CPU 크레딧이 떨어지면 느려진다
  capacity_type   = "ON_DEMAND"

  scaling_config {
    desired_size = 2
    min_size     = 2
    max_size     = 2
  }

  launch_template {
    id      = aws_launch_template.system.id
    version = aws_launch_template.system.latest_version
  }

  # 컨트롤러·관측 도구만. 앱은 Karpenter 노드로 가고, api와 realtime만 여기에도 뜬다
  taint {
    key    = "CriticalAddonsOnly"
    value  = "true"
    effect = "NO_SCHEDULE"
  }

  depends_on = [aws_iam_role_policy_attachment.node]
}

resource "aws_iam_role" "ebs_csi" {
  name               = "nmm-ebs-csi"
  assume_role_policy = local.assume.pod
}

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  role       = aws_iam_role.ebs_csi.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
}

resource "aws_eks_addon" "this" {
  for_each     = toset(["vpc-cni", "coredns", "kube-proxy", "eks-pod-identity-agent", "aws-ebs-csi-driver"])
  cluster_name = aws_eks_cluster.main.name
  addon_name   = each.key

  dynamic "pod_identity_association" {
    for_each = each.key == "aws-ebs-csi-driver" ? [1] : []
    content {
      role_arn        = aws_iam_role.ebs_csi.arn
      service_account = "ebs-csi-controller-sa"
    }
  }

  depends_on = [aws_eks_node_group.system] # coredns·EBS CSI는 올라갈 노드가 있어야 준비된다
}

locals {
  access = {
    admin  = { principal = var.admin_principal_arn, policy = "AmazonEKSClusterAdminPolicy", namespaces = null, groups = null }
    deploy = { principal = local.base.deploy_role_arn, policy = "AmazonEKSEditPolicy", namespaces = ["nmm"], groups = null }
    team   = { principal = local.base.team_role_arn, policy = "AmazonEKSViewPolicy", namespaces = ["nmm"], groups = ["nmm-team"] }
  }
}

resource "aws_eks_access_entry" "this" {
  for_each          = local.access
  cluster_name      = aws_eks_cluster.main.name
  principal_arn     = each.value.principal
  kubernetes_groups = each.value.groups # nmm-team: 포트 포워드 Role이 묶인다 (platform 층)
}

resource "aws_eks_access_policy_association" "this" {
  for_each      = local.access
  cluster_name  = aws_eks_cluster.main.name
  principal_arn = aws_eks_access_entry.this[each.key].principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/${each.value.policy}"

  access_scope {
    type       = each.value.namespaces == null ? "cluster" : "namespace"
    namespaces = each.value.namespaces
  }
}
