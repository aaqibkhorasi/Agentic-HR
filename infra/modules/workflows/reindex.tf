# Policy re-index: one Standard state machine with one Lambda task. The HR admin API
# writes tenants/<tenant>/handbook.md to the bundle bucket and starts it with
# {"tenant_id": ...}. The function runs the same handbook indexing as onboarding, for one
# tenant, so its permissions are the onboarding index permissions and nothing more.

locals {
  reindex_name = "${var.name_prefix}-reindex-policy"
}

resource "aws_cloudwatch_log_group" "reindex" {
  name              = "/aws/lambda/${local.reindex_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "reindex" {
  name               = local.reindex_name
  assume_role_policy = local.allow_assume["lambda"]
}

resource "aws_iam_role_policy" "reindex" {
  name = "least-privilege"
  role = aws_iam_role.reindex.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.reindex.arn}:*"
      },
      {
        Sid      = "ReadHandbooks"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${aws_s3_bucket.onboarding.arn}/tenants/*/handbook.md"
      },
      {
        # One CMK encrypts the table and the bundle bucket.
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
      {
        Sid      = "UseTable"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = var.table_arn
      },
      {
        Sid      = "WritePolicyVectors"
        Effect   = "Allow"
        Action   = ["s3vectors:PutVectors", "s3vectors:DeleteVectors"]
        Resource = var.policy_index_arn
      },
      {
        Sid      = "EmbedHandbook"
        Effect   = "Allow"
        Action   = "bedrock:InvokeModel"
        Resource = "arn:${local.partition}:bedrock:${local.region}::foundation-model/${var.embedding_model_id}"
      },
    ]
  })
}

resource "aws_lambda_function" "reindex" {
  function_name    = local.reindex_name
  role             = aws_iam_role.reindex.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.policy.reindex.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 512
  timeout          = 300

  environment {
    variables = {
      BUNDLE_BUCKET = aws_s3_bucket.onboarding.id
      TABLE_NAME    = var.table_name
      VECTOR_BUCKET = var.vector_bucket_name
      POLICY_INDEX  = var.policy_index_name
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.reindex.name
  }

  depends_on = [aws_iam_role_policy.reindex]
}

resource "aws_cloudwatch_log_group" "reindex_machine" {
  name              = "/aws/vendedlogs/states/${local.reindex_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "reindex_machine" {
  name               = "${local.reindex_name}-machine"
  assume_role_policy = local.allow_assume["states"]
}

resource "aws_iam_role_policy" "reindex_machine" {
  name = "least-privilege"
  role = aws_iam_role.reindex_machine.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeFunction"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.reindex.arn
      },
      {
        # The log delivery APIs and X-Ray do not support resource-level
        # permissions, so these two statements need "*".
        Sid    = "DeliverLogs"
        Effect = "Allow"
        Action = [
          "logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery",
          "logs:DeleteLogDelivery", "logs:ListLogDeliveries", "logs:PutResourcePolicy",
          "logs:DescribeResourcePolicies", "logs:DescribeLogGroups",
        ]
        Resource = "*"
      },
      {
        Sid      = "Trace"
        Effect   = "Allow"
        Action   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"]
        Resource = "*"
      },
    ]
  })
}

resource "aws_sfn_state_machine" "reindex" {
  name     = local.reindex_name
  role_arn = aws_iam_role.reindex_machine.arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/../../../workflows/policy/reindex.asl.json", {
    function_arn = aws_lambda_function.reindex.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.reindex_machine.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.reindex_machine]
}
