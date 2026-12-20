mock_provider "aws" {
  mock_resource "aws_apigatewayv2_api" {
    defaults = {
      id            = "abc123"
      api_endpoint  = "https://abc123.execute-api.us-east-1.amazonaws.com"
      execution_arn = "arn:aws:execute-api:us-east-1:111111111111:abc123"
    }
  }

  mock_resource "aws_apigatewayv2_authorizer" {
    defaults = { id = "auth1" }
  }

  mock_resource "aws_apigatewayv2_integration" {
    defaults = { id = "int1" }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/apigateway/agentic-hr-test-api" }
  }

  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/agentic-hr-test-inbox-api" }
  }

  mock_resource "aws_lambda_function" {
    defaults = {
      arn        = "arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test-inbox-api"
      invoke_arn = "arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test-inbox-api/invocations"
    }
  }
}

variables {
  name_prefix = "agentic-hr-test"
  issuer_url  = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TEST"
  client_id   = "client-123"
  runtime_arn = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/agentic_hr_test_agent-abc"

  table_name     = "agentic-hr-test"
  table_arn      = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test"
  kms_key_arn    = "arn:aws:kms:us-east-1:111111111111:key/test"
  agent_version  = "abc123def456"
  tools_zip_path = "versions.tf"

  bundle_bucket_name        = "agentic-hr-test-onboarding"
  reindex_state_machine_arn = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-reindex-policy"
}

run "chat_route_requires_the_jwt_authorizer" {
  command = apply

  assert {
    condition     = aws_apigatewayv2_route.chat.route_key == "POST /chat"
    error_message = "The API must expose POST /chat."
  }

  assert {
    condition     = aws_apigatewayv2_route.chat.authorization_type == "JWT"
    error_message = "POST /chat must use the JWT authorizer."
  }

  assert {
    condition     = aws_apigatewayv2_route.chat.authorizer_id == aws_apigatewayv2_authorizer.jwt.id
    error_message = "POST /chat must use the Cognito authorizer."
  }
}

run "authorizer_trusts_only_our_pool_and_client" {
  command = plan

  assert {
    condition     = aws_apigatewayv2_authorizer.jwt.jwt_configuration[0].issuer == var.issuer_url
    error_message = "The authorizer must trust only our user pool."
  }

  assert {
    condition     = aws_apigatewayv2_authorizer.jwt.jwt_configuration[0].audience == toset(["client-123"])
    error_message = "The authorizer must accept only our app client."
  }

  assert {
    condition     = aws_apigatewayv2_authorizer.jwt.identity_sources == toset(["$request.header.Authorization"])
    error_message = "The token must come from the Authorization header."
  }
}

run "integration_forwards_to_the_runtime" {
  command = plan

  assert {
    condition     = aws_apigatewayv2_integration.runtime.integration_uri == "https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/agentic_hr_test_agent-abc/invocations?accountId=111111111111&qualifier=DEFAULT"
    error_message = "The integration must call the runtime by id and account, with nothing URL-encoded."
  }

  assert {
    condition     = aws_apigatewayv2_integration.runtime.request_parameters == null
    error_message = "The integration must pass headers through unchanged (API Gateway cannot set X-Amzn-* headers)."
  }

  assert {
    condition     = aws_apigatewayv2_integration.runtime.timeout_milliseconds == 30000
    error_message = "The integration must use the HTTP API maximum timeout."
  }
}

run "stage_throttles_and_logs_without_personal_ids" {
  command = plan

  variables {
    throttle_rate  = 3
    throttle_burst = 6
  }

  assert {
    condition     = aws_apigatewayv2_stage.default.default_route_settings[0].throttling_rate_limit == 3
    error_message = "Stage rate limit must come from throttle_rate."
  }

  assert {
    condition     = aws_apigatewayv2_stage.default.default_route_settings[0].throttling_burst_limit == 6
    error_message = "Stage burst limit must come from throttle_burst."
  }

  assert {
    condition     = strcontains(aws_apigatewayv2_stage.default.access_log_settings[0].format, "$context.authorizer.claims.tenant_id")
    error_message = "Access logs must record the tenant."
  }

  assert {
    condition = alltrue([
      for field in ["employee_id", "email", "username", "sub"] :
      !strcontains(aws_apigatewayv2_stage.default.access_log_settings[0].format, "claims.${field}")
    ])
    error_message = "Access logs must not record personal ids."
  }
}

run "no_cors_until_there_is_a_web_ui" {
  command = plan

  assert {
    condition     = length(aws_apigatewayv2_api.this.cors_configuration) == 0
    error_message = "CORS must be off when no origins are given."
  }
}

