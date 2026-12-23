locals {
  azs = { a = "ap-northeast-2a", c = "ap-northeast-2c" }
  subnets = {
    public = { a = "10.0.0.0/24", c = "10.0.1.0/24" }
    app    = { a = "10.0.16.0/20", c = "10.0.32.0/20" } # 작업이 많이 떠도 IP가 모자라지 않게 넓게
    data   = { a = "10.0.100.0/24", c = "10.0.101.0/24" }
  }
}

resource "aws_vpc" "main" {
  cidr_block           = "10.0.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "nmm-vpc" }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "nmm-igw" }
}

resource "aws_subnet" "public" {
  for_each                = local.azs
  vpc_id                  = aws_vpc.main.id
  availability_zone       = each.value
  cidr_block              = local.subnets.public[each.key]
  map_public_ip_on_launch = true
  # elb: ALB를 둘 곳, nmm/loadgen: Karpenter 부하 발생기 노드를 둘 곳(공인 IP로 바로 나가 NAT를 거치지 않음)
  tags = { Name = "nmm-public-${each.key}", "kubernetes.io/role/elb" = "1", "nmm/loadgen" = "true" }
}

resource "aws_subnet" "app" {
  for_each          = local.azs
  vpc_id            = aws_vpc.main.id
  availability_zone = each.value
  cidr_block        = local.subnets.app[each.key]
  tags              = { Name = "nmm-app-${each.key}", "karpenter.sh/discovery" = "nmm" }
}

resource "aws_subnet" "data" {
  for_each          = local.azs
  vpc_id            = aws_vpc.main.id
  availability_zone = each.value
  cidr_block        = local.subnets.data[each.key]
  tags              = { Name = "nmm-data-${each.key}" }
}

# shortcut: NAT 하나(2a)라 2a가 멈추면 앱이 바깥으로 못 나간다, 실서비스면 AZ마다 하나
resource "aws_eip" "nat" {
  count  = 1
  domain = "vpc"
  tags   = { Name = "nmm-nat" }
}

resource "aws_nat_gateway" "main" {
  count         = 1
  allocation_id = aws_eip.nat[0].id
  subnet_id     = aws_subnet.public["a"].id
  tags          = { Name = "nmm-nat" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "nmm-rt-public" }
}

resource "aws_route" "public_internet" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.main.id
}

resource "aws_route_table" "app" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "nmm-rt-app" }
}

resource "aws_route" "app_nat" {
  route_table_id         = aws_route_table.app.id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.main[0].id
}

# 데이터 서브넷은 VPC 안에서만 통한다
resource "aws_route_table" "data" {
  vpc_id = aws_vpc.main.id
  tags   = { Name = "nmm-rt-data" }
}

resource "aws_route_table_association" "public" {
  for_each       = aws_subnet.public
  subnet_id      = each.value.id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table_association" "app" {
  for_each       = aws_subnet.app
  subnet_id      = each.value.id
  route_table_id = aws_route_table.app.id
}

resource "aws_route_table_association" "data" {
  for_each       = aws_subnet.data
  subnet_id      = each.value.id
  route_table_id = aws_route_table.data.id
}

# ECR 이미지 층은 S3에서 받는다. 게이트웨이 엔드포인트는 무료라 NAT 데이터 요금을 줄인다
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.main.id
  service_name      = "com.amazonaws.ap-northeast-2.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.app.id]
}
