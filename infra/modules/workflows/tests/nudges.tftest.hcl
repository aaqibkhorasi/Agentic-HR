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
    defaults = { arn = "arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test-nudges" }
  }

  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111111111111:agentic-hr-test-notices" }
  }

  mock_resource "aws_sfn_state_machine" {
    defaults = { arn = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-nightly-nudges" }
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
  agent_version      = "abc123def456"
  tools_zip_path     = "versions.tf"
  nudge_tenants      = ["acme", "globex"]
}

run "data_role_statements_are_scoped_to_the_session_tenant" {
  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement : s.Action if s.Sid == "ReadTenantData"][0] == ["dynamodb:GetItem", "dynamodb:Query"]
      && [for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "ReadTenantData"][0] == ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
    )
    error_message = "Reads: GetItem and Query on the tenant's keys."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement : s.Action if s.Sid == "ClaimAndReleaseNudges"][0] == ["dynamodb:PutItem", "dynamodb:DeleteItem"]
      && [for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "ClaimAndReleaseNudges"][0] == ["TENANT#$${aws:PrincipalTag/tenant_id}#NUDGE#*"]
    )
    error_message = "PutItem and DeleteItem only on the tenant's NUDGE keys."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement : s.Action if s.Sid == "PutAuditItems"][0] == ["dynamodb:PutItem"]
      && [for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "PutAuditItems"][0] == ["TENANT#$${aws:PrincipalTag/tenant_id}#AUDIT#*"]
    )
    error_message = "PutItem only on the tenant's AUDIT keys."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.nudges_data.policy).Statement :
      s.Resource != var.table_arn || s.Condition.Null["dynamodb:LeadingKeys"] == "false"
    ])
    error_message = "Every table statement must require the LeadingKeys condition."
  }
}

run "no_update_scan_or_bedrock" {
  assert {
    condition = alltrue([
      for p in [aws_iam_role_policy.nudges_data.policy, aws_iam_role_policy.nudges.policy] :
      !strcontains(p, "UpdateItem") && !strcontains(p, "Scan") && !strcontains(p, "bedrock")
    ])
    error_message = "The nudge roles must not allow UpdateItem, Scan or Bedrock."
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.nudges_data.policy, "sns:")
    error_message = "The data role carries table and key access only."
  }
}

run "function_publishes_to_the_notices_topic_and_assumes_the_data_role" {
  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.nudges.policy).Statement : s.Action if s.Sid == "PublishNotices"][0] == "sns:Publish"
      && [for s in jsondecode(aws_iam_role_policy.nudges.policy).Statement : s.Resource if s.Sid == "PublishNotices"][0] == aws_sns_topic.notices.arn
    )
    error_message = "sns:Publish on the notices topic only."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.nudges.policy).Statement : s.Resource if s.Sid == "AssumeDataRole"][0] == aws_iam_role.nudges_data.arn
    error_message = "The function may assume only its data role."
  }

  assert {
    condition     = jsondecode(aws_iam_role.nudges_data.assume_role_policy).Statement[0].Condition.StringLike["aws:RequestTag/tenant_id"] == "?*"
    error_message = "Assuming the data role needs a tenant_id session tag."
  }

  assert {
    condition     = jsondecode(aws_iam_role.nudges_data.assume_role_policy).Statement[0].Principal.AWS == aws_iam_role.nudges.arn && jsondecode(aws_iam_role.nudges_data.assume_role_policy).Statement[0].Condition["ForAllValues:StringEquals"]["aws:TagKeys"] == ["tenant_id"]
    error_message = "Only the nudge function's role may assume it, tagging tenant_id only."
  }

  assert {
    condition     = aws_lambda_function.nudges.timeout == 120 && aws_lambda_function.nudges.handler == "workflows.nudges.run.handler" && aws_cloudwatch_log_group.nudges.retention_in_days == var.log_retention_days
    error_message = "Runner: 120 second timeout, run.handler, shared log retention."
  }
}

run "schedule_runs_daily_with_the_tenant_list" {
  assert {
    condition     = aws_scheduler_schedule.nudges.schedule_expression == "cron(0 2 * * ? *)" && aws_scheduler_schedule.nudges.schedule_expression_timezone == "UTC"
    error_message = "Daily at 02:00 UTC."
  }

  assert {
    condition     = aws_scheduler_schedule.nudges.flexible_time_window[0].mode == "OFF"
    error_message = "No flexible window."
  }

  assert {
    condition     = jsondecode(aws_scheduler_schedule.nudges.target[0].input).tenants == ["acme", "globex"]
    error_message = "The input carries the tenant list."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.nudges_scheduler.policy).Statement : s.Resource][0] == aws_sfn_state_machine.nudges.arn
    error_message = "The scheduler role may start only the nudge machine."
  }
}

run "map_runs_one_tenant_at_a_time_and_catches_errors" {
  assert {
    condition     = aws_sfn_state_machine.nudges.type == "STANDARD" && jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.Type == "Map" && jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.MaxConcurrency == 1 && jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemsPath == "$.tenants"
    error_message = "A Standard machine with a Map over $.tenants, one at a time."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemProcessor.States.RunNudges.Parameters.Payload["tenant_id.$"] == "$.tenant_id"
    error_message = "Each item invokes the runner with its tenant id."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemSelector["tenant_id.$"] == "$$.Map.Item.Value"
    error_message = "The Map item context is read in the ItemSelector, the only place it resolves."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemProcessor.States.RunNudges.Catch[0].ResultPath == "$.error"
    error_message = "The Catch keeps the item (and its tenant id) and adds the error beside it."
  }

  assert {
    condition     = !strcontains(jsonencode(jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemProcessor), "Map.Item")
    error_message = "No state inside the ItemProcessor may read the Map context."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemProcessor.States.RunNudges.Catch[0].ErrorEquals == ["States.ALL"] && jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemProcessor.States.RunNudges.Catch[0].Next == "RecordError"
    error_message = "A per-item Catch on States.ALL records the error and moves on."
  }

  assert {
    condition     = contains(jsondecode(aws_sfn_state_machine.nudges.definition).States.ForEachTenant.ItemProcessor.States.RunNudges.Retry[0].ErrorEquals, "Lambda.ServiceException")
    error_message = "Lambda service errors are retried."
  }
}

run "bad_tenant_id_is_rejected" {
  command = plan

  variables {
    nudge_tenants = ["acme", "Bad_Tenant"]
  }

  expect_failures = [var.nudge_tenants]
}

run "empty_tenant_list_gives_empty_input" {
  variables {
    nudge_tenants = []
  }

  assert {
    condition     = jsondecode(aws_scheduler_schedule.nudges.target[0].input).tenants == []
    error_message = "An empty list is valid and is passed through."
  }
}

run "nudge_lambda_carries_the_agent_version" {
  assert {
    condition     = alltrue([aws_lambda_function.nudges.environment[0].variables["AGENT_VERSION"] == "abc123def456"])
    error_message = "Lambdas that write audit records must carry the agent version."
  }
}
