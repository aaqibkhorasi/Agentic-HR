output "state_bucket_name" {
  description = "Bucket that holds Terraform state for infra/envs/*."
  value       = aws_s3_bucket.state.bucket
}

output "region" {
  description = "Region of the state bucket."
  value       = data.aws_region.current.region
}
