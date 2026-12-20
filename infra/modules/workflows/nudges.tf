# Nightly nudges: a schedule starts a Standard state machine with the tenant list; a
# Map runs one tenant at a time through the runner function. The runner reads the
# tenant's data through its own tenant data role (same pattern as the briefing step)
# and sends nudges through the notices topic. No model call, no agent run.

locals {
  nudges_name      = "${var.name_prefix}-nudges"
  nudges_machine   = "${var.name_prefix}-nightly-nudges"
  nudges_scheduler = "${var.name_prefix}-nightly-nudges-start"

  # Reads reach the tenant record and every item under it. The only writes are the
  # rate-limit claim (put, and delete when the publish fails) and the audit record.
  nudges_table_statements = [
    {
      Sid      = "ReadTenantData"
      Action   = ["dynamodb:GetItem", "dynamodb:Query"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
    },
    {
      Sid      = "ClaimAndReleaseNudges"
      Action   = ["dynamodb:PutItem", "dynamodb:DeleteItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}#NUDGE#*"]
    },
    {
      Sid      = "PutAuditItems"
      Action   = ["dynamodb:PutItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}#AUDIT#*"]
    },
  ]
}

resource "aws_cloudwatch_log_group" "nudges" {
  name              = "/aws/lambda/${local.nudges_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "nudges" {
  name               = local.nudges_name
  assume_role_policy = local.allow_assume["lambda"]
}

# Only the nudge function's role may assume the data role, and only with a tenant_id
# session tag (an untagged AssumeRole fails).
resource "aws_iam_role" "nudges_data" {
  name = "${var.name_prefix}-data-nudges"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.nudges.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "nudges_data" {
  name = "least-privilege"
  role = aws_iam_role.nudges_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [for s in local.nudges_table_statements : {
        Sid      = s.Sid
        Effect   = "Allow"
        Action   = s.Action
        Resource = var.table_arn
        Condition = {
          Null                      = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = s.LeadKeys }
        }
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

# The function publishes with its own role: the notices topic is not tenant data.
resource "aws_iam_role_policy" "nudges" {
  name = "least-privilege"
  role = aws_iam_role.nudges.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.nudges.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.nudges_data.arn
      },
      {
        Sid      = "PublishNotices"
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.notices.arn
      },
      {
        # The topic is encrypted with the data key.
        Sid      = "UseTopicKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
  })
}

resource "aws_lambda_function" "nudges" {
  function_name    = local.nudges_name
  role             = aws_iam_role.nudges.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.nudges.run.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 120

  environment {
    variables = {
      TABLE_NAME    = var.table_name
      TABLE_ARN     = var.table_arn
      DATA_ROLE_ARN = aws_iam_role.nudges_data.arn
      TOPIC_ARN     = aws_sns_topic.notices.arn
      AGENT_VERSION = var.agent_version
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.nudges.name
  }

  depends_on = [aws_iam_role_policy.nudges]
}

# ---- state machine ------------------------------------------------------

resource "aws_cloudwatch_log_group" "nudges_machine" {
  name              = "/aws/vendedlogs/states/${local.nudges_machine}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "nudges_machine" {
  name               = local.nudges_machine
  assume_role_policy = local.allow_assume["states"]
}

resource "aws_iam_role_policy" "nudges_machine" {
  name = "least-privilege"
  role = aws_iam_role.nudges_machine.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeNudges"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.nudges.arn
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

resource "aws_sfn_state_machine" "nudges" {
  name     = local.nudges_machine
  role_arn = aws_iam_role.nudges_machine.arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/../../../workflows/nudges/definition.asl.json", {
    nudge_function_arn = aws_lambda_function.nudges.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.nudges_machine.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.nudges_machine]
}

# ---- schedule -----------------------------------------------------------

resource "aws_iam_role" "nudges_scheduler" {
  name               = local.nudges_scheduler
  assume_role_policy = local.allow_assume["scheduler"]
}

resource "aws_iam_role_policy" "nudges_scheduler" {
  name = "least-privilege"
  role = aws_iam_role.nudges_scheduler.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "StartNudges"
        Effect   = "Allow"
        Action   = "states:StartExecution"
        Resource = aws_sfn_state_machine.nudges.arn
      },
      {
        Sid      = "SendToDeadLetterQueue"
        Effect   = "Allow"
        Action   = "sqs:SendMessage"
        Resource = aws_sqs_queue.async_dlq.arn
      },
    ]
  })
}

# Daily at 02:00 UTC. The input carries the tenant list.
resource "aws_scheduler_schedule" "nudges" {
  name                         = local.nudges_machine
  schedule_expression          = "cron(0 2 * * ? *)"
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = aws_sfn_state_machine.nudges.arn
    role_arn = aws_iam_role.nudges_scheduler.arn
    input    = jsonencode({ tenants = var.nudge_tenants })

    retry_policy {
      maximum_retry_attempts       = 3
      maximum_event_age_in_seconds = 3600
    }

    dead_letter_config {
      arn = aws_sqs_queue.async_dlq.arn
    }
  }

  depends_on = [aws_iam_role_policy.nudges_scheduler]
}
