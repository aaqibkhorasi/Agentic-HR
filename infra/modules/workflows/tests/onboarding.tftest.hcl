mock_provider "aws" {
  mock_resource "aws_cloudwatch_event_bus" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:event-bus/agentic-hr-test-pto-events" }
  }

  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:rule/agentic-hr-test-pto-events/test-rule" }
  }

  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:111111111111:agentic-hr-test-async-dlq"
      url = "https://sqs.us-east-1.amazonaws.com/111111111111/agentic-hr-test-async-dlq"
    }
  }

  mock_data "aws_caller_identity" {
    defaults = { account_id = "111111111111" }
  }

  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }

  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }

  mock_data "aws_bedrock_inference_profile" {
    defaults = {
      inference_profile_arn = "arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.amazon.nova-pro-v1:0"
      models                = [{ model_arn = "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0" }]
    }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/agentic-hr-test-role" }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/test" }
  }

  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test-hold-for-decision" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111111111111:agentic-hr-test-notices" }
  }

  mock_resource "aws_sfn_state_machine" {
    defaults = { arn = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-approval" }
  }
}

variables {
  protected_tenants  = ["acme"]
  name_prefix        = "agentic-hr-test"
  table_name         = "agentic-hr-test-hr-agent"
  table_arn          = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test-hr-agent"
  table_stream_arn   = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test-hr-agent/stream/2026-01-01T00:00:00.000"
  kms_key_arn        = "arn:aws:kms:us-east-1:111111111111:key/test"
  user_pool_id       = "us-east-1_test"
  user_pool_arn      = "arn:aws:cognito-idp:us-east-1:111111111111:userpool/us-east-1_test"
  vector_bucket_name = "agentic-hr-test-policy-vectors"
  policy_index_name  = "policy-chunks"
  model_id           = "us.amazon.nova-pro-v1:0"
  policy_index_arn   = "arn:aws:s3vectors:us-east-1:111111111111:bucket/agentic-hr-test-policy-vectors/index/policy-chunks"
  # Any existing file works: the tests only need a hash.
  tools_zip_path = "versions.tf"
}


run "bundle_bucket_is_private_and_encrypted_with_the_data_key" {
  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.onboarding.block_public_acls,
      aws_s3_bucket_public_access_block.onboarding.block_public_policy,
      aws_s3_bucket_public_access_block.onboarding.ignore_public_acls,
      aws_s3_bucket_public_access_block.onboarding.restrict_public_buckets,
    ])
    error_message = "The bundle bucket must block all public access."
  }

  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.onboarding.rule).apply_server_side_encryption_by_default[0].sse_algorithm == "aws:kms"
    error_message = "The bundle bucket must use SSE-KMS."
  }

  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.onboarding.rule).apply_server_side_encryption_by_default[0].kms_master_key_id == var.kms_key_arn
    error_message = "The bundle bucket must use the data key."
  }

  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.onboarding.rule).bucket_key_enabled
    error_message = "The bucket key must be on."
  }

  assert {
    condition     = aws_s3_bucket_versioning.onboarding.versioning_configuration[0].status == "Enabled"
    error_message = "Bundles are versioned."
  }

  assert {
    condition     = aws_s3_bucket_ownership_controls.onboarding.rule[0].object_ownership == "BucketOwnerEnforced"
    error_message = "ACLs must be disabled."
  }

  assert {
    condition     = aws_s3_bucket.onboarding.bucket_prefix == "agentic-hr-test-onboarding-"
    error_message = "The bucket name must be generated from the prefix, so it is unique."
  }

  assert {
    condition     = one(aws_s3_bucket_lifecycle_configuration.onboarding.rule).noncurrent_version_expiration[0].noncurrent_days == 30 && one(aws_s3_bucket_lifecycle_configuration.onboarding.rule).abort_incomplete_multipart_upload[0].days_after_initiation == 7
    error_message = "Old versions expire after 30 days and stale uploads after 7."
  }

  assert {
    condition     = !aws_s3_bucket.onboarding.force_destroy
    error_message = "force_destroy is off unless the environment asks for it."
  }

  assert {
    condition     = jsondecode(aws_s3_bucket_policy.onboarding.policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    error_message = "Plain HTTP must be denied."
  }
}

