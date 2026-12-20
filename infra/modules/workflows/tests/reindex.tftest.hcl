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
      models = [
        { model_arn = "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0" },
      ]
    }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/agentic-hr-test-role" }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/test" }
  }

  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test-fn" }
  }

  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::agentic-hr-test-onboarding" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111111111111:agentic-hr-test-notices" }
  }

  mock_resource "aws_sfn_state_machine" {
    defaults = { arn = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-offboard" }
  }
}

variables {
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
  tools_zip_path     = "versions.tf"
  protected_tenants  = ["acme", "globex"]
}

run "reindex_role_has_only_the_index_permissions" {
  assert {
    condition     = join(",", sort([for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Sid])) == "EmbedHandbook,ReadHandbooks,UseDataKey,UseTable,WriteOwnLogs,WritePolicyVectors"
    error_message = "the re-index role holds the onboarding index permissions only"
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Resource if s.Sid == "ReadHandbooks"][0] == "arn:aws:s3:::agentic-hr-test-onboarding/tenants/*/handbook.md"
      && [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Action if s.Sid == "ReadHandbooks"][0] == ["s3:GetObject", "s3:GetObjectVersion"]
      && [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Action if s.Sid == "UseTable"][0] == ["dynamodb:GetItem", "dynamodb:PutItem"]
      && [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Resource if s.Sid == "UseTable"][0] == var.table_arn
    )
    error_message = "read only the handbook file, current or by version; get and put on the table"
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Action if s.Sid == "WritePolicyVectors"][0] == ["s3vectors:PutVectors", "s3vectors:DeleteVectors"]
      && [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Resource if s.Sid == "WritePolicyVectors"][0] == var.policy_index_arn
      && endswith([for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Resource if s.Sid == "EmbedHandbook"][0], "foundation-model/amazon.titan-embed-text-v2:0")
      && [for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Resource if s.Sid == "UseDataKey"][0] == var.kms_key_arn
    )
    error_message = "vectors on the policy index, InvokeModel on the embedding model, the data key"
  }

  assert {
    condition     = alltrue([for s in jsondecode(aws_iam_role_policy.reindex.policy).Statement : s.Resource != "*"])
    error_message = "no wildcard resource on the re-index role"
  }
}

run "reindex_function_and_machine" {
  assert {
    condition = (
      aws_lambda_function.reindex.function_name == "agentic-hr-test-reindex-policy"
      && aws_lambda_function.reindex.handler == "workflows.policy.reindex.handler"
      && aws_lambda_function.reindex.environment[0].variables["BUNDLE_BUCKET"] == aws_s3_bucket.onboarding.id
      && aws_lambda_function.reindex.environment[0].variables["POLICY_INDEX"] == "policy-chunks"
      && aws_lambda_function.reindex.environment[0].variables["VECTOR_BUCKET"] == "agentic-hr-test-policy-vectors"
      && aws_lambda_function.reindex.environment[0].variables["TABLE_NAME"] == var.table_name
    )
    error_message = "the re-index function: name, handler and index environment"
  }

  assert {
    condition     = aws_sfn_state_machine.reindex.name == "agentic-hr-test-reindex-policy" && aws_sfn_state_machine.reindex.type == "STANDARD"
    error_message = "a Standard machine named <prefix>-reindex-policy"
  }

  assert {
    condition = (
      length(keys(jsondecode(aws_sfn_state_machine.reindex.definition).States)) == 1
      && jsondecode(aws_sfn_state_machine.reindex.definition).States.IndexHandbook.Retry[0].ErrorEquals == ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"]
      && jsondecode(aws_sfn_state_machine.reindex.definition).States.IndexHandbook.Retry[0].MaxAttempts == 3
    )
    error_message = "one Task that retries Lambda service errors"
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.reindex_machine.policy).Statement : s.Resource if s.Sid == "InvokeFunction"][0] == aws_lambda_function.reindex.arn
    error_message = "the machine may invoke only the re-index function"
  }
}
