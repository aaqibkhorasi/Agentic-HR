# AgentCore service traces: the runtime and the gateway send their spans to X-Ray, and
# CloudWatch Transaction Search stores them as structured logs, so the AgentCore
# observability page shows each invocation and each gateway tool call.
#
# Transaction Search is one setting per account and Region, so only one environment may
# manage it (enable_transaction_search). The spans are made by AgentCore itself: they hold
# ids, names, timings and status, not the user's messages or the model's answers.

locals {
  traced = {
    runtime = var.runtime_arn
    gateway = var.gateway_arn
  }
}

resource "aws_cloudwatch_log_resource_policy" "transaction_search" {
  count       = var.enable_transaction_search ? 1 : 0
  policy_name = "${var.name_prefix}-transaction-search"
  policy_document = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TransactionSearchXRayAccess"
      Effect    = "Allow"
      Principal = { Service = "xray.amazonaws.com" }
      Action    = "logs:PutLogEvents"
      Resource = [
        "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:aws/spans:*",
        "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/aws/application-signals/data:*",
      ]
      Condition = {
        ArnLike      = { "aws:SourceArn" = "arn:${local.partition}:xray:${local.region}:${local.account_id}:*" }
        StringEquals = { "aws:SourceAccount" = local.account_id }
      }
    }]
  })
}

resource "aws_xray_trace_segment_destination" "this" {
  count       = var.enable_transaction_search ? 1 : 0
  destination = "CloudWatchLogs"
  depends_on  = [aws_cloudwatch_log_resource_policy.transaction_search]
}

resource "aws_cloudwatch_log_delivery_destination" "xray" {
  count                     = var.trace_agentcore ? 1 : 0
  name                      = "${var.name_prefix}-traces"
  delivery_destination_type = "XRAY"
}

resource "aws_cloudwatch_log_delivery_source" "traces" {
  for_each     = var.trace_agentcore ? local.traced : {}
  name         = "${var.name_prefix}-${each.key}-traces"
  log_type     = "TRACES"
  resource_arn = each.value
}

resource "aws_cloudwatch_log_delivery" "traces" {
  for_each                 = var.trace_agentcore ? local.traced : {}
  delivery_source_name     = aws_cloudwatch_log_delivery_source.traces[each.key].name
  delivery_destination_arn = aws_cloudwatch_log_delivery_destination.xray[0].arn
  depends_on               = [aws_xray_trace_segment_destination.this]
}
