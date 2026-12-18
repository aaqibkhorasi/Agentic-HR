output "pre_token_function_name" {
  description = "Name of the pre token generation function."
  value       = aws_lambda_function.pre_token.function_name
}

output "user_pool_id" {
  description = "Cognito user pool id."
  value       = aws_cognito_user_pool.this.id
}

output "user_pool_arn" {
  description = "Cognito user pool ARN."
  value       = aws_cognito_user_pool.this.arn
}

output "client_id" {
  description = "Web app client id. Used as the allowed client for API Gateway and AgentCore."
  value       = aws_cognito_user_pool_client.web.id
}

output "issuer_url" {
  description = "Token issuer URL for JWT authorizers."
  value       = "https://${aws_cognito_user_pool.this.endpoint}"
}

output "jwks_url" {
  description = "JSON Web Key Set URL for verifying tokens."
  value       = "https://${aws_cognito_user_pool.this.endpoint}/.well-known/jwks.json"
}

output "domain" {
  description = "Hosted sign-in host, without https://."
  value       = "${aws_cognito_user_pool_domain.this.domain}.auth.${data.aws_region.current.region}.amazoncognito.com"
}
