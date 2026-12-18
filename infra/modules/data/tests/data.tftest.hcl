mock_provider "aws" {
  mock_resource "aws_kms_key" {
    defaults = {
      arn    = "arn:aws:kms:us-east-1:111111111111:key/00000000-0000-4000-8000-000000000001"
      key_id = "00000000-0000-4000-8000-000000000001"
    }
  }

  mock_resource "aws_dynamodb_table" {
    defaults = {
      arn        = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test-hr-agent"
      stream_arn = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test-hr-agent/stream/2026-01-01T00:00:00.000"
    }
  }

  mock_resource "aws_s3vectors_vector_bucket" {
    defaults = {
      vector_bucket_arn = "arn:aws:s3vectors:us-east-1:111111111111:bucket/agentic-hr-test-policy-vectors"
    }
  }

  mock_resource "aws_s3vectors_index" {
    defaults = {
      index_arn = "arn:aws:s3vectors:us-east-1:111111111111:bucket/agentic-hr-test-policy-vectors/index/policy-chunks"
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "111111111111"
    }
  }

  mock_data "aws_region" {
    defaults = {
      region = "us-east-1"
    }
  }

  mock_data "aws_partition" {
    defaults = {
      partition = "aws"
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

run "vector_bucket_and_index" {
  assert {
    condition     = aws_s3vectors_vector_bucket.policy.vector_bucket_name == "agentic-hr-test-policy-vectors"
    error_message = "Vector bucket name must be <name_prefix>-policy-vectors."
  }

  assert {
    condition     = aws_s3vectors_index.policy.index_name == "policy-chunks" && aws_s3vectors_index.policy.vector_bucket_name == aws_s3vectors_vector_bucket.policy.vector_bucket_name
    error_message = "Index policy-chunks must live in the policy vector bucket."
  }

  assert {
    condition     = aws_s3vectors_index.policy.dimension == 1024 && aws_s3vectors_index.policy.distance_metric == "cosine" && aws_s3vectors_index.policy.data_type == "float32"
    error_message = "Index must be float32, 1024 dimensions, cosine (Titan Text Embeddings v2)."
  }

  assert {
    condition     = toset(aws_s3vectors_index.policy.metadata_configuration[0].non_filterable_metadata_keys) == toset(["chunk_text"])
    error_message = "chunk_text must be the only non-filterable key, so tenant_id stays filterable."
  }
}

run "vector_bucket_encrypted_with_module_kms_key" {
  assert {
    condition     = aws_s3vectors_vector_bucket.policy.encryption_configuration[0].sse_type == "aws:kms"
    error_message = "The vector bucket must use SSE-KMS."
  }

  assert {
    condition     = aws_s3vectors_vector_bucket.policy.encryption_configuration[0].kms_key_arn == aws_kms_key.data.arn
    error_message = "The vector bucket must use the module's KMS key."
  }
}

run "key_policy_allows_vector_indexing" {
  assert {
    condition = one([
      for st in jsondecode(aws_kms_key.data.policy).Statement : st
      if try(st.Principal.Service, "") == "indexing.s3vectors.amazonaws.com"
    ]).Action == "kms:Decrypt"
    error_message = "The S3 Vectors indexing service may only call kms:Decrypt."
  }

  assert {
    condition = one([
      for st in jsondecode(aws_kms_key.data.policy).Statement : st
      if try(st.Principal.Service, "") == "indexing.s3vectors.amazonaws.com"
      ]).Condition == {
      StringEquals = { "aws:SourceAccount" = "111111111111" }
      ArnLike      = { "aws:SourceArn" = "arn:aws:s3vectors:us-east-1:111111111111:bucket/*" }
    }
    error_message = "The indexing service statement must be limited to this account's vector buckets."
  }

  assert {
    condition = one([
      for st in jsondecode(aws_kms_key.data.policy).Statement : st
      if try(st.Principal.AWS, "") == "arn:aws:iam::111111111111:root"
    ]).Action == "kms:*"
    error_message = "The account root statement must stay, so IAM policies keep deciding access."
  }

  assert {
    condition     = length(jsondecode(aws_kms_key.data.policy).Statement) == 2
    error_message = "The key policy has exactly two statements."
  }
}

run "vectors_force_destroy_follows_variable" {
  assert {
    condition     = aws_s3vectors_vector_bucket.policy.force_destroy == false
    error_message = "force_destroy must be off by default."
  }
}

run "vectors_force_destroy_on" {
  variables {
    vectors_force_destroy = true
  }

  assert {
    condition     = aws_s3vectors_vector_bucket.policy.force_destroy
    error_message = "vectors_force_destroy = true must set force_destroy."
  }
}

run "vector_outputs" {
  assert {
    condition     = output.vector_bucket_name == "agentic-hr-test-policy-vectors" && output.vector_bucket_arn == aws_s3vectors_vector_bucket.policy.vector_bucket_arn
    error_message = "Outputs must give the vector bucket name and ARN."
  }

  assert {
    condition     = output.policy_index_name == "policy-chunks" && output.policy_index_arn == aws_s3vectors_index.policy.index_arn
    error_message = "Outputs must give the policy index name and ARN."
  }
}

run "stream_carries_new_images" {
  assert {
    condition     = aws_dynamodb_table.main.stream_enabled && aws_dynamodb_table.main.stream_view_type == "NEW_IMAGE"
    error_message = "The table stream must be on and carry new images."
  }

  assert {
    condition     = output.table_stream_arn == aws_dynamodb_table.main.stream_arn
    error_message = "The stream ARN must be an output."
  }
}
