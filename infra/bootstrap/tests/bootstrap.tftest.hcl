# Runs at plan time only: the bucket has prevent_destroy, so a test apply could
# not be torn down. override_during = plan gives mocked values during plan.

mock_provider "aws" {
  override_during = plan

  mock_data "aws_region" {
    defaults = {
      region = "us-east-1"
    }
  }

  mock_resource "aws_s3_bucket" {
    defaults = {
      id  = "agentic-hr-tfstate-a1b2c3d4"
      arn = "arn:aws:s3:::agentic-hr-tfstate-a1b2c3d4"
    }
  }
}

mock_provider "random" {
  override_during = plan

  mock_resource "random_id" {
    defaults = {
      hex = "a1b2c3d4"
    }
  }
}

run "bucket_name_has_random_suffix" {
  command = plan

  assert {
    condition     = aws_s3_bucket.state.bucket == "agentic-hr-tfstate-a1b2c3d4"
    error_message = "Bucket name must be the project prefix plus the random suffix."
  }

  assert {
    condition     = output.state_bucket_name == "agentic-hr-tfstate-a1b2c3d4" && output.region == "us-east-1"
    error_message = "Outputs must give the bucket name and region for backend config."
  }
}

run "versioning_is_enabled" {
  command = plan

  assert {
    condition     = aws_s3_bucket_versioning.state.versioning_configuration[0].status == "Enabled"
    error_message = "Versioning must be on so a bad state write can be rolled back."
  }
}

run "state_is_encrypted" {
  command = plan

  assert {
    condition = one([
      for r in aws_s3_bucket_server_side_encryption_configuration.state.rule :
      r.apply_server_side_encryption_by_default[0].sse_algorithm
    ]) == "AES256"
    error_message = "State must be encrypted at rest with SSE-S3."
  }
}

run "public_access_is_blocked" {
  command = plan

  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.state.block_public_acls,
      aws_s3_bucket_public_access_block.state.block_public_policy,
      aws_s3_bucket_public_access_block.state.ignore_public_acls,
      aws_s3_bucket_public_access_block.state.restrict_public_buckets,
    ])
    error_message = "All four public access blocks must be on."
  }

  assert {
    condition     = aws_s3_bucket_ownership_controls.state.rule[0].object_ownership == "BucketOwnerEnforced"
    error_message = "ACLs must be off: the bucket owner owns every object."
  }
}

run "only_tls_requests_are_allowed" {
  command = plan

  assert {
    condition = anytrue([
      for s in jsondecode(aws_s3_bucket_policy.state.policy).Statement :
      s.Effect == "Deny" && s.Action == "s3:*" && s.Principal == "*" &&
      s.Condition.Bool["aws:SecureTransport"] == "false"
    ])
    error_message = "The bucket policy must deny every request that does not use TLS."
  }
}

run "old_versions_and_uploads_are_cleaned_up" {
  command = plan

  assert {
    condition     = aws_s3_bucket_lifecycle_configuration.state.rule[0].noncurrent_version_expiration[0].noncurrent_days == 90
    error_message = "Old state versions must expire after 90 days."
  }

  assert {
    condition     = aws_s3_bucket_lifecycle_configuration.state.rule[0].abort_incomplete_multipart_upload[0].days_after_initiation == 7
    error_message = "Incomplete uploads must be cleaned up after 7 days."
  }
}
