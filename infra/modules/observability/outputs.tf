output "dashboard_name" {
  description = "CloudWatch dashboard for the HR agent."
  value       = aws_cloudwatch_dashboard.hr_agent.dashboard_name
}

output "dashboard_url" {
  description = "Console address of the dashboard."
  value       = "https://${local.region}.console.${local.partition == "aws" ? "aws.amazon.com" : "amazonaws.com"}/cloudwatch/home?region=${local.region}#dashboards/dashboard/${aws_cloudwatch_dashboard.hr_agent.dashboard_name}"
}

output "alarm_topic_arn" {
  description = "SNS topic the alarms publish to."
  value       = aws_sns_topic.alarms.arn
}

output "metric_namespace" {
  description = "CloudWatch namespace of the log-derived metrics."
  value       = local.namespace
}

output "alarm_names" {
  description = "Names of the alarms."
  value = concat([
    aws_cloudwatch_metric_alarm.tool_error_rate.alarm_name,
    aws_cloudwatch_metric_alarm.approval_failed.alarm_name,
    aws_cloudwatch_metric_alarm.onboarding_failed.alarm_name,
    aws_cloudwatch_metric_alarm.budget_exceeded.alarm_name,
  ], [for a in aws_cloudwatch_metric_alarm.lambda_errors : a.alarm_name])
}

output "agent_log_group" {
  description = "Log group of the agent runtime."
  value       = aws_cloudwatch_log_group.agent.name
}
