# PTO events: a publisher function reads the table stream and puts PTORequested,
# PTOApproved and PTOCancelled on a custom bus. A rule sends the last two to the calendar
# consumer. Optional per-tenant webhooks hang off the same bus. Failed async work goes to
# the shared dead-letter queue.

locals {
  publisher_name = "${var.name_prefix}-event-publisher"
  calendar_name  = "${var.name_prefix}-calendar-events"
  event_bus_name = "${var.name_prefix}-pto-events"
  event_source   = "agentic-hr.pto"

  # Stream records for request items only, new or changed.
  publisher_filter = {
    eventName = ["INSERT", "MODIFY"]
    dynamodb = {
      Keys = {
        SK = { S = [{ prefix = "REQ#" }] }
      }
    }
  }

  # The calendar consumer writes and deletes calendar entries in employee partitions, and
  # reads the employee item (PK TENANT#<t>) to check the employee still exists. IAM cannot
  # limit by sort key, so the Python code is the only guard that it touches CAL# items.
  calendar_table_statements = [
    {
      Sid      = "CheckEmployeeExists"
      Action   = ["dynamodb:GetItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}"]
    },
    {
      Sid      = "KeepCalendarEntries"
      Action   = ["dynamodb:PutItem", "dynamodb:DeleteItem"]
      LeadKeys = ["TENANT#$${aws:PrincipalTag/tenant_id}#EMP#*"]
    },
  ]

  webhook_detail_types = ["PTORequested", "PTOApproved", "PTOCancelled"]

  # Everything that may send to the dead-letter queue as the events service.
  event_rule_arns = concat(
    [aws_cloudwatch_event_rule.calendar.arn],
    [for r in aws_cloudwatch_event_rule.webhook : r.arn],
  )
}

resource "aws_cloudwatch_event_bus" "pto" {
  name = local.event_bus_name
}

# ---- publisher ----------------------------------------------------------

resource "aws_cloudwatch_log_group" "publisher" {
  name              = "/aws/lambda/${local.publisher_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "publisher" {
  name               = local.publisher_name
  assume_role_policy = local.allow_assume["lambda"]
}

# A stream batch spans tenants, so the publisher uses its own role on the table. It can
# read and write only the event claim items (TENANT#<t>#EVENT). The wildcard also matches an
# employee partition whose id is EVENT, so an explicit Deny covers every employee partition.
resource "aws_iam_role_policy" "publisher" {
  name = "least-privilege"
  role = aws_iam_role.publisher.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.publisher.arn}:*"
      },
      {
        Sid      = "CheckAndClaimEvents"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
        Resource = var.table_arn
        Condition = {
          Null                      = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["TENANT#*#EVENT"] }
        }
      },
      {
        Sid      = "NeverTouchEmployeePartitions"
        Effect   = "Deny"
        Action   = "dynamodb:*"
        Resource = var.table_arn
        Condition = {
          "ForAnyValue:StringLike" = { "dynamodb:LeadingKeys" = ["TENANT#*#EMP#*"] }
        }
      },
      {
        Sid      = "ReadStream"
        Effect   = "Allow"
        Action   = ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator", "dynamodb:ListStreams"]
        Resource = var.table_stream_arn
      },
      {
        Sid      = "PutEventsOnTheBus"
        Effect   = "Allow"
        Action   = "events:PutEvents"
        Resource = aws_cloudwatch_event_bus.pto.arn
      },
      {
        Sid      = "SendFailedBatchesToDeadLetterQueue"
        Effect   = "Allow"
        Action   = "sqs:SendMessage"
        Resource = aws_sqs_queue.async_dlq.arn
      },
      {
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
  })
}

