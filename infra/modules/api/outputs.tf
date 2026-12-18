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
