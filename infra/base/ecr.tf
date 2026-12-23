resource "aws_ecr_repository" "services" {
  name         = "nmm-services"
  force_delete = true # 프로젝트가 끝나면 base를 통째로 지운다
}

resource "aws_ecr_lifecycle_policy" "services" {
  repository = aws_ecr_repository.services.name
  policy = jsonencode({
    rules = [{
      # env를 다시 만들 때 쓰는 이미지. 앞 순위 규칙에 걸린 이미지는 뒤 규칙이 지우지 못한다
      rulePriority = 1
      description  = "bootstrap 태그는 지우지 않는다"
      selection = {
        tagStatus     = "tagged"
        tagPrefixList = ["bootstrap"]
        countType     = "imageCountMoreThan"
        countNumber   = 1
      }
      action = { type = "expire" }
      }, {
      rulePriority = 2
      description  = "최근 10개만 남긴다"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}
