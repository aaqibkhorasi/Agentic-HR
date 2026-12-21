# Private, versioned bucket for the runtime's code zip. Each new zip gets a new
# version id, and the runtime points at that exact version.

data "aws_caller_identity" "current" {}
data "aws_region" "current" {}
data "aws_partition" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
  partition  = data.aws_partition.current.partition
}

resource "aws_s3_bucket" "artifacts" {
  bucket_prefix = "${var.name_prefix}-agent-artifacts-"
  force_destroy = var.artifacts_force_destroy
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = var.kms_key_arn
    }
    bucket_key_enabled = true
  }
}

# Old zips are only kept briefly, for a quick rollback.
resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
  depends_on = [aws_s3_bucket_versioning.artifacts]
}

resource "aws_s3_object" "agent" {
  bucket      = aws_s3_bucket.artifacts.id
  key         = "agent/agent.zip"
  source      = var.agent_zip_path
  source_hash = filebase64sha256(var.agent_zip_path)

  # Read back by make agent-versions to tell the stored zips apart.
  metadata = { "agent-version" = var.agent_version }

  depends_on = [
    aws_s3_bucket_versioning.artifacts,
    aws_s3_bucket_server_side_encryption_configuration.artifacts,
  ]
}

# The zip a rollback pins the runtime to. Its metadata names the agent version it was built
# with; zips uploaded before the metadata existed have none.
data "aws_s3_object" "pinned" {
  count = var.agent_artifact_version_id == null ? 0 : 1

  bucket     = aws_s3_bucket.artifacts.id
  key        = aws_s3_object.agent.key
  version_id = var.agent_artifact_version_id
}

locals {
  # The agent version the runtime runs: the pinned zip's, or this build's.
  runtime_agent_version = (
    var.agent_artifact_version_id == null
    ? var.agent_version
    : lookup(data.aws_s3_object.pinned[0].metadata, "agent-version", "unknown")
  )
}
