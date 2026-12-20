# Dashboard and alarms for the HR agent.
#
# Metrics come from three places:
#   - log metric filters on the agent runtime log group (agent_turn, budget_exceeded);
#   - log metric filters on each tool Lambda log group (tool_call, tool_error);
#   - the AWS/States metrics of the two state machines.
# Per-tenant tokens and cost are not metrics (tenant ids would be a metric dimension
# with unbounded cardinality); the dashboard reads them with Logs Insights instead.

data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
  partition  = data.aws_partition.current.partition

  namespace         = "${var.name_prefix}/HrAgent"
  runtime_log_group = "/aws/bedrock-agentcore/runtimes/${var.runtime_id}-DEFAULT"
  dashboard_name    = "${var.name_prefix}-hr-agent"
}

# ---- alarm topic ----------------------------------------------------------

# CloudWatch publishes to the topic, so the key must let that service use it; the
# data key does not, and a separate small key keeps that grant out of the data policy.
resource "aws_kms_key" "alarms" {
  description             = "${var.name_prefix} alarm topic"
  enable_key_rotation     = true
  deletion_window_in_days = var.kms_deletion_window_days

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AccountRootUsesIam"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        Sid       = "AlarmsPublish"
        Effect    = "Allow"
        Principal = { Service = "cloudwatch.amazonaws.com" }
        Action    = ["kms:Decrypt", "kms:GenerateDataKey*"]
        Resource  = "*"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.account_id }
          ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:cloudwatch:${local.region}:${local.account_id}:alarm:${var.name_prefix}-*" }
        }
      },
    ]
  })
}

resource "aws_kms_alias" "alarms" {
  name          = "alias/${var.name_prefix}-alarms"
  target_key_id = aws_kms_key.alarms.key_id
}

