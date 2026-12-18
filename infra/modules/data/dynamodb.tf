# Single table for tenants, employees, balances, requests, audit and usage.
# Every partition key, including GSI1PK, starts with TENANT#<tenant_id>, so the
# IAM LeadingKeys guard can limit any query to one tenant.
#
# Idempotency does not use an index: each write tool puts a
# TENANT#<tenant_id>#IDEM#<key> item with attribute_not_exists(PK) in the same
# transaction as the write. Index reads are eventually consistent and could
# miss a concurrent retry.
resource "aws_dynamodb_table" "main" {
  name                        = "${var.name_prefix}-hr-agent"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "PK"
  range_key                   = "SK"
  deletion_protection_enabled = var.deletion_protection

  # New items start the approval workflow through an EventBridge Pipe, so a
  # request cannot be saved without a workflow following.
  stream_enabled   = true
  stream_view_type = "NEW_IMAGE"

  attribute {
    name = "PK"
    type = "S"
  }

  attribute {
    name = "SK"
    type = "S"
  }

  attribute {
    name = "GSI1PK"
    type = "S"
  }

  attribute {
    name = "GSI1SK"
    type = "S"
  }

  # Manager's pending queue:
  # GSI1PK = TENANT#<tenant_id>#APPROVER#<manager_id>
  # GSI1SK = STATUS#PENDING#<created_at>
  # HR ticket queue (escalate_to_hr):
  # GSI1PK = TENANT#<tenant_id>#HRQUEUE
  # GSI1SK = <created_at>#<ticket_id>
  global_secondary_index {
    name            = "GSI1"
    projection_type = "ALL"

    key_schema {
      attribute_name = "GSI1PK"
      key_type       = "HASH"
    }

    key_schema {
      attribute_name = "GSI1SK"
      key_type       = "RANGE"
    }
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.data.arn
  }

  # Idempotency records now; conversations later (P6).
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }
}
