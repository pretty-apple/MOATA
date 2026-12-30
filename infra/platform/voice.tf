locals {
  voice_model   = "amazon.nova-lite-v1:0"
  voice_profile = "apac.${local.voice_model}"
  voice_regions = ["ap-northeast-1", "ap-northeast-2", "ap-northeast-3", "ap-south-1", "ap-southeast-1", "ap-southeast-2"]
}

resource "aws_iam_role_policy" "api_voice" {
  name = "voice"
  role = aws_iam_role.pod["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "transcribe:StartStreamTranscription"
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = "polly:SynthesizeSpeech"
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = "bedrock:InvokeModel"
        Resource = concat(
          ["arn:aws:bedrock:${local.region}:${local.account_id}:inference-profile/${local.voice_profile}"],
          [for region in local.voice_regions : "arn:aws:bedrock:${region}::foundation-model/${local.voice_model}"],
        )
      },
    ]
  })
}
