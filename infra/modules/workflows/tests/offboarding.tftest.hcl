mock_provider "aws" {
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

run "employee_data_role_is_tenant_scoped_and_has_no_scan" {
  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.offboard_employee_data.policy).Statement :
      s.Sid == "UseDataKey" || (
        s.Condition["Null"]["dynamodb:LeadingKeys"] == "false"
        && s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
      )
    ])
    error_message = "every table statement of the employee data role needs the LeadingKeys guard"
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.offboard_employee_data.policy, "Scan") && !strcontains(aws_iam_role_policy.offboard_employee.policy, "Scan")
    error_message = "the employee roles must not allow Scan"
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.offboard_employee_data.policy).Statement : s.Action if s.Sid == "ReadAndEditTenantData"][0] == ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"]
      && [for s in jsondecode(aws_iam_role_policy.offboard_employee_data.policy).Statement : s.Resource if s.Sid == "QueryApproverQueue"][0] == "${var.table_arn}/index/GSI1"
    )
    error_message = "item actions on the table, Query only on GSI1"
  }

  assert {
    condition     = aws_lambda_function.offboard_employee.timeout == 900 && aws_lambda_function.offboard_employee.handler == "workflows.offboarding.employee.handler"
    error_message = "employee function: 900 s and the employee handler"
  }

  assert {
    condition     = aws_lambda_function.offboard_employee.environment[0].variables["DATA_ROLE_ARN"] == aws_iam_role.offboard_employee_data.arn
    error_message = "the function must assume its data role"
  }
}

run "tenant_role_scans_only_the_table_and_narrows_s3_by_prefix" {
  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Resource if s.Sid == "ScanAndDeleteTenantItems"][0] == var.table_arn
      && length([for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s if strcontains(jsonencode(s.Action), "dynamodb:Scan")]) == 1
    )
    error_message = "Scan only on the table itself, in one statement"
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Resource if s.Sid == "DeleteTenantBundles"][0] == "arn:aws:s3:::agentic-hr-test-onboarding/tenants/*"
      && [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Action if s.Sid == "DeleteTenantBundles"][0] == ["s3:DeleteObject", "s3:DeleteObjectVersion"]
      && [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Resource if s.Sid == "WriteReports"][0] == "arn:aws:s3:::agentic-hr-test-onboarding/offboarding-reports/*"
      && [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Action if s.Sid == "WriteReports"][0] == "s3:PutObject"
      && [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Resource if s.Sid == "ListBundleBucket"][0] == "arn:aws:s3:::agentic-hr-test-onboarding"
    )
    error_message = "object actions only under tenants/* and offboarding-reports/*, list actions on the bucket"
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement :
      s.Resource != "*"
    ])
    error_message = "no wildcard resource on the tenant role"
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.offboard_tenant.policy).Statement : s.Resource if s.Sid == "RemovePolicyVectors"][0] == var.policy_index_arn
    error_message = "vector actions only on the policy index"
  }

  assert {
    condition     = aws_lambda_function.offboard_tenant.timeout == 900
    error_message = "tenant function: 900 s"
  }
}

run "protected_tenants_reach_the_function" {
  assert {
    condition     = aws_lambda_function.offboard_tenant.environment[0].variables["PROTECTED_TENANTS"] == "acme,globex"
    error_message = "PROTECTED_TENANTS is the joined list"
  }
}

run "protected_tenants_are_validated" {
  command = plan

  variables {
    protected_tenants = ["Acme"]
  }

  expect_failures = [var.protected_tenants]
}

run "both_machines_fail_when_not_verified" {
  assert {
    condition = alltrue([
      for m in [aws_sfn_state_machine.offboard_employee, aws_sfn_state_machine.offboard_tenant] :
      m.type == "STANDARD"
      && jsondecode(m.definition).States["CheckReport"].Type == "Choice"
      && jsondecode(m.definition).States[jsondecode(m.definition).States["CheckReport"].Default].Error == "OffboardingNotVerified"
      && jsondecode(m.definition).States["CheckReport"].Choices[1].BooleanEquals == true
      && jsondecode(m.definition).States["CheckReport"].Choices[0].StringEquals == "refused"
    ])
    error_message = "each machine needs a Choice that fails unless verified and not refused"
  }
}

run "no_schedule_pipe_or_rule_starts_them" {
  assert {
    condition     = !can(regex("aws_scheduler_schedule|aws_pipes_pipe|aws_cloudwatch_event_rule|aws_apigatewayv2|aws_lambda_permission", file("${path.module}/offboarding.tf")))
    error_message = "offboarding.tf declares no schedule, pipe, event rule, API route or invoke permission: operator start only"
  }
}
