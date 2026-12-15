# Pre token generation trigger: copies the user's identity attributes into the
# access token. See auth/pre_token.py.

locals {
  pre_token_function_name = "${var.name_prefix}-pre-token"
}

data "archive_file" "pre_token" {
  type        = "zip"
  source_file = "${var.lambda_source_dir}/pre_token.py"
  output_path = "${path.module}/build/pre_token.zip"
}

resource "aws_cloudwatch_log_group" "pre_token" {
  name              = "/aws/lambda/${local.pre_token_function_name}"
  retention_in_days = 14
}

resource "aws_iam_role" "pre_token" {
  name = local.pre_token_function_name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "lambda.amazonaws.com" }
        Action    = "sts:AssumeRole"
      },
    ]
  })
}

# The handler makes no AWS calls, so the role can only write its own logs.
resource "aws_iam_role_policy" "pre_token_logs" {
  name = "write-own-logs"
  role = aws_iam_role.pre_token.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.pre_token.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "pre_token" {
  function_name    = local.pre_token_function_name
  role             = aws_iam_role.pre_token.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "pre_token.handler"
  filename         = data.archive_file.pre_token.output_path
  source_code_hash = data.archive_file.pre_token.output_base64sha256
  memory_size      = 128
  timeout          = 3 # Cognito waits at most 5 seconds for a trigger.

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.pre_token.name
  }

  depends_on = [aws_iam_role_policy.pre_token_logs]
}

resource "aws_lambda_permission" "cognito" {
  statement_id  = "AllowCognitoInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pre_token.function_name
  principal     = "cognito-idp.amazonaws.com"
  source_arn    = aws_cognito_user_pool.this.arn
}