resource "aws_lambda_function" "publisher" {
  function_name    = local.publisher_name
  role             = aws_iam_role.publisher.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.events.publish.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 30

  environment {
    variables = {
      TABLE_NAME     = var.table_name
      EVENT_BUS_NAME = aws_cloudwatch_event_bus.pto.name
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.publisher.name
  }

  depends_on = [aws_iam_role_policy.publisher]
}

resource "aws_lambda_event_source_mapping" "publisher" {
  event_source_arn  = var.table_stream_arn
  function_name     = aws_lambda_function.publisher.arn
  starting_position = "LATEST"

  batch_size                         = 10
  bisect_batch_on_function_error     = true
  maximum_retry_attempts             = 3
  maximum_record_age_in_seconds      = 3600
  function_response_types            = ["ReportBatchItemFailures"]
  maximum_batching_window_in_seconds = 0

  filter_criteria {
    filter {
      pattern = jsonencode(local.publisher_filter)
    }
  }

  destination_config {
    on_failure {
      destination_arn = aws_sqs_queue.async_dlq.arn
    }
  }

  depends_on = [aws_iam_role_policy.publisher]
}

# ---- calendar consumer --------------------------------------------------

resource "aws_cloudwatch_log_group" "calendar" {
  name              = "/aws/lambda/${local.calendar_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "calendar" {
  name               = local.calendar_name
  assume_role_policy = local.allow_assume["lambda"]
}

# Only the calendar function's role may assume the data role, with a tenant_id session tag.
resource "aws_iam_role" "calendar_data" {
  name = "${var.name_prefix}-data-calendar"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.calendar.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "calendar_data" {
  name = "least-privilege"
  role = aws_iam_role.calendar_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [for s in local.calendar_table_statements : {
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

resource "aws_iam_role_policy" "calendar" {
  name = "least-privilege"
  role = aws_iam_role.calendar.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.calendar.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.calendar_data.arn
      },
    ]
  })
}

resource "aws_lambda_function" "calendar" {
  function_name    = local.calendar_name
  role             = aws_iam_role.calendar.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.events.calendar.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 30

  environment {
    variables = {
      TABLE_NAME    = var.table_name
      TABLE_ARN     = var.table_arn
      DATA_ROLE_ARN = aws_iam_role.calendar_data.arn
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.calendar.name
  }

  depends_on = [aws_iam_role_policy.calendar]
}

resource "aws_cloudwatch_event_rule" "calendar" {
  name           = "${var.name_prefix}-calendar-events"
  event_bus_name = aws_cloudwatch_event_bus.pto.name

  event_pattern = jsonencode({
    source      = [local.event_source]
    detail-type = ["PTOApproved", "PTOCancelled"]
  })
}

resource "aws_cloudwatch_event_target" "calendar" {
  rule           = aws_cloudwatch_event_rule.calendar.name
  event_bus_name = aws_cloudwatch_event_bus.pto.name
  target_id      = "calendar"
  arn            = aws_lambda_function.calendar.arn

  retry_policy {
    maximum_retry_attempts       = 3
    maximum_event_age_in_seconds = 3600
  }

  dead_letter_config {
    arn = aws_sqs_queue.async_dlq.arn
  }
}

resource "aws_lambda_permission" "calendar_from_bus" {
  statement_id  = "AllowPtoEventsRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.calendar.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.calendar.arn
}

# ---- tenant webhooks (optional) -----------------------------------------

# The variable carries only the secret ARN. The connection resource needs the plain key
# value, so it is read here and ends up in this configuration's state file; keep the state
# bucket encrypted and private.
data "aws_secretsmanager_secret_version" "webhook" {
  for_each  = var.event_webhooks
  secret_id = each.value.api_key_secret_arn
}

resource "aws_cloudwatch_event_connection" "webhook" {
  for_each           = var.event_webhooks
  name               = "${var.name_prefix}-webhook-${each.key}"
  authorization_type = "API_KEY"

  auth_parameters {
    api_key {
      key   = "x-api-key"
      value = data.aws_secretsmanager_secret_version.webhook[each.key].secret_string
    }
  }
}

resource "aws_cloudwatch_event_api_destination" "webhook" {
  for_each                         = var.event_webhooks
  name                             = "${var.name_prefix}-webhook-${each.key}"
  connection_arn                   = aws_cloudwatch_event_connection.webhook[each.key].arn
  invocation_endpoint              = each.value.url
  http_method                      = "POST"
  invocation_rate_limit_per_second = 10
}

resource "aws_cloudwatch_event_rule" "webhook" {
  for_each       = var.event_webhooks
  name           = "${var.name_prefix}-webhook-${each.key}"
  event_bus_name = aws_cloudwatch_event_bus.pto.name

  event_pattern = jsonencode({
    source      = [local.event_source]
    detail-type = local.webhook_detail_types
    detail      = { tenant_id = [each.key] }
  })
}

resource "aws_iam_role" "webhook" {
  count = length(var.event_webhooks) > 0 ? 1 : 0
  name  = "${var.name_prefix}-event-webhooks"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sts:AssumeRole"
      },
    ]
  })
}

resource "aws_iam_role_policy" "webhook" {
  count = length(var.event_webhooks) > 0 ? 1 : 0
  name  = "least-privilege"
  role  = aws_iam_role.webhook[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeWebhookDestinations"
        Effect   = "Allow"
        Action   = "events:InvokeApiDestination"
        Resource = [for d in aws_cloudwatch_event_api_destination.webhook : d.arn]
      },
    ]
  })
}

resource "aws_cloudwatch_event_target" "webhook" {
  for_each       = var.event_webhooks
  rule           = aws_cloudwatch_event_rule.webhook[each.key].name
  event_bus_name = aws_cloudwatch_event_bus.pto.name
  target_id      = "webhook"
  arn            = aws_cloudwatch_event_api_destination.webhook[each.key].arn
  role_arn       = aws_iam_role.webhook[0].arn

  # Send only the event detail: no account id, region or bus internals.
  input_transformer {
    input_paths    = { detail = "$.detail" }
    input_template = "<detail>"
  }

  retry_policy {
    maximum_retry_attempts       = 3
    maximum_event_age_in_seconds = 3600
  }

  dead_letter_config {
    arn = aws_sqs_queue.async_dlq.arn
  }

  depends_on = [aws_iam_role_policy.webhook]
}
