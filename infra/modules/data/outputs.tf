output "table_name" {
  description = "Name of the single application table."
  value       = aws_dynamodb_table.main.name
}

output "table_arn" {
  description = "ARN of the application table."
  value       = aws_dynamodb_table.main.arn
}

output "table_stream_arn" {
  description = "ARN of the table stream (new images of items)."
  value       = aws_dynamodb_table.main.stream_arn
}

output "gsi1_name" {
  description = "Index for a manager's pending queue."
  value       = "GSI1"
}

output "kms_key_arn" {
  description = "KMS key that encrypts application data."
  value       = aws_kms_key.data.arn
}

output "vector_bucket_name" {
  description = "Vector bucket for policy chunks."
  value       = aws_s3vectors_vector_bucket.policy.vector_bucket_name
}

output "vector_bucket_arn" {
  description = "ARN of the policy vector bucket."
  value       = aws_s3vectors_vector_bucket.policy.vector_bucket_arn
}

output "policy_index_name" {
  description = "Shared policy index; every query filters on tenant_id."
  value       = aws_s3vectors_index.policy.index_name
}

output "policy_index_arn" {
  description = "ARN of the policy index."
  value       = aws_s3vectors_index.policy.index_arn
}
