mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }

  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }

  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }

  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:111111111111:key/11111111-2222-3333-4444-555555555555" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111111111111:agentic-hr-test-alarms" }
  }
}

variables {
  name_prefix                         = "agentic-hr-test"
  runtime_id                          = "agentic_hr_test_agent-AbCdEfGhIj"
  approval_state_machine_arn          = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-approval"
  onboarding_state_machine_arn        = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-onboarding"
  nudge_state_machine_arn             = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-nightly-nudges"
  offboard_employee_state_machine_arn = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-offboard-employee"
  offboard_tenant_state_machine_arn   = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-offboard-tenant"
  reindex_state_machine_arn           = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-reindex-policy"
  dlq_name                            = "agentic-hr-test-async-dlq"
  price_in_micro_usd_per_1k           = 800
  price_out_micro_usd_per_1k          = 3200
  tool_log_groups = {
    get_pto_balance = "/aws/lambda/agentic-hr-test-get-pto-balance"
    escalate_to_hr  = "/aws/lambda/agentic-hr-test-escalate-to-hr"
  }
  api_log_groups = {
    inbox   = "/aws/lambda/agentic-hr-test-inbox-api"
    confirm = "/aws/lambda/agentic-hr-test-confirm-action"
  }
  lambda_function_names = ["agentic-hr-test-get-pto-balance", "agentic-hr-test-inbox-api", "agentic-hr-test-confirm-action"]
}

run "alarm_topic_is_encrypted_and_unsubscribed_by_default" {
  command = apply

  assert {
    condition     = aws_sns_topic.alarms.name == "agentic-hr-test-alarms"
    error_message = "topic name must be <prefix>-alarms"
  }

  assert {
    condition     = aws_sns_topic.alarms.kms_master_key_id != null
    error_message = "the alarm topic must be encrypted with a customer managed key"
  }

  assert {
    condition     = length(aws_sns_topic_subscription.email) == 0
    error_message = "no subscription without an email address"
  }

  assert {
    condition     = strcontains(aws_kms_key.alarms.policy, "arn:aws:cloudwatch:us-east-1:111111111111:alarm:agentic-hr-test-*") && strcontains(aws_kms_key.alarms.policy, "aws:SourceArn")
    error_message = "the CloudWatch grant must be limited to this prefix's alarms"
  }

  assert {
    condition     = aws_kms_key.alarms.enable_key_rotation
    error_message = "the alarm key must rotate"
  }
}

run "email_creates_one_subscription" {
  command = apply

  variables {
    alarm_email = "ops@example.com"
  }

  assert {
    condition     = length(aws_sns_topic_subscription.email) == 1 && aws_sns_topic_subscription.email[0].protocol == "email"
    error_message = "an email address must create one email subscription"
  }
}

run "metric_filters_use_the_log_event_names" {
  command = apply

  assert {
    condition     = aws_cloudwatch_log_group.agent.name == "/aws/bedrock-agentcore/runtimes/agentic_hr_test_agent-AbCdEfGhIj-DEFAULT" && aws_cloudwatch_log_group.agent.retention_in_days == 30 && aws_cloudwatch_log_group.agent.kms_key_id == null
    error_message = "the runtime log group is owned here, with retention"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.turn_latency.log_group_name == "/aws/bedrock-agentcore/runtimes/agentic_hr_test_agent-AbCdEfGhIj-DEFAULT"
    error_message = "agent filters must target the runtime log group derived from the runtime id"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.turn_latency.pattern == "{ $.event = \"agent_turn\" }" && one(aws_cloudwatch_log_metric_filter.turn_latency.metric_transformation).value == "$.latency_ms"
    error_message = "turn latency must come from agent_turn latency_ms"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.budget_exceeded.pattern == "{ $.event = \"budget_exceeded\" }"
    error_message = "budget filter must match budget_exceeded"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.confirm_without_action.pattern == "{ $.event = \"confirm_without_action\" }" && one(aws_cloudwatch_log_metric_filter.confirm_without_action.metric_transformation).name == "ConfirmWithoutAction"
    error_message = "confirm_without_action must be counted as ConfirmWithoutAction"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.tool_errors["get_pto_balance"].pattern == "\"tool_error\"" && aws_cloudwatch_log_metric_filter.tool_calls["get_pto_balance"].pattern == "\"tool_call\""
    error_message = "tool filters must match tool_call and tool_error"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.escalations.log_group_name == "/aws/lambda/agentic-hr-test-escalate-to-hr"
    error_message = "escalations are the tool_call lines of escalate_to_hr"
  }
}

