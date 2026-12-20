# PTO approval workflow: a new PENDING request in the table stream starts a
# Standard state machine through an EventBridge Pipe. The machine holds on a
# task token, escalates after var.escalation_seconds and notifies through one
# SNS topic. Subscriptions come later.

data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

data "aws_partition" "current" {}

locals {
  account_id   = data.aws_caller_identity.current.account_id
  region       = data.aws_region.current.region
  partition    = data.aws_partition.current.partition
  hold_name    = "${var.name_prefix}-hold-for-decision"
  machine_name = "${var.name_prefix}-approval"
  pipe_name    = "${var.name_prefix}-approval-start"
  allow_assume = { for svc in ["lambda", "states", "pipes", "scheduler"] : svc => jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "${svc}.amazonaws.com" }
        Action    = "sts:AssumeRole"
      },
    ]
  }) }

  # New request items only: INSERT, a REQ# sort key, status PENDING.
  start_filter = {
    eventName = ["INSERT"]
    dynamodb = {
      NewImage = {
        SK     = { S = [{ prefix = "REQ#" }] }
        status = { S = ["PENDING"] }
      }
    }
  }
}

resource "aws_sns_topic" "notices" {
  name              = "${var.name_prefix}-notices"
  kms_master_key_id = var.kms_key_arn
}

# ---- hold_for_decision --------------------------------------------------

resource "aws_cloudwatch_log_group" "hold" {
  name              = "/aws/lambda/${local.hold_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "hold" {
  name               = local.hold_name
  assume_role_policy = local.allow_assume["lambda"]
}

resource "aws_iam_role_policy" "hold" {
  name = "least-privilege"
  role = aws_iam_role.hold.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.hold.arn}:*"
      },
      {
        # PutItem writes the escalation audit record.
        Sid      = "UseTable"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:PutItem"]
        Resource = var.table_arn
      },
      {
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
      {
        Sid      = "PublishNotices"
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.notices.arn
      },
      {
        # SendTaskSuccess has no resource types in the AWS Service Authorization
        # Reference (it is authorised by the task token), so "*" is the only
        # value IAM accepts. The token is unguessable and tied to one task.
        Sid      = "ResumeWorkflow"
        Effect   = "Allow"
        Action   = "states:SendTaskSuccess"
        Resource = "*"
      },
    ]
  })
}

resource "aws_lambda_function" "hold" {
  function_name    = local.hold_name
  role             = aws_iam_role.hold.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.approval.hold.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 10

  environment {
    variables = {
      TABLE_NAME    = var.table_name
      TOPIC_ARN     = aws_sns_topic.notices.arn
      AGENT_VERSION = var.agent_version
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.hold.name
  }

  depends_on = [aws_iam_role_policy.hold]
}

# ---- state machine ------------------------------------------------------

resource "aws_cloudwatch_log_group" "machine" {
  name              = "/aws/vendedlogs/states/${local.machine_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "machine" {
  name               = local.machine_name
  assume_role_policy = local.allow_assume["states"]
}

resource "aws_iam_role_policy" "machine" {
  name = "least-privilege"
  role = aws_iam_role.machine.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeHold"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.hold.arn
      },
      {
        Sid      = "InvokeBrief"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.brief.arn
      },
      {
        Sid      = "PublishNotices"
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.notices.arn
      },
      {
        Sid      = "UseTopicKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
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

resource "aws_sfn_state_machine" "approval" {
  name     = local.machine_name
  role_arn = aws_iam_role.machine.arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/../../../workflows/approval/definition.asl.json", {
    hold_function_arn  = aws_lambda_function.hold.arn
    brief_function_arn = aws_lambda_function.brief.arn
    topic_arn          = aws_sns_topic.notices.arn
    escalation_seconds = var.escalation_seconds
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.machine.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.machine]
}

# ---- stream pipe --------------------------------------------------------

resource "aws_iam_role" "pipe" {
  name               = local.pipe_name
  assume_role_policy = local.allow_assume["pipes"]
}

resource "aws_iam_role_policy" "pipe" {
  name = "least-privilege"
  role = aws_iam_role.pipe.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadStream"
        Effect   = "Allow"
        Action   = ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator"]
        Resource = var.table_stream_arn
      },
      {
        Sid      = "DecryptStream"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = var.kms_key_arn
      },
      {
        Sid      = "StartApproval"
        Effect   = "Allow"
        Action   = "states:StartExecution"
        Resource = aws_sfn_state_machine.approval.arn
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

resource "aws_pipes_pipe" "approval_start" {
  name     = local.pipe_name
  role_arn = aws_iam_role.pipe.arn
  source   = var.table_stream_arn
  target   = aws_sfn_state_machine.approval.arn

  source_parameters {
    filter_criteria {
      filter {
        pattern = jsonencode(local.start_filter)
      }
    }

    dynamodb_stream_parameters {
      starting_position = "LATEST"
      batch_size        = 1

      maximum_retry_attempts        = 3
      maximum_record_age_in_seconds = 3600

      dead_letter_config {
        arn = aws_sqs_queue.async_dlq.arn
      }
    }
  }

  target_parameters {
    # A literal string: jsonencode would escape < and >, and Pipes only
    # substitutes the literal <$.path> tokens.
    input_template = <<-EOT
      {"pk": "<$.dynamodb.NewImage.PK.S>", "sk": "<$.dynamodb.NewImage.SK.S>", "request_id": "<$.dynamodb.NewImage.request_id.S>", "approver_id": "<$.dynamodb.NewImage.approver_id.S>"}
    EOT

    step_function_state_machine_parameters {
      invocation_type = "FIRE_AND_FORGET"
    }
  }

  depends_on = [aws_iam_role_policy.pipe]
}