run "cors_allows_only_the_given_origins" {
  command = plan

  variables {
    cors_allow_origins = ["https://hr.example.com"]
  }

  assert {
    condition     = aws_apigatewayv2_api.this.cors_configuration[0].allow_origins == toset(["https://hr.example.com"])
    error_message = "CORS must allow only the configured origins."
  }

  assert {
    condition     = aws_apigatewayv2_api.this.cors_configuration[0].allow_methods == toset(["GET", "POST", "OPTIONS"])
    error_message = "CORS must allow GET, POST and OPTIONS."
  }

  assert {
    condition = aws_apigatewayv2_api.this.cors_configuration[0].allow_headers == toset([
      "authorization", "content-type", "x-amzn-bedrock-agentcore-runtime-session-id",
    ])
    error_message = "CORS must allow the authorization, content-type and session id headers."
  }
}

run "inbox_routes_use_the_jwt_authorizer" {
  command = apply

  assert {
    condition     = aws_apigatewayv2_route.inbox_list.route_key == "GET /inbox"
    error_message = "The API must expose GET /inbox."
  }

  assert {
    condition     = aws_apigatewayv2_route.inbox_decide.route_key == "POST /inbox/{request_id}/decision"
    error_message = "The API must expose POST /inbox/{request_id}/decision."
  }

  assert {
    condition = alltrue([
      for r in [aws_apigatewayv2_route.inbox_list, aws_apigatewayv2_route.inbox_decide] :
      r.authorization_type == "JWT" && r.authorizer_id == aws_apigatewayv2_authorizer.jwt.id
    ])
    error_message = "Both inbox routes must use the Cognito JWT authorizer."
  }

  assert {
    condition     = aws_apigatewayv2_integration.inbox.integration_type == "AWS_PROXY" && aws_apigatewayv2_integration.inbox.payload_format_version == "2.0"
    error_message = "The inbox integration must be Lambda proxy with payload format 2.0."
  }
}

run "only_this_api_can_invoke_the_inbox_lambda" {
  command = apply

  assert {
    condition     = aws_lambda_permission.inbox.principal == "apigateway.amazonaws.com"
    error_message = "Only API Gateway may invoke the inbox function."
  }

  assert {
    condition     = startswith(aws_lambda_permission.inbox.source_arn, "arn:aws:execute-api:us-east-1:111111111111:abc123/")
    error_message = "The invoke permission must be limited to this API's execution ARN."
  }

  assert {
    condition     = aws_lambda_function.inbox.handler == "tools.inbox_api.handler.handler"
    error_message = "The inbox function must run tools.inbox_api.handler.handler."
  }
}

run "inbox_execution_role_has_no_direct_table_access" {
  command = apply

  assert {
    condition     = !strcontains(aws_iam_role_policy.inbox.policy, "dynamodb:") && !strcontains(aws_iam_role_policy.inbox.policy, "kms:")
    error_message = "The inbox execution role must not hold any dynamodb or kms action."
  }

  assert {
    condition     = flatten([for s in jsondecode(aws_iam_role_policy.inbox.policy).Statement : [s.Action, s.Resource] if s.Sid == "AssumeDataRole"]) == ["sts:AssumeRole", "sts:TagSession", aws_iam_role.inbox_data.arn]
    error_message = "The inbox may assume only its own data role."
  }
}

run "inbox_data_role_trusts_only_the_inbox_role" {
  command = apply

  assert {
    condition = jsondecode(aws_iam_role.inbox_data.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.inbox.arn }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = {
        StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
      }
    }]
    error_message = "The inbox data role must trust exactly the inbox execution role, and only with a tenant_id session tag."
  }

  assert {
    condition = [for s in jsondecode(aws_iam_role_policy.inbox_data.policy).Statement : s.Condition if s.Sid == "UseTable"] == [{
      Null = { "dynamodb:LeadingKeys" = "false" }
      "ForAllValues:StringLike" = {
        "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
      }
    }]
    error_message = "The inbox data role's table statement must be limited to the session tag's tenant keys."
  }

  assert {
    condition     = length(aws_iam_role.inbox_data.name) <= 64 && aws_iam_role.inbox_data.name == "agentic-hr-test-data-inbox-api"
    error_message = "The data role name must fit IAM's 64 character limit."
  }
}

run "inbox_data_role_keeps_the_previous_table_actions" {
  command = apply

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.inbox_data.policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
    error_message = "The inbox data role must hold exactly the previous table actions."
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.inbox_data.policy).Statement : s.Resource if s.Sid == "UseTable"
    ]) == [var.table_arn, "${var.table_arn}/index/GSI1"]
    error_message = "The inbox data role covers the table and GSI1 only, as before."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.inbox_data.policy).Statement : s.Action if s.Sid == "UseDataKey"
    ]))) == "kms:Decrypt,kms:GenerateDataKey"
    error_message = "The inbox data role keeps Decrypt and GenerateDataKey on the table key."
  }
}