run "alarms_notify_the_topic_and_ignore_missing_data" {
  command = apply

  assert {
    condition = alltrue([
      for a in [
        aws_cloudwatch_metric_alarm.tool_error_rate,
        aws_cloudwatch_metric_alarm.approval_failed,
        aws_cloudwatch_metric_alarm.onboarding_failed,
        aws_cloudwatch_metric_alarm.nudge_failed,
        aws_cloudwatch_metric_alarm.offboard_employee_failed,
        aws_cloudwatch_metric_alarm.offboard_tenant_failed,
        aws_cloudwatch_metric_alarm.budget_exceeded,
      ] : a.treat_missing_data == "notBreaching" && length(a.alarm_actions) == 1
    ])
    error_message = "every alarm must notify the topic and treat missing data as not breaching"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.approval_failed.metric_name == "ExecutionsFailed" && aws_cloudwatch_metric_alarm.approval_failed.threshold == 0 && aws_cloudwatch_metric_alarm.approval_failed.dimensions["StateMachineArn"] == var.approval_state_machine_arn
    error_message = "approval alarm: ExecutionsFailed > 0 on the approval machine"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.onboarding_failed.dimensions["StateMachineArn"] == var.onboarding_state_machine_arn
    error_message = "onboarding alarm must watch the onboarding machine"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.nudge_failed.metric_name == "ExecutionsFailed" && aws_cloudwatch_metric_alarm.nudge_failed.dimensions["StateMachineArn"] == var.nudge_state_machine_arn
    error_message = "nudge alarm must watch the nudge machine"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.offboard_employee_failed.dimensions["StateMachineArn"] == var.offboard_employee_state_machine_arn && aws_cloudwatch_metric_alarm.offboard_tenant_failed.dimensions["StateMachineArn"] == var.offboard_tenant_state_machine_arn && aws_cloudwatch_metric_alarm.offboard_tenant_failed.metric_name == "ExecutionsFailed"
    error_message = "offboarding alarms must watch their own machines"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.reindex_failed.metric_name == "ExecutionsFailed" && aws_cloudwatch_metric_alarm.reindex_failed.dimensions["StateMachineArn"] == var.reindex_state_machine_arn && aws_cloudwatch_metric_alarm.reindex_failed.threshold == 0
    error_message = "the re-index alarm must watch the re-index machine for failed executions"
  }

  assert {
    condition = alltrue([
      for n in ["agentic-hr-test-get-pto-balance", "agentic-hr-test-inbox-api", "agentic-hr-test-confirm-action"] :
      aws_cloudwatch_metric_alarm.lambda_errors[n].namespace == "AWS/Lambda" && aws_cloudwatch_metric_alarm.lambda_errors[n].metric_name == "Errors" && aws_cloudwatch_metric_alarm.lambda_errors[n].treat_missing_data == "notBreaching" && length(aws_cloudwatch_metric_alarm.lambda_errors[n].alarm_actions) == 1
    ])
    error_message = "each listed function gets an Errors alarm to the topic"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.budget_exceeded.metric_name == "BudgetExceeded" && aws_cloudwatch_metric_alarm.budget_exceeded.threshold == 1
    error_message = "budget alarm fires at one refusal"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.tool_error_rate.threshold == 5 && length(aws_cloudwatch_metric_alarm.tool_error_rate.metric_query) == 6
    error_message = "tool error rate alarm: > 5 percent from calls and errors"
  }
}

run "dashboard_names_its_widgets" {
  command = apply

  assert {
    condition     = aws_cloudwatch_dashboard.hr_agent.dashboard_name == "agentic-hr-test-hr-agent"
    error_message = "dashboard name must be <prefix>-hr-agent"
  }

  assert {
    condition     = strcontains(aws_cloudwatch_dashboard.hr_agent.dashboard_body, "setPeriodToTimeRange\":true")
    error_message = "the approvals widget must follow the dashboard range"
  }

  assert {
    condition = alltrue([
      for f in ["tokens_in", "tokens_out", "tenant_id", "latency_ms"] :
      !strcontains(aws_cloudwatch_dashboard.hr_agent.dashboard_body, "as ${f}")
    ])
    error_message = "a stats alias must not equal a source field (Logs Insights returns it blank)"
  }

  assert {
    condition = alltrue([
      for t in ["Turn latency", "Tool error rate", "Approvals started minus finished", "Escalation calls", "Tokens and estimated cost per tenant per day"] :
      strcontains(aws_cloudwatch_dashboard.hr_agent.dashboard_body, t)
    ])
    error_message = "dashboard must have the latency, error rate, approvals, escalations and cost widgets"
  }
}

run "api_lambdas_that_catch_their_errors_get_a_log_filter_and_alarm" {
  command = apply

  assert {
    condition = alltrue([
      for k in ["inbox", "confirm"] :
      strcontains(aws_cloudwatch_log_metric_filter.api_errors[k].pattern, "tool_error") && strcontains(aws_cloudwatch_log_metric_filter.api_errors[k].pattern, "${k}_error")
    ])
    error_message = "each API log group needs a filter on its error lines"
  }

  assert {
    condition     = aws_cloudwatch_log_metric_filter.api_errors["confirm"].log_group_name == "/aws/lambda/agentic-hr-test-confirm-action"
    error_message = "the confirm filter must watch the confirm log group"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.api_errors[0].metric_name == "ApiErrors" && aws_cloudwatch_metric_alarm.api_errors[0].threshold == 0 && length(aws_cloudwatch_metric_alarm.api_errors[0].alarm_actions) == 1
    error_message = "one ApiErrors alarm to the topic"
  }
}

