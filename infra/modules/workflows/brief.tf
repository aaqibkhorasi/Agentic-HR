# The briefing step: runs just before the manager is told about a request. It reads
# the team's data through its own tenant data role (same pattern as the agent tools),
# asks the agent's model for one short summary sentence, and writes the briefing on
# the request item. A failed step never blocks the approval (the state's Catch).

data "aws_bedrock_inference_profile" "brief" {
  inference_profile_id = var.model_id
}

locals {
  brief_name = "${var.name_prefix}-brief"

  # Each data-role statement is limited to the keys of the tenant on the session tag.
  # GetItem and Query reach the tenant record and every item under it; the writes are
  # narrower: only request items and usage items may be updated, only audit items put.
  brief_table_statements = [
    {
      Sid      = "ReadTenantData"
      Action   = ["dynamodb:GetItem", "dynamodb:Query"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
    },
    {
      # SET briefing, conditional on status (the condition reads status).
      Sid      = "UpdateRequestItems"
      Action   = ["dynamodb:UpdateItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}#EMP#*"]
      Attrs    = ["PK", "SK", "briefing", "status"]
    },
    {
      # record_usage: ADD input_tokens, output_tokens, requests, est_cost_micro_usd.
      Sid      = "UpdateUsageItems"
      Action   = ["dynamodb:UpdateItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}#USAGE#*"]
      Attrs    = ["PK", "SK", "input_tokens", "output_tokens", "requests", "est_cost_micro_usd"]
    },
    {
      Sid      = "PutAuditItems"
      Action   = ["dynamodb:PutItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}#AUDIT#*"]
    },
  ]
}

resource "aws_cloudwatch_log_group" "brief" {
  name              = "/aws/lambda/${local.brief_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "brief" {
  name               = local.brief_name
  assume_role_policy = local.allow_assume["lambda"]
}

# Only the brief function's role may assume the data role, and only with a tenant_id
# session tag (an untagged AssumeRole fails).
resource "aws_iam_role" "brief_data" {
  name = "${var.name_prefix}-data-brief"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.brief.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "brief_data" {
  name = "least-privilege"
  role = aws_iam_role.brief_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [for s in local.brief_table_statements : {
        Sid      = s.Sid
        Effect   = "Allow"
        Action   = s.Action
        Resource = var.table_arn
        Condition = merge(
          {
            Null = merge(
              { "dynamodb:LeadingKeys" = "false" },
              try(s.Attrs, null) == null ? {} : { "dynamodb:Attributes" = "false" },
            )
            "ForAllValues:StringLike" = {
              "dynamodb:LeadingKeys" = s.LeadKeys
            }
          },
          try(s.Attrs, null) == null ? {} : {
            "ForAllValues:StringEquals" = { "dynamodb:Attributes" = s.Attrs }
          },
        )
      }],
      [
        {
          Sid      = "UseDataKey"
          Effect   = "Allow"
          Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
          Resource = var.kms_key_arn
        },
      ],
    )
  })
}

resource "aws_iam_role_policy" "brief" {
  name = "least-privilege"
  role = aws_iam_role.brief.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.brief.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.brief_data.arn
      },
      {
        # Converse is authorised by InvokeModel. Only the agent's model: its inference
        # profile and the foundation models behind it.
        Sid    = "InvokeBriefModel"
        Effect = "Allow"
        Action = "bedrock:InvokeModel"
        Resource = concat(
          [data.aws_bedrock_inference_profile.brief.inference_profile_arn],
          [for m in data.aws_bedrock_inference_profile.brief.models : m.model_arn],
        )
      },
    ]
  })
}

resource "aws_lambda_function" "brief" {
  function_name    = local.brief_name
  role             = aws_iam_role.brief.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.approval.brief.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  # Shorter than the state's 30 second timeout.
  timeout = 25

  environment {
    variables = {
      TABLE_NAME                 = var.table_name
      TABLE_ARN                  = var.table_arn
      DATA_ROLE_ARN              = aws_iam_role.brief_data.arn
      MODEL_ID                   = var.model_id
      AGENT_VERSION              = var.agent_version
      PRICE_IN_MICRO_USD_PER_1K  = tostring(var.price_in_micro_usd_per_1k)
      PRICE_OUT_MICRO_USD_PER_1K = tostring(var.price_out_micro_usd_per_1k)
      DAILY_TOKEN_BUDGETS        = jsonencode(var.daily_token_budgets)
      DAILY_TOKEN_BUDGET_DEFAULT = tostring(var.daily_token_budget_default)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.brief.name
  }

  depends_on = [aws_iam_role_policy.brief]
}