resource "aws_sns_topic" "alarms" {
  name              = "${var.name_prefix}-alarms"
  kms_master_key_id = aws_kms_key.alarms.arn
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alarm_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

# ---- runtime log group ----------------------------------------------------

# AgentCore writes the runtime's logs here and would create the group itself on the
# first invocation; owning it means the metric filters below never wait for that, and
# retention is set. No customer managed key: the data key's policy does not allow the
# CloudWatch Logs service, and these lines carry ids and counts only, never text.
resource "aws_cloudwatch_log_group" "agent" {
  name              = local.runtime_log_group
  retention_in_days = var.agent_log_retention_days
}

# ---- metric filters -------------------------------------------------------

# The runtime writes each log line as the JSON that tools/shared/logs.py produced.
resource "aws_cloudwatch_log_metric_filter" "turn_latency" {
  name           = "${var.name_prefix}-turn-latency"
  log_group_name = aws_cloudwatch_log_group.agent.name
  pattern        = "{ $.event = \"agent_turn\" }"

  metric_transformation {
    name      = "TurnLatencyMs"
    namespace = local.namespace
    value     = "$.latency_ms"
    unit      = "Milliseconds"
  }
}

resource "aws_cloudwatch_log_metric_filter" "turns" {
  name           = "${var.name_prefix}-turns"
  log_group_name = aws_cloudwatch_log_group.agent.name
  pattern        = "{ $.event = \"agent_turn\" }"

  metric_transformation {
    name          = "Turns"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

resource "aws_cloudwatch_log_metric_filter" "budget_exceeded" {
  name           = "${var.name_prefix}-budget-exceeded"
  log_group_name = aws_cloudwatch_log_group.agent.name
  pattern        = "{ $.event = \"budget_exceeded\" }"

  metric_transformation {
    name          = "BudgetExceeded"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

resource "aws_cloudwatch_log_metric_filter" "confirm_without_action" {
  name           = "${var.name_prefix}-confirm-without-action"
  log_group_name = aws_cloudwatch_log_group.agent.name
  pattern        = "{ $.event = \"confirm_without_action\" }"

  metric_transformation {
    name          = "ConfirmWithoutAction"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

# Tool Lambdas log in the Lambda "Text" format (level, time, request id, then the
# JSON), so these are term filters, not JSON filters. A failed call logs tool_error
# and no tool_call, so the calls that were attempted are ToolCalls + ToolErrors.
resource "aws_cloudwatch_log_metric_filter" "tool_calls" {
  for_each       = var.tool_log_groups
  name           = "${var.name_prefix}-${replace(each.key, "_", "-")}-calls"
  log_group_name = each.value
  pattern        = "\"tool_call\""

  metric_transformation {
    name          = "ToolCalls"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

resource "aws_cloudwatch_log_metric_filter" "tool_errors" {
  for_each       = var.tool_log_groups
  name           = "${var.name_prefix}-${replace(each.key, "_", "-")}-errors"
  log_group_name = each.value
  pattern        = "\"tool_error\""

  metric_transformation {
    name          = "ToolErrors"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

# The inbox and confirm handlers answer 500 instead of raising, so the Lambda Errors alarm
# below never sees their failures. They log tool_error (an AWS failure inside the guard) or
# inbox_error / confirm_error (anything else); any of the three counts as one API error.
resource "aws_cloudwatch_log_metric_filter" "api_errors" {
  for_each       = var.api_log_groups
  name           = "${var.name_prefix}-${each.key}-api-errors"
  log_group_name = each.value
  pattern        = "?\"tool_error\" ?\"inbox_error\" ?\"confirm_error\""

  metric_transformation {
    name          = "ApiErrors"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "api_errors" {
  count               = length(var.api_log_groups) > 0 ? 1 : 0
  alarm_name          = "${var.name_prefix}-api-errors"
  alarm_description   = "The inbox or confirm API logged an error and answered 500."
  namespace           = local.namespace
  metric_name         = "ApiErrors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  depends_on = [aws_cloudwatch_log_metric_filter.api_errors]
}

# Every call of escalate_to_hr logs one tool_call line, so this counts escalations.
resource "aws_cloudwatch_log_metric_filter" "escalations" {
  name           = "${var.name_prefix}-escalations"
  log_group_name = var.tool_log_groups["escalate_to_hr"]
  pattern        = "\"tool_call\""

  metric_transformation {
    name          = "Escalations"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

# The agent logs agent_unavailable when the model or the gateway stays unreachable and it
# answers with the honest "busy" reply. The reply hides the outage from the user, so this
# counts it and the alarm below tells the operators.
resource "aws_cloudwatch_log_metric_filter" "agent_unavailable" {
  name           = "${var.name_prefix}-agent-unavailable"
  log_group_name = aws_cloudwatch_log_group.agent.name
  pattern        = "{ $.event = \"agent_unavailable\" }"

  metric_transformation {
    name          = "AgentUnavailable"
    namespace     = local.namespace
    value         = "1"
    default_value = "0"
    unit          = "Count"
  }
}

resource "aws_cloudwatch_metric_alarm" "agent_unavailable" {
  alarm_name          = "${var.name_prefix}-agent-unavailable"
  alarm_description   = "The agent answered 'service busy' at least 3 times in 5 minutes (model or gateway unreachable)."
  namespace           = local.namespace
  metric_name         = "AgentUnavailable"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 3
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  depends_on = [aws_cloudwatch_log_metric_filter.agent_unavailable]
}

# ---- alarms ---------------------------------------------------------------

# Error rate over 5 minutes: errors / (calls + errors) above 5 percent, and only
# when at least 5 calls were attempted, so one failure in a quiet period does not page.
resource "aws_cloudwatch_metric_alarm" "tool_error_rate" {
  alarm_name          = "${var.name_prefix}-tool-error-rate"
  alarm_description   = "More than 5 percent of tool calls failed in 5 minutes (at least 5 calls)."
  comparison_operator = "GreaterThanThreshold"
  threshold           = 5
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  metric_query {
    id          = "rate"
    expression  = "IF(attempts >= 5, 100 * errors / attempts, 0)"
    label       = "Tool error rate (%)"
    return_data = true
  }
  metric_query {
    id          = "attempts"
    expression  = "calls + errors"
    return_data = false
  }
  metric_query {
    id          = "calls"
    expression  = "FILL(m_calls, 0)"
    return_data = false
  }
  metric_query {
    id          = "errors"
    expression  = "FILL(m_errors, 0)"
    return_data = false
  }
  metric_query {
    id = "m_calls"
    metric {
      namespace   = local.namespace
      metric_name = "ToolCalls"
      period      = 300
      stat        = "Sum"
    }
    return_data = false
  }
  metric_query {
    id = "m_errors"
    metric {
      namespace   = local.namespace
      metric_name = "ToolErrors"
      period      = 300
      stat        = "Sum"
    }
    return_data = false
  }

  depends_on = [aws_cloudwatch_log_metric_filter.tool_calls, aws_cloudwatch_log_metric_filter.tool_errors]
}

resource "aws_cloudwatch_metric_alarm" "approval_failed" {
  alarm_name          = "${var.name_prefix}-approval-executions-failed"
  alarm_description   = "An approval workflow execution failed."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = var.approval_state_machine_arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "async_dlq_not_empty" {
  alarm_name          = "${var.name_prefix}-async-dlq-not-empty"
  alarm_description   = "The async dead-letter queue holds a message: a stream record or a scheduled start was given up on."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = var.dlq_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "onboarding_failed" {
  alarm_name          = "${var.name_prefix}-onboarding-executions-failed"
  alarm_description   = "A tenant onboarding execution failed."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = var.onboarding_state_machine_arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "nudge_failed" {
  alarm_name          = "${var.name_prefix}-nudge-executions-failed"
  alarm_description   = "A nightly nudge execution failed."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = var.nudge_state_machine_arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "offboard_employee_failed" {
  alarm_name          = "${var.name_prefix}-offboard-employee-executions-failed"
  alarm_description   = "An employee offboarding execution failed, was refused or did not verify."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = var.offboard_employee_state_machine_arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "offboard_tenant_failed" {
  alarm_name          = "${var.name_prefix}-offboard-tenant-executions-failed"
  alarm_description   = "A tenant offboarding execution failed, was refused or did not verify."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = var.offboard_tenant_state_machine_arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "reindex_failed" {
  alarm_name          = "${var.name_prefix}-reindex-policy-executions-failed"
  alarm_description   = "A policy re-index execution failed."
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  dimensions          = { StateMachineArn = var.reindex_state_machine_arn }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

# Any Lambda error, including those the handlers do not log as tool_error (timeouts,
# crashes, out of memory) and the interceptor and inbox functions the filters above do
# not cover. One alarm per function; a metric math alarm would hit the 10 metric limit.
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each            = toset(var.lambda_function_names)
  alarm_name          = "${var.name_prefix}-lambda-errors-${each.key}"
  alarm_description   = "The ${each.key} function returned an error."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = each.key }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

# One budget_exceeded line is a tenant refused for the day. The metric has no tenant
# dimension; the log line names the tenant.
resource "aws_cloudwatch_metric_alarm" "budget_exceeded" {
  alarm_name          = "${var.name_prefix}-budget-exceeded"
  alarm_description   = "A tenant hit its daily token budget and was refused."
  namespace           = local.namespace
  metric_name         = "BudgetExceeded"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]

  depends_on = [aws_cloudwatch_log_metric_filter.budget_exceeded]
}

# ---- dashboard ------------------------------------------------------------

locals {
  # Tokens and estimated cost per tenant per day, from the agent_turn lines.
  # Cost (USD) = (tokens_in x price_in + tokens_out x price_out) / 1000 / 1,000,000,
  # the same formula agent/usage.py applies to the Usage items. A stats alias must not
  # equal a source field name (Logs Insights returns it blank), hence input_tokens.
  usage_query = join("\n", [
    "SOURCE '${local.runtime_log_group}'",
    "| filter event = 'agent_turn'",
    "| stats count(*) as turns, sum(tokens_in) as input_tokens, sum(tokens_out) as output_tokens,",
    "  (sum(tokens_in) * ${var.price_in_micro_usd_per_1k} + sum(tokens_out) * ${var.price_out_micro_usd_per_1k}) / 1000 / 1000000 as est_cost_usd",
    "  by datefloor(@timestamp, 1d) as day, tenant_id",
    "| sort day desc, tenant_id",
  ])

  widgets = [
    {
      type = "metric", x = 0, y = 0, width = 12, height = 6
      properties = {
        title  = "Turn latency (p50, p95)"
        region = local.region
        view   = "timeSeries"
        period = 300
        metrics = [
          [local.namespace, "TurnLatencyMs", { stat = "p50", label = "p50" }],
          [local.namespace, "TurnLatencyMs", { stat = "p95", label = "p95" }],
        ]
        yAxis = { left = { min = 0, label = "ms" } }
      }
    },
    {
      type = "metric", x = 12, y = 0, width = 12, height = 6
      properties = {
        title  = "Tool error rate (%, 5 min)"
        region = local.region
        view   = "timeSeries"
        period = 300
        metrics = [
          [{ expression = "IF(attempts >= 5, 100 * errors / attempts, 0)", label = "error rate", id = "rate" }],
          [{ expression = "FILL(m_calls, 0) + FILL(m_errors, 0)", id = "attempts", visible = false }],
          [{ expression = "FILL(m_errors, 0)", id = "errors", visible = false }],
          [local.namespace, "ToolCalls", { id = "m_calls", stat = "Sum", visible = false }],
          [local.namespace, "ToolErrors", { id = "m_errors", stat = "Sum", visible = false }],
        ]
        yAxis = { left = { min = 0, max = 100 } }
      }
    },
    {
      # Step Functions has no "running executions" metric, so this is started minus
      # finished over the selected dashboard range (one period spanning it). An execution that
      # started earlier and is still waiting would not be counted.
      type = "metric", x = 0, y = 6, width = 8, height = 6
      properties = {
        title                = "Approvals started minus finished (selected range; use >= 2 days)"
        region               = local.region
        view                 = "singleValue"
        period               = 2592000
        setPeriodToTimeRange = true
        metrics = [
          [{ expression = "FILL(started, 0) - FILL(ok, 0) - FILL(failed, 0) - FILL(timedout, 0) - FILL(aborted, 0)", label = "waiting", id = "waiting" }],
          ["AWS/States", "ExecutionsStarted", "StateMachineArn", var.approval_state_machine_arn, { id = "started", stat = "Sum", visible = false }],
          ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", var.approval_state_machine_arn, { id = "ok", stat = "Sum", visible = false }],
          ["AWS/States", "ExecutionsFailed", "StateMachineArn", var.approval_state_machine_arn, { id = "failed", stat = "Sum", visible = false }],
          ["AWS/States", "ExecutionsTimedOut", "StateMachineArn", var.approval_state_machine_arn, { id = "timedout", stat = "Sum", visible = false }],
          ["AWS/States", "ExecutionsAborted", "StateMachineArn", var.approval_state_machine_arn, { id = "aborted", stat = "Sum", visible = false }],
        ]
      }
    },
    {
      type = "metric", x = 8, y = 6, width = 8, height = 6
      properties = {
        title  = "Escalation calls"
        region = local.region
        view   = "timeSeries"
        period = 3600
        stat   = "Sum"
        metrics = [
          [local.namespace, "Escalations", { label = "escalations" }],
        ]
      }
    },
    {
      type = "metric", x = 16, y = 6, width = 8, height = 6
      properties = {
        title  = "Turns and budget refusals"
        region = local.region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          [local.namespace, "Turns", { label = "turns" }],
          [local.namespace, "BudgetExceeded", { label = "budget exceeded" }],
        ]
      }
    },
    {
      type = "log", x = 0, y = 12, width = 24, height = 8
      properties = {
        title  = "Tokens and estimated cost per tenant per day"
        region = local.region
        view   = "table"
        query  = local.usage_query
      }
    },
  ]
}

resource "aws_cloudwatch_dashboard" "hr_agent" {
  dashboard_name = local.dashboard_name
  dashboard_body = jsonencode({ widgets = local.widgets })

  depends_on = [aws_cloudwatch_log_metric_filter.turn_latency]
}
