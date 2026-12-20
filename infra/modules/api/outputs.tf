output "api_id" {
  description = "HTTP API id."
  value       = aws_apigatewayv2_api.this.id
}

output "api_url" {
  description = "Chat endpoint: POST with a Cognito access token."
  value       = "${aws_apigatewayv2_api.this.api_endpoint}/chat"
}

output "access_log_group" {
  description = "CloudWatch log group with the API access logs."
  value       = aws_cloudwatch_log_group.access.name
}

output "api_endpoint" {
  description = "Base URL of the API (no path); the web app adds /chat and /inbox."
  value       = aws_apigatewayv2_api.this.api_endpoint
}

output "inbox_function_name" {
  description = "Name of the inbox API function."
  value       = aws_lambda_function.inbox.function_name
}

output "confirm_function_name" {
  description = "Name of the confirm-action function."
  value       = aws_lambda_function.confirm.function_name
}

output "api_log_groups" {
  description = "Log groups of the API Lambdas that catch their own errors, keyed by function."
  value = {
    inbox   = aws_cloudwatch_log_group.inbox.name
    confirm = aws_cloudwatch_log_group.confirm.name
  }
}

output "admin_function_name" {
  description = "Name of the HR admin API function."
  value       = aws_lambda_function.admin.function_name
}
