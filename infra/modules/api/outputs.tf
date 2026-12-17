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