run "inbox_function_gets_the_data_role_and_table_arn" {
  command = apply

  assert {
    condition = (
      aws_lambda_function.inbox.environment[0].variables["DATA_ROLE_ARN"] == aws_iam_role.inbox_data.arn
      && aws_lambda_function.inbox.environment[0].variables["TABLE_ARN"] == var.table_arn
      && aws_lambda_function.inbox.environment[0].variables["TABLE_NAME"] == var.table_name
    )
    error_message = "The inbox needs DATA_ROLE_ARN, TABLE_ARN and TABLE_NAME."
  }
}

run "confirm_route_uses_the_jwt_authorizer" {
  command = apply

  assert {
    condition     = aws_apigatewayv2_route.confirm.route_key == "POST /actions/{action_id}/confirm"
    error_message = "The API must expose POST /actions/{action_id}/confirm."
  }

  assert {
    condition     = aws_apigatewayv2_route.confirm.authorization_type == "JWT" && aws_apigatewayv2_route.confirm.authorizer_id == aws_apigatewayv2_authorizer.jwt.id
    error_message = "The confirm route must use the Cognito JWT authorizer."
  }

  assert {
    condition     = aws_lambda_function.confirm.handler == "tools.confirm_action.handler.handler" && aws_lambda_permission.confirm.principal == "apigateway.amazonaws.com"
    error_message = "The confirm function runs its handler and only API Gateway may invoke it."
  }
}

run "confirm_data_role_is_narrow_and_tenant_scoped" {
  command = apply

  assert {
    condition     = jsondecode(aws_iam_role.confirm_data.assume_role_policy).Statement[0].Principal == { AWS = aws_iam_role.confirm.arn }
    error_message = "The confirm data role must trust exactly the confirm execution role."
  }

  assert {
    condition = {
      for s in jsondecode(aws_iam_role_policy.confirm_data.policy).Statement : s.Sid => join(",", sort(s.Action)) if s.Sid != "UseDataKey"
    } == { ConfirmItem = "dynamodb:GetItem,dynamodb:UpdateItem", PutAudit = "dynamodb:PutItem" }
    error_message = "Confirm may get and update its item; only PutAudit may put."
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.confirm_data.policy).Statement : s.Resource if s.Sid != "UseDataKey"
    ]) == [var.table_arn, var.table_arn]
    error_message = "The confirm data role covers the table only, not its indexes."
  }

  assert {
    condition = {
      for s in jsondecode(aws_iam_role_policy.confirm_data.policy).Statement : s.Sid => s.Condition if s.Sid != "UseDataKey"
      } == {
      ConfirmItem = {
        Null                      = { "dynamodb:LeadingKeys" = "false" }
        "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}"] }
      }
      PutAudit = {
        Null                      = { "dynamodb:LeadingKeys" = "false" }
        "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}#AUDIT#*"] }
      }
    }
    error_message = "Update is limited to the tenant's own TENANT# key and put to its AUDIT# keys."
  }

  assert {
    condition     = aws_lambda_permission.confirm.source_arn == "${aws_apigatewayv2_api.this.execution_arn}/*/POST/actions/*/confirm"
    error_message = "Only the confirm route may invoke the confirm function."
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.confirm.policy, "dynamodb:") && !strcontains(aws_iam_role_policy.confirm.policy, "kms:")
    error_message = "The confirm execution role must not hold any dynamodb or kms action."
  }

  assert {
    condition     = aws_iam_role.confirm_data.name == "agentic-hr-test-data-confirm" && aws_lambda_function.confirm.environment[0].variables["DATA_ROLE_ARN"] == aws_iam_role.confirm_data.arn
    error_message = "The confirm function gets its own data role."
  }
}

run "admin_routes_use_the_jwt_authorizer" {
  command = apply

  assert {
    condition = sort([for r in aws_apigatewayv2_route.admin : r.route_key]) == sort([
      "GET /admin/employees",
      "POST /admin/balances/{employee_id}/adjust",
      "GET /admin/tickets",
      "GET /admin/sessions",
      "GET /admin/sessions/{session_id}",
      "POST /admin/policy",
      "GET /admin/policy",
    ])
    error_message = "The API must expose exactly the seven admin routes."
  }

  assert {
    condition = alltrue([
      for r in aws_apigatewayv2_route.admin :
      r.authorization_type == "JWT" && r.authorizer_id == aws_apigatewayv2_authorizer.jwt.id
    ])
    error_message = "Every admin route must use the Cognito JWT authorizer."
  }

  assert {
    condition     = aws_apigatewayv2_integration.admin.integration_type == "AWS_PROXY" && aws_apigatewayv2_integration.admin.payload_format_version == "2.0"
    error_message = "The admin integration must be Lambda proxy with payload format 2.0."
  }

  assert {
    condition     = aws_lambda_permission.admin.principal == "apigateway.amazonaws.com" && startswith(aws_lambda_permission.admin.source_arn, "arn:aws:execute-api:us-east-1:111111111111:abc123/")
    error_message = "Only this API may invoke the admin function."
  }

  assert {
    condition     = aws_lambda_function.admin.handler == "tools.admin_api.handler.handler"
    error_message = "The admin function must run tools.admin_api.handler.handler."
  }
}

