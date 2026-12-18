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
