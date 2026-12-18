# Tenant onboarding: a Standard state machine runs one Lambda step at a time
# (validate, write records, create users, index the handbook, set the budget,
# activate) over a tenant bundle that the operator uploads to a private bucket.

locals {
  onboarding_name = "${var.name_prefix}-onboarding"
}

# ---- bundle bucket ------------------------------------------------------

resource "aws_s3_bucket" "onboarding" {
  bucket_prefix = "${local.onboarding_name}-"
  force_destroy = var.onboarding_force_destroy
}

resource "aws_s3_bucket_public_access_block" "onboarding" {
  bucket                  = aws_s3_bucket.onboarding.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "onboarding" {
  bucket = aws_s3_bucket.onboarding.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "onboarding" {
  bucket = aws_s3_bucket.onboarding.id
  rule {
    bucket_key_enabled = true
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = var.kms_key_arn
    }
  }
}

resource "aws_s3_bucket_versioning" "onboarding" {
  bucket = aws_s3_bucket.onboarding.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "onboarding" {
  bucket = aws_s3_bucket.onboarding.id

  rule {
    id     = "expire-old-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.onboarding]
}

resource "aws_s3_bucket_policy" "onboarding" {
  bucket = aws_s3_bucket.onboarding.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.onboarding.arn, "${aws_s3_bucket.onboarding.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.onboarding]
}

# ---- step function ------------------------------------------------------

resource "aws_cloudwatch_log_group" "onboarding_steps" {
  name              = "/aws/lambda/${local.onboarding_name}-steps"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "onboarding_steps" {
  name               = "${local.onboarding_name}-steps"
  assume_role_policy = local.allow_assume["lambda"]
}

resource "aws_iam_role_policy" "onboarding_steps" {
  name = "least-privilege"
  role = aws_iam_role.onboarding_steps.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.onboarding_steps.arn}:*"
      },
      {
        Sid      = "ReadBundles"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.onboarding.arn}/tenants/*"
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
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = var.table_arn
      },
      {
        Sid    = "ManageTenantUsers"
        Effect = "Allow"
        Action = [
          "cognito-idp:AdminGetUser", "cognito-idp:AdminCreateUser",
          "cognito-idp:AdminUpdateUserAttributes", "cognito-idp:AdminAddUserToGroup",
          "cognito-idp:GetGroup", "cognito-idp:CreateGroup",
        ]
        Resource = var.user_pool_arn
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

resource "aws_lambda_function" "onboarding_steps" {
  function_name    = "${local.onboarding_name}-steps"
  role             = aws_iam_role.onboarding_steps.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.onboarding.steps.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 512
  timeout          = 300

  environment {
    variables = {
      BUNDLE_BUCKET = aws_s3_bucket.onboarding.id
      TABLE_NAME    = var.table_name
      USER_POOL_ID  = var.user_pool_id
      VECTOR_BUCKET = var.vector_bucket_name
      POLICY_INDEX  = var.policy_index_name
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.onboarding_steps.name
  }

  depends_on = [aws_iam_role_policy.onboarding_steps]
}

# ---- state machine ------------------------------------------------------

resource "aws_cloudwatch_log_group" "onboarding_machine" {
  name              = "/aws/vendedlogs/states/${local.onboarding_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "onboarding_machine" {
  name               = local.onboarding_name
  assume_role_policy = local.allow_assume["states"]
}

resource "aws_iam_role_policy" "onboarding_machine" {
  name = "least-privilege"
  role = aws_iam_role.onboarding_machine.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeSteps"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.onboarding_steps.arn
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

resource "aws_sfn_state_machine" "onboarding" {
  name     = local.onboarding_name
  role_arn = aws_iam_role.onboarding_machine.arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/../../../workflows/onboarding/definition.asl.json", {
    function_arn = aws_lambda_function.onboarding_steps.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.onboarding_machine.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.onboarding_machine]
}
