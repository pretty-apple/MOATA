resource "aws_ecr_repository" "services" {
  name         = "nmm-services"
  force_delete = true # 프로젝트가 끝나면 base를 통째로 지운다
}

resource "aws_ecr_lifecycle_policy" "services" {
  repository = aws_ecr_repository.services.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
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
