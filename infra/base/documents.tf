# 기사 서류(면허증 등). env를 내려도 남도록 항상 두는 층에 만든다
# force_destroy를 켜지 않는다: 파일이 남아 있으면 destroy가 멈춘다. 프로젝트가 끝나면 버킷을 비우고 지운다
resource "aws_s3_bucket" "documents" {
  bucket_prefix = "nmm-documents-" # 버킷 이름은 전 세계에서 하나뿐이라 뒤에 무작위 값이 붙는다
}

resource "aws_s3_bucket_public_access_block" "documents" {
  bucket                  = aws_s3_bucket.documents.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
