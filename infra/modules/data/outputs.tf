output "table_name" {
  description = "Name of the single application table."
  value       = aws_dynamodb_table.main.name
}

output "table_arn" {
  description = "ARN of the application table."
  value       = aws_dynamodb_table.main.arn
}

output "gsi1_name" {
  description = "Index for a manager's pending queue."
  value       = "GSI1"
}

output "kms_key_arn" {
  description = "KMS key that encrypts application data."
  value       = aws_kms_key.data.arn
}