run "async_dlq_alarm_fires_on_any_visible_message" {
  command = apply

  assert {
    condition     = aws_cloudwatch_metric_alarm.async_dlq_not_empty.alarm_name == "agentic-hr-test-async-dlq-not-empty" && aws_cloudwatch_metric_alarm.async_dlq_not_empty.namespace == "AWS/SQS" && aws_cloudwatch_metric_alarm.async_dlq_not_empty.metric_name == "ApproximateNumberOfMessagesVisible"
    error_message = "the alarm watches the visible message count of the queue in AWS/SQS"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.async_dlq_not_empty.dimensions["QueueName"] == "agentic-hr-test-async-dlq"
    error_message = "the alarm must watch the queue named by dlq_name"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.async_dlq_not_empty.statistic == "Maximum" && aws_cloudwatch_metric_alarm.async_dlq_not_empty.period == 300 && aws_cloudwatch_metric_alarm.async_dlq_not_empty.evaluation_periods == 1 && aws_cloudwatch_metric_alarm.async_dlq_not_empty.threshold == 0 && aws_cloudwatch_metric_alarm.async_dlq_not_empty.comparison_operator == "GreaterThanThreshold"
    error_message = "maximum over 5 minutes, one period, greater than zero"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.async_dlq_not_empty.treat_missing_data == "notBreaching" && contains(aws_cloudwatch_metric_alarm.async_dlq_not_empty.alarm_actions, aws_sns_topic.alarms.arn) && length(aws_cloudwatch_metric_alarm.async_dlq_not_empty.alarm_actions) == 1
    error_message = "missing data is fine and the alarm goes to the alarms topic"
  }
}

run "agent_unavailable_has_a_filter_and_an_alarm" {
  command = apply

  assert {
    condition     = aws_cloudwatch_log_metric_filter.agent_unavailable.pattern == "{ $.event = \"agent_unavailable\" }" && aws_cloudwatch_log_metric_filter.agent_unavailable.log_group_name == aws_cloudwatch_log_group.agent.name
    error_message = "the filter must match agent_unavailable events in the runtime log group"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.agent_unavailable.alarm_name == "agentic-hr-test-agent-unavailable" && aws_cloudwatch_metric_alarm.agent_unavailable.metric_name == "AgentUnavailable" && aws_cloudwatch_metric_alarm.agent_unavailable.namespace == aws_cloudwatch_log_metric_filter.agent_unavailable.metric_transformation[0].namespace
    error_message = "the alarm watches the metric the filter emits"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.agent_unavailable.statistic == "Sum" && aws_cloudwatch_metric_alarm.agent_unavailable.period == 300 && aws_cloudwatch_metric_alarm.agent_unavailable.evaluation_periods == 1 && aws_cloudwatch_metric_alarm.agent_unavailable.threshold == 3 && aws_cloudwatch_metric_alarm.agent_unavailable.comparison_operator == "GreaterThanOrEqualToThreshold"
    error_message = "sum of 3 or more in 5 minutes"
  }

  assert {
    condition     = aws_cloudwatch_metric_alarm.agent_unavailable.treat_missing_data == "notBreaching" && contains(aws_cloudwatch_metric_alarm.agent_unavailable.alarm_actions, aws_sns_topic.alarms.arn) && length(aws_cloudwatch_metric_alarm.agent_unavailable.alarm_actions) == 1
    error_message = "missing data is fine and the alarm goes to the alarms topic"
  }
}

run "tracing_is_off_by_default" {
  command = plan

  assert {
    condition     = length(aws_xray_trace_segment_destination.this) == 0 && length(aws_cloudwatch_log_delivery.traces) == 0
    error_message = "tracing must be opt-in, and Transaction Search set by one environment only"
  }
}

run "tracing_sends_runtime_and_gateway_spans_to_xray" {
  command = plan

  variables {
    runtime_arn               = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/agentic_hr_test_agent-AbCdEfGhIj"
    gateway_arn               = "arn:aws:bedrock-agentcore:us-east-1:111111111111:gateway/agentic-hr-test-tools-abc"
    trace_agentcore           = true
    enable_transaction_search = true
  }

  assert {
    condition     = aws_xray_trace_segment_destination.this[0].destination == "CloudWatchLogs"
    error_message = "Transaction Search must store spans in CloudWatch Logs"
  }

  assert {
    condition     = toset(keys(aws_cloudwatch_log_delivery_source.traces)) == toset(["runtime", "gateway"]) && alltrue([for s in aws_cloudwatch_log_delivery_source.traces : s.log_type == "TRACES"])
    error_message = "the runtime and the gateway must each have a TRACES delivery source"
  }

  assert {
    condition     = aws_cloudwatch_log_delivery_destination.xray[0].delivery_destination_type == "XRAY"
    error_message = "spans must go to X-Ray"
  }
}