run "steps_lambda_gets_its_environment" {
  assert {
    condition = (
      join(",", sort(keys(aws_lambda_function.onboarding_steps.environment[0].variables))) == "BUNDLE_BUCKET,POLICY_INDEX,TABLE_NAME,USER_POOL_ID,VECTOR_BUCKET"
      && aws_lambda_function.onboarding_steps.environment[0].variables["BUNDLE_BUCKET"] == aws_s3_bucket.onboarding.id
      && aws_lambda_function.onboarding_steps.environment[0].variables["TABLE_NAME"] == "agentic-hr-test-hr-agent"
      && aws_lambda_function.onboarding_steps.environment[0].variables["USER_POOL_ID"] == "us-east-1_test"
      && aws_lambda_function.onboarding_steps.environment[0].variables["VECTOR_BUCKET"] == "agentic-hr-test-policy-vectors"
      && aws_lambda_function.onboarding_steps.environment[0].variables["POLICY_INDEX"] == "policy-chunks"
    )
    error_message = "The steps Lambda needs exactly these five variables."
  }

  assert {
    condition     = aws_lambda_function.onboarding_steps.timeout == 300 && aws_lambda_function.onboarding_steps.memory_size == 512
    error_message = "index_handbook needs 300 seconds and 512 MB."
  }

  assert {
    condition     = aws_lambda_function.onboarding_steps.handler == "workflows.onboarding.steps.handler"
    error_message = "Wrong handler."
  }
}

run "steps_role_is_least_privilege" {
  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role_policy.onboarding_steps.policy).Statement :
      !contains(flatten([st.Action]), "dynamodb:Scan") && !contains(flatten([st.Action]), "dynamodb:Query")
    ])
    error_message = "The steps role must not scan or query the table."
  }

  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role_policy.onboarding_steps.policy).Statement :
      !contains(flatten([st.Resource]), "*")
    ])
    error_message = "No statement of the steps role may use a * resource."
  }

  assert {
    condition = alltrue([
      for st in jsondecode(aws_iam_role_policy.onboarding_steps.policy).Statement :
      !contains(flatten([st.Action]), "cognito-idp:AdminSetUserPassword")
    ])
    error_message = "Onboarding must never set a password."
  }

  assert {
    condition = one([
      for st in jsondecode(aws_iam_role_policy.onboarding_steps.policy).Statement :
      st.Resource if st.Sid == "ReadBundles"
    ]) == "${aws_s3_bucket.onboarding.arn}/tenants/*"
    error_message = "Bundles are read from tenants/* only."
  }
}

run "machine_role_only_uses_star_where_aws_requires" {
  assert {
    condition = join(",", sort([
      for st in jsondecode(aws_iam_role_policy.onboarding_machine.policy).Statement :
      st.Sid if contains(flatten([st.Resource]), "*")
    ])) == "DeliverLogs,Trace"
    error_message = "Only log delivery and tracing may use *."
  }
}

run "onboarding_runs_six_steps_in_order_and_fails_to_one_state" {
  assert {
    condition = join(",", [
      for n in ["Validate", "WriteRecords", "CreateUsers", "IndexHandbook", "SetBudget", "Activate"] :
      jsondecode(aws_sfn_state_machine.onboarding.definition).States[n].Parameters.Payload.step
    ]) == "validate,write_records,create_users,index_handbook,set_budget,activate"
    error_message = "The six steps must be called with their own names."
  }

  assert {
    condition = [
      for n in ["Validate", "WriteRecords", "CreateUsers", "IndexHandbook", "SetBudget", "Activate"] :
      jsondecode(aws_sfn_state_machine.onboarding.definition).States[n].Next
    ] == ["WriteRecords", "CreateUsers", "IndexHandbook", "SetBudget", "Activate", "Succeed"]
    error_message = "The steps must chain in order and end in Succeed."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.onboarding.definition).StartAt == "Validate"
    error_message = "Validate comes first."
  }

  assert {
    condition = alltrue([
      for n in ["Validate", "WriteRecords", "CreateUsers", "IndexHandbook", "SetBudget", "Activate"] :
      jsondecode(aws_sfn_state_machine.onboarding.definition).States[n].Catch[0].Next == "Failed"
      && jsondecode(aws_sfn_state_machine.onboarding.definition).States[n].Catch[0].ErrorEquals[0] == "States.ALL"
    ])
    error_message = "Every step must catch all errors into Failed."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.onboarding.definition).States.Failed.Type == "Fail"
    error_message = "Failed must be a Fail state."
  }

  assert {
    condition = alltrue([
      for n in ["Validate", "WriteRecords", "CreateUsers", "IndexHandbook", "SetBudget", "Activate"] :
      jsondecode(aws_sfn_state_machine.onboarding.definition).States[n].Retry[0].MaxAttempts == 3
    ])
    error_message = "Service errors retry three times."
  }

  assert {
    condition     = aws_sfn_state_machine.onboarding.type == "STANDARD" && aws_sfn_state_machine.onboarding.logging_configuration[0].level == "ERROR"
    error_message = "A Standard machine that logs errors."
  }
}
