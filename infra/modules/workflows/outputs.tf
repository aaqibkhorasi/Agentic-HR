output "state_machine_arn" {
  description = "ARN of the approval state machine."
  value       = aws_sfn_state_machine.approval.arn
}

output "notices_topic_arn" {
  description = "SNS topic for approval notices; subscribers filter on kind and recipient_id."
  value       = aws_sns_topic.notices.arn
}

output "hold_function_name" {
  description = "Name of the hold_for_decision function."
  value       = aws_lambda_function.hold.function_name
}

output "onboarding_state_machine_arn" {
  description = "ARN of the tenant onboarding state machine."
  value       = aws_sfn_state_machine.onboarding.arn
}

output "onboarding_bucket_name" {
  description = "Bucket the operator uploads tenant bundles to (tenants/<tenant_id>/)."
  value       = aws_s3_bucket.onboarding.id
}

output "onboarding_steps_function_name" {
  description = "Name of the onboarding steps function."
  value       = aws_lambda_function.onboarding_steps.function_name
}

output "brief_function_name" {
  description = "Name of the briefing function."
  value       = aws_lambda_function.brief.function_name
}

output "nudge_function_name" {
  description = "Name of the nightly nudge function."
  value       = aws_lambda_function.nudges.function_name
}

output "nudge_state_machine_arn" {
  description = "ARN of the nightly nudge state machine."
  value       = aws_sfn_state_machine.nudges.arn
}

output "offboard_employee_function_name" {
  description = "Name of the employee deletion function."
  value       = aws_lambda_function.offboard_employee.function_name
}

output "offboard_employee_state_machine_arn" {
  description = "ARN of the operator-run employee offboarding state machine."
  value       = aws_sfn_state_machine.offboard_employee.arn
}

output "offboard_tenant_function_name" {
  description = "Name of the tenant offboarding function."
  value       = aws_lambda_function.offboard_tenant.function_name
}

output "offboard_tenant_state_machine_arn" {
  description = "ARN of the operator-run tenant offboarding state machine."
  value       = aws_sfn_state_machine.offboard_tenant.arn
}

output "async_dlq_name" {
  description = "Name of the dead-letter queue for the approval pipe and the nightly nudge schedule."
  value       = aws_sqs_queue.async_dlq.name
}

output "async_dlq_arn" {
  description = "ARN of the dead-letter queue for the approval pipe and the nightly nudge schedule."
  value       = aws_sqs_queue.async_dlq.arn
}
