output "user_pool_id" {
  description = "Cognito user pool id."
  value       = module.auth.user_pool_id
}

output "user_pool_client_id" {
  description = "Web app client id."
  value       = module.auth.client_id
}

output "issuer_url" {
  description = "Token issuer URL for JWT authorizers."
  value       = module.auth.issuer_url
}

output "jwks_url" {
  description = "JSON Web Key Set URL for verifying tokens."
  value       = module.auth.jwks_url
}

output "table_name" {
  description = "Application DynamoDB table."
  value       = module.data.table_name
}

output "table_arn" {
  description = "ARN of the application table."
  value       = module.data.table_arn
}
