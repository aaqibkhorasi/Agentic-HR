mock_provider "aws" {
  mock_resource "aws_kms_key" {
    defaults = {
      arn    = "arn:aws:kms:us-east-1:111111111111:key/00000000-0000-4000-8000-000000000001"
      key_id = "00000000-0000-4000-8000-000000000001"
    }
  }

  mock_resource "aws_dynamodb_table" {
    defaults = {
      arn = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test-hr-agent"
    }
  }
}

variables {
  name_prefix = "agentic-hr-test"
}

run "table_name_and_keys" {
  assert {
    condition     = aws_dynamodb_table.main.name == "agentic-hr-test-hr-agent"
    error_message = "Table name must be <name_prefix>-hr-agent."
  }

  assert {
    condition     = aws_dynamodb_table.main.hash_key == "PK" && aws_dynamodb_table.main.range_key == "SK"
    error_message = "Table keys must be PK (hash) and SK (range)."
  }

  assert {
    condition = alltrue([
      for a in aws_dynamodb_table.main.attribute : a.type == "S"
    ])
    error_message = "All key attributes must be strings."
  }
}

run "billing_is_on_demand" {
  assert {
    condition     = aws_dynamodb_table.main.billing_mode == "PAY_PER_REQUEST"
    error_message = "The table must be on-demand so it costs nothing when idle."
  }
}

run "encrypted_with_module_kms_key" {
  assert {
    condition     = aws_dynamodb_table.main.server_side_encryption[0].enabled
    error_message = "Encryption with a customer managed key must be enabled."
  }

  assert {
    condition     = aws_dynamodb_table.main.server_side_encryption[0].kms_key_arn == aws_kms_key.data.arn
    error_message = "The table must use the module's KMS key."
  }

  assert {
    condition     = aws_kms_key.data.enable_key_rotation
    error_message = "KMS key rotation must be on."
  }

  assert {
    condition     = aws_kms_alias.data.name == "alias/agentic-hr-test-data"
    error_message = "The key alias must be alias/<name_prefix>-data."
  }
}

run "recovery_and_ttl" {
  assert {
    condition     = aws_dynamodb_table.main.point_in_time_recovery[0].enabled
    error_message = "Point-in-time recovery must be on."
  }

  assert {
    condition     = aws_dynamodb_table.main.ttl[0].enabled && aws_dynamodb_table.main.ttl[0].attribute_name == "expires_at"
    error_message = "TTL must be on for the expires_at attribute."
  }
}

run "manager_queue_index_only" {
  assert {
    condition     = length(aws_dynamodb_table.main.global_secondary_index) == 1
    error_message = "Only GSI1 exists; idempotency uses records in the write transaction, not an index."
  }

  assert {
    condition = one([
      for g in aws_dynamodb_table.main.global_secondary_index :
      g.projection_type == "ALL" && [for k in g.key_schema : "${k.attribute_name}:${k.key_type}"] == ["GSI1PK:HASH", "GSI1SK:RANGE"]
      if g.name == "GSI1"
    ])
    error_message = "GSI1 must use GSI1PK/GSI1SK with projection ALL."
  }
}

run "deletion_protection_follows_variable" {
  variables {
    deletion_protection = true
  }

  assert {
    condition     = aws_dynamodb_table.main.deletion_protection_enabled
    error_message = "deletion_protection = true must protect the table."
  }
}

run "outputs" {
  assert {
    condition     = output.table_name == "agentic-hr-test-hr-agent" && output.table_arn == aws_dynamodb_table.main.arn
    error_message = "Outputs must give the table name and ARN."
  }

  assert {
    condition     = output.kms_key_arn == aws_kms_key.data.arn && output.gsi1_name == "GSI1"
    error_message = "Outputs must give the KMS key ARN and the GSI1 name."
  }
}