run "admin_data_role_is_tenant_scoped_and_minimal" {
  command = apply

  assert {
    condition = jsondecode(aws_iam_role.admin_data.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.admin.arn }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = {
        StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
      }
    }]
    error_message = "The admin data role must trust only the admin execution role, with a tenant_id session tag."
  }

  assert {
    condition = [for s in jsondecode(aws_iam_role_policy.admin_data.policy).Statement : s.Condition if s.Sid == "UseTable"] == [{
      Null = { "dynamodb:LeadingKeys" = "false" }
      "ForAllValues:StringLike" = {
        "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
      }
    }]
    error_message = "The admin table statement must be limited to the session tag's tenant keys (this covers TENANT#<t>#HRQUEUE and the audit partitions)."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.admin_data.policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:ConditionCheckItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
    error_message = "The admin data role needs only get, query, put, update and condition check (transaction parts); no delete, scan or batch."
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.admin_data.policy).Statement : s.Resource if s.Sid == "UseTable"
    ]) == [var.table_arn, "${var.table_arn}/index/GSI1"]
    error_message = "The admin data role covers the table and GSI1 (the HR queue) only."
  }

  assert {
    condition     = aws_iam_role.admin_data.name == "agentic-hr-test-data-admin-api"
    error_message = "The data role must be named <prefix>-data-admin-api."
  }
}

run "admin_execution_role_extras_are_narrow" {
  command = apply

  assert {
    condition     = !strcontains(aws_iam_role_policy.admin.policy, "dynamodb:")
    error_message = "The admin execution role must not hold any dynamodb action."
  }

  assert {
    condition     = flatten([for s in jsondecode(aws_iam_role_policy.admin.policy).Statement : [s.Action, s.Resource] if s.Sid == "AssumeDataRole"]) == ["sts:AssumeRole", "sts:TagSession", aws_iam_role.admin_data.arn]
    error_message = "The admin function may assume only its own data role."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.admin.policy).Statement : s.Action if s.Sid == "PutHandbook"][0] == "s3:PutObject"
      && [for s in jsondecode(aws_iam_role_policy.admin.policy).Statement : s.Resource if s.Sid == "PutHandbook"][0] == "arn:aws:s3:::agentic-hr-test-onboarding/tenants/*/handbook.md"
    )
    error_message = "The S3 put must be limited to tenants/*/handbook.md of the bundle bucket."
  }

  assert {
    condition = (
      join(",", sort([for s in jsondecode(aws_iam_role_policy.admin.policy).Statement : s.Action if s.Sid == "StartAndListReindex"][0])) == "states:ListExecutions,states:StartExecution"
      && [for s in jsondecode(aws_iam_role_policy.admin.policy).Statement : s.Resource if s.Sid == "StartAndListReindex"][0] == var.reindex_state_machine_arn
    )
    error_message = "The states actions must be limited to the re-index machine."
  }

  assert {
    condition     = alltrue([for s in jsondecode(aws_iam_role_policy.admin.policy).Statement : s.Resource != "*"])
    error_message = "No wildcard resource on the admin execution role."
  }
}

run "admin_function_environment" {
  command = apply

  assert {
    condition = (
      aws_lambda_function.admin.environment[0].variables["DATA_ROLE_ARN"] == aws_iam_role.admin_data.arn
      && aws_lambda_function.admin.environment[0].variables["TABLE_ARN"] == var.table_arn
      && aws_lambda_function.admin.environment[0].variables["TABLE_NAME"] == var.table_name
      && aws_lambda_function.admin.environment[0].variables["BUNDLE_BUCKET"] == "agentic-hr-test-onboarding"
      && aws_lambda_function.admin.environment[0].variables["REINDEX_MACHINE_ARN"] == var.reindex_state_machine_arn
    )
    error_message = "The admin function needs the table, data role, bundle bucket and re-index machine."
  }
}

run "audit_writing_lambdas_carry_the_agent_version" {
  assert {
    condition     = alltrue([for f in [aws_lambda_function.confirm, aws_lambda_function.admin] : f.environment[0].variables["AGENT_VERSION"] == "abc123def456"])
    error_message = "Lambdas that write audit records must carry the agent version."
  }
}
