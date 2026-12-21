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
      inference_profile_arn = "arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.anthropic.claude-sonnet-5-5"
      models = [
        { model_arn = "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5" },
        { model_arn = "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5-5" },
      ]
    }
  }

  mock_data "aws_s3_object" {
    defaults = { metadata = { "agent-version" = "old000000000" } }
  }

  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/agentic-hr-test-role" }
  }

  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111111111111:log-group:/aws/lambda/agentic-hr-test" }
  }

  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:111111111111:function:agentic-hr-test" }
  }

  mock_resource "aws_s3_bucket" {
    defaults = {
      id  = "agentic-hr-test-agent-artifacts-123"
      arn = "arn:aws:s3:::agentic-hr-test-agent-artifacts-123"
    }
  }

  mock_resource "aws_s3_object" {
    defaults = { version_id = "v-123" }
  }

  mock_resource "aws_bedrock_guardrail" {
    defaults = {
      guardrail_id  = "gr1234abcd"
      guardrail_arn = "arn:aws:bedrock:us-east-1:111111111111:guardrail/gr1234abcd"
    }
  }

  mock_resource "aws_bedrock_guardrail_version" {
    defaults = { version = "7" }
  }

  mock_resource "aws_bedrockagentcore_gateway" {
    defaults = {
      gateway_id  = "agentic-hr-test-tools-abc"
      gateway_arn = "arn:aws:bedrock-agentcore:us-east-1:111111111111:gateway/agentic-hr-test-tools-abc"
      gateway_url = "https://agentic-hr-test-tools-abc.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
    }
  }

  mock_resource "aws_bedrockagentcore_agent_runtime" {
    defaults = {
      agent_runtime_arn = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/agentic_hr_test_agent-abc"
      agent_runtime_id  = "agentic_hr_test_agent-abc"
    }
  }
}

variables {
  name_prefix        = "agentic-hr-test"
  issuer_url         = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
  client_id          = "web-client"
  model_id           = "us.anthropic.claude-sonnet-5-5"
  table_name         = "agentic-hr-test-hr-agent"
  table_arn          = "arn:aws:dynamodb:us-east-1:111111111111:table/agentic-hr-test-hr-agent"
  kms_key_arn        = "arn:aws:kms:us-east-1:111111111111:key/test"
  vector_bucket_name = "agentic-hr-test-policy-vectors"
  policy_index_name  = "policy-chunks"
  policy_index_arn   = "arn:aws:s3vectors:us-east-1:111111111111:bucket/agentic-hr-test-policy-vectors/index/policy-chunks"
  # Any existing file works: the tests only need a hash.
  agent_version  = "abc123def456"
  agent_zip_path = "versions.tf"
  tools_zip_path = "versions.tf"
}

run "runtime_accepts_only_our_access_tokens" {
  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.authorizer_configuration[0].custom_jwt_authorizer[0].allowed_clients == toset(["web-client"])
    error_message = "The runtime must accept tokens from our app client only."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.authorizer_configuration[0].custom_jwt_authorizer[0].allowed_audience == null
    error_message = "Cognito access tokens have no aud claim; setting allowed_audience would reject them."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.authorizer_configuration[0].custom_jwt_authorizer[0].discovery_url == "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool/.well-known/openid-configuration"
    error_message = "The runtime must use the user pool's discovery document."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.request_header_configuration[0].request_header_allowlist == toset(["Authorization"])
    error_message = "Only Authorization is passed to the agent, so it can forward the token to the gateway."
  }
}

run "runtime_runs_the_uploaded_zip" {
  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_name == "agentic_hr_test_agent"
    error_message = "Runtime names allow letters, digits and underscores only."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_artifact[0].code_configuration[0].code[0].s3[0].version_id == "v-123"
    error_message = "The runtime must point at the exact uploaded zip version."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_artifact[0].code_configuration[0].runtime == "PYTHON_3_12"
    error_message = "The agent runs on Python 3.12."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["GATEWAY_URL"] == aws_bedrockagentcore_gateway.tools.gateway_url
    error_message = "The agent must reach the tools gateway."
  }
}

run "gateway_sets_identity_with_the_interceptor" {
  assert {
    condition     = aws_bedrockagentcore_gateway.tools.authorizer_type == "CUSTOM_JWT"
    error_message = "The gateway must check the caller's JWT."
  }

  assert {
    condition     = aws_bedrockagentcore_gateway.tools.authorizer_configuration[0].custom_jwt_authorizer[0].allowed_clients == toset(["web-client"])
    error_message = "The gateway must accept tokens from our app client only."
  }

  assert {
    condition     = aws_bedrockagentcore_gateway.tools.interceptor_configuration[0].interception_points == toset(["REQUEST"])
    error_message = "The interceptor must run before every tool call."
  }

  assert {
    condition     = aws_bedrockagentcore_gateway.tools.interceptor_configuration[0].input_configuration[0].pass_request_headers
    error_message = "The interceptor needs the Authorization header to read the caller's identity."
  }

  assert {
    condition     = aws_bedrockagentcore_gateway.tools.interceptor_configuration[0].interceptor[0].lambda[0].arn == aws_lambda_function.function["interceptor"].arn
    error_message = "The interceptor must be our interceptor Lambda."
  }
}

run "targets_receive_exactly_the_identity_and_session_headers" {
  assert {
    condition = alltrue([
      for t in [
        aws_bedrockagentcore_gateway_target.search_policy,
        aws_bedrockagentcore_gateway_target.get_pto_balance,
        aws_bedrockagentcore_gateway_target.submit_pto_request,
        aws_bedrockagentcore_gateway_target.cancel_pto_request,
        aws_bedrockagentcore_gateway_target.escalate_to_hr,
        aws_bedrockagentcore_gateway_target.get_my_requests,
        aws_bedrockagentcore_gateway_target.list_pending_approvals,
        aws_bedrockagentcore_gateway_target.decide_request,
        aws_bedrockagentcore_gateway_target.get_team_calendar,
        aws_bedrockagentcore_gateway_target.find_candidate_dates,
      ] :
      join(",", sort(t.metadata_configuration[0].allowed_request_headers)) == "x-employee-id,x-role,x-session-id,x-tenant-id"
    ])
    error_message = "Each tool target must allowlist exactly x-tenant-id, x-employee-id, x-role and x-session-id."
  }

  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.get_pto_balance.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property) == 0
    error_message = "get_pto_balance takes no arguments, so the model cannot name an employee."
  }

  assert {
    condition = [
      for p in aws_bedrockagentcore_gateway_target.search_policy.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ] == ["query"]
    error_message = "search_policy takes only a query: no tenant or employee arguments."
  }
}

run "roles_are_least_privilege" {
  assert {
    condition     = jsondecode(aws_iam_role_policy.gateway.policy).Statement[0].Action == "lambda:InvokeFunction" && length(jsondecode(aws_iam_role_policy.gateway.policy).Statement) == 1
    error_message = "The gateway role may only invoke our functions."
  }

  assert {
    condition     = length(jsondecode(aws_iam_role_policy.function["interceptor"].policy).Statement) == 1
    error_message = "The interceptor may only write its own logs."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.data["get_pto_balance"].policy).Statement : s.Resource if s.Sid == "UseTable"
    ] == [var.table_arn]
    error_message = "get_pto_balance may only query the application table."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.function["search_policy"].policy).Statement : s.Resource if s.Sid == "QueryPolicyIndex"
    ] == [var.policy_index_arn]
    error_message = "search_policy may only query the policy index."
  }

  assert {
    condition = alltrue(flatten([
      for p in aws_iam_role_policy.function : [for s in jsondecode(p.policy).Statement : s.Resource != "*"]
    ]))
    error_message = "Tool and interceptor roles must not use wildcard resources."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.runtime.policy).Statement : length(s.Resource) if s.Sid == "InvokeAgentModel"
    ] == [3]
    error_message = "The runtime may only invoke the configured inference profile and its models."
  }
}

run "functions_are_configured" {
  assert {
    condition     = aws_lambda_function.function["interceptor"].environment[0].variables["CLIENT_ID"] == "web-client"
    error_message = "The interceptor needs the app client id to check tokens."
  }

  assert {
    condition     = alltrue([for f in aws_lambda_function.function : f.runtime == "python3.12" && f.architectures == tolist(["arm64"])])
    error_message = "All functions run Python 3.12 on arm64, matching the build."
  }
}

run "artifacts_bucket_is_private_and_encrypted" {
  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.artifacts.block_public_acls,
      aws_s3_bucket_public_access_block.artifacts.block_public_policy,
      aws_s3_bucket_public_access_block.artifacts.ignore_public_acls,
      aws_s3_bucket_public_access_block.artifacts.restrict_public_buckets,
    ])
    error_message = "The artifact bucket must block all public access."
  }

  assert {
    condition     = one(aws_s3_bucket_server_side_encryption_configuration.artifacts.rule).apply_server_side_encryption_by_default[0].kms_master_key_id == var.kms_key_arn
    error_message = "Artifacts must be encrypted with the data key."
  }

  assert {
    condition     = aws_s3_bucket_versioning.artifacts.versioning_configuration[0].status == "Enabled"
    error_message = "Versioning gives each zip its own version id for the runtime."
  }
}

run "request_tools_take_no_ids" {
  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.submit_pto_request.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ])) == "end,leave_type,note,start"
    error_message = "submit_pto_request takes dates, a leave type and a note: no tenant or employee ids."
  }

  assert {
    condition = [
      for p in aws_bedrockagentcore_gateway_target.cancel_pto_request.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ] == ["request_id"]
    error_message = "cancel_pto_request takes only a request id."
  }

  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.get_my_requests.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property) == 0
    error_message = "get_my_requests takes no arguments."
  }
}

run "escalate_to_hr_takes_a_topic_and_optional_details" {
  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.escalate_to_hr.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name if p.required
    ])) == "topic"
    error_message = "escalate_to_hr requires only a topic."
  }

  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.escalate_to_hr.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ])) == "details,topic"
    error_message = "escalate_to_hr takes a topic and details: no tenant or employee ids."
  }

  assert {
    condition     = aws_bedrockagentcore_gateway_target.escalate_to_hr.name == "escalate"
    error_message = "The target is named escalate."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["escalate_to_hr"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem"
    error_message = "escalate_to_hr reads a stored reply and the confirmation, puts items and spends the confirmation; it never queries or updates."
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.function["escalate_to_hr"].policy, "dynamodb:")
    error_message = "The escalate_to_hr execution role has no table access."
  }
}

run "request_tools_have_only_their_table_actions" {
  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["get_my_requests"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:PutItem,dynamodb:Query"
    error_message = "get_my_requests may only query and put its audit item."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["submit_pto_request"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
    error_message = "submit_pto_request reads, and writes in one transaction that also spends the confirmation item; it never scans."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["cancel_pto_request"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
    error_message = "cancel_pto_request also deletes the submit's idempotency record; it never scans."
  }

  assert {
    condition = alltrue([
      for f in ["submit_pto_request", "cancel_pto_request", "get_my_requests"] :
      alltrue([for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement : s.Resource == [var.table_arn] if s.Sid == "UseTable"])
    ])
    error_message = "Request tools may only use the application table, not its indexes."
  }

  assert {
    condition = alltrue([
      for f in ["submit_pto_request", "cancel_pto_request", "get_my_requests"] :
      aws_lambda_function.function[f].environment[0].variables["TABLE_NAME"] == var.table_name
    ])
    error_message = "Request tools need the table name."
  }
}

run "manager_tools_take_no_ids" {
  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.list_pending_approvals.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property) == 0
    error_message = "list_pending_approvals takes no arguments."
  }

  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.decide_request.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ])) == "decision,reason,request_id"
    error_message = "decide_request takes a request id, a decision and a reason: no tenant or employee ids."
  }

  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.decide_request.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name if p.required
    ])) == "decision,request_id"
    error_message = "The reason is optional; the request id and decision are required."
  }

  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.get_team_calendar.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ])) == "end,start"
    error_message = "get_team_calendar takes only a date range."
  }

  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.find_candidate_dates.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name
    ])) == "days,leave_type,month"
    error_message = "find_candidate_dates takes only a month, a number of days and a leave type: no ids."
  }

  assert {
    condition = join(",", sort([
      for p in aws_bedrockagentcore_gateway_target.find_candidate_dates.target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload[0].input_schema[0].property : p.name if p.required
    ])) == "days,month"
    error_message = "The leave type is optional; the month and days are required."
  }
}

run "manager_tools_have_only_their_table_actions" {
  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["list_pending_approvals"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query"
    error_message = "list_pending_approvals only reads and puts its audit item."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["get_team_calendar"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:PutItem,dynamodb:Query"
    error_message = "get_team_calendar may only query and put its audit item."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["decide_request"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
    error_message = "decide_request reads and writes in one transaction; it also frees the idempotency record of a rejection; it never scans."
  }

  assert {
    condition = alltrue([
      for f in ["list_pending_approvals", "decide_request"] :
      flatten([for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement : s.Resource if s.Sid == "UseTable"]) == [var.table_arn, "${var.table_arn}/index/GSI1"]
    ])
    error_message = "Tools that read the approver queue may use the table and its GSI1 index only."
  }

  assert {
    condition     = flatten([for s in jsondecode(aws_iam_role_policy.data["get_team_calendar"].policy).Statement : s.Resource if s.Sid == "UseTable"]) == [var.table_arn]
    error_message = "get_team_calendar may only use the table."
  }

  assert {
    condition = alltrue([
      for f in ["list_pending_approvals", "decide_request", "get_team_calendar"] :
      aws_lambda_function.function[f].environment[0].variables["TABLE_NAME"] == var.table_name
    ])
    error_message = "Manager tools need the table name."
  }
}

run "find_candidate_dates_reads_and_puts_its_audit_item" {
  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["find_candidate_dates"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query"
    error_message = "find_candidate_dates may only read and put its audit item."
  }

  assert {
    condition     = flatten([for s in jsondecode(aws_iam_role_policy.data["find_candidate_dates"].policy).Statement : s.Resource if s.Sid == "UseTable"]) == [var.table_arn]
    error_message = "find_candidate_dates may only use the table."
  }

  assert {
    condition     = aws_lambda_function.function["find_candidate_dates"].environment[0].variables["TABLE_NAME"] == var.table_name
    error_message = "find_candidate_dates needs the table name."
  }
}

run "read_tools_write_audit_records" {
  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data["get_pto_balance"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:PutItem,dynamodb:Query"
    error_message = "get_pto_balance may only query and put its audit item."
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.data["search_policy"].policy).Statement : s.Action if s.Sid == "UseTable"
    ]) == ["dynamodb:PutItem"]
    error_message = "search_policy may only put its audit item in the table."
  }

  assert {
    condition = alltrue([
      for f in ["search_policy", "get_pto_balance", "get_my_requests", "list_pending_approvals", "get_team_calendar", "find_candidate_dates"] :
      join(",", sort(flatten([
        for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement : s.Action if s.Sid == "UseDataKey"
      ]))) == "kms:Decrypt,kms:GenerateDataKey"
    ])
    error_message = "Read tools need Decrypt and GenerateDataKey on the table key to put audit items."
  }

  assert {
    condition = alltrue([
      for f in ["search_policy", "get_pto_balance"] :
      aws_lambda_function.function[f].environment[0].variables["TABLE_NAME"] == var.table_name
    ])
    error_message = "search_policy and get_pto_balance need the table name."
  }
}

run "cancel_cannot_resume_workflows_by_default" {
  assert {
    condition = alltrue([
      for f in keys(aws_iam_role_policy.function) :
      !strcontains(aws_iam_role_policy.function[f].policy, "states:")
    ])
    error_message = "No function may call Step Functions until a state machine is passed."
  }
}

run "cancel_resumes_the_workflow" {
  variables {
    state_machine_arn = "arn:aws:states:us-east-1:111111111111:stateMachine:agentic-hr-test-approval"
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.function["cancel_pto_request"].policy).Statement : s.Action if s.Sid == "ResumeWorkflow"
    ]) == ["states:SendTaskSuccess"]
    error_message = "The cancel tool may send task success, and nothing else on Step Functions."
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.function["decide_request"].policy).Statement : s.Action if s.Sid == "ResumeWorkflow"
    ]) == ["states:SendTaskSuccess"]
    error_message = "The decide tool may send task success, and nothing else on Step Functions."
  }

  assert {
    condition = alltrue([
      for f in keys(aws_iam_role_policy.function) :
      contains(["cancel_pto_request", "decide_request"], f) || !strcontains(aws_iam_role_policy.function[f].policy, "states:")
    ])
    error_message = "Only the cancel and decide tools may call Step Functions."
  }
}

run "execution_roles_have_no_direct_table_access" {
  assert {
    condition = alltrue([
      for f, p in aws_iam_role_policy.function :
      !strcontains(p.policy, "dynamodb:")
    ])
    error_message = "No tool execution role may hold a dynamodb action; table access is only through the data role."
  }

  # KMS alone cannot read the table. Only search_policy needs the key, to
  # read the policy index in the encrypted vector bucket, and only Decrypt.
  assert {
    condition = alltrue([
      for f, p in aws_iam_role_policy.function :
      f == "search_policy" || !strcontains(p.policy, "kms:")
    ])
    error_message = "Only search_policy's execution role may hold a kms action."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.function["search_policy"].policy).Statement :
      [s.Action, s.Resource] if s.Sid == "DecryptPolicyIndex"
    ] == [["kms:Decrypt", var.kms_key_arn]]
    error_message = "search_policy may only Decrypt with the data key, for the policy index."
  }
}

run "each_execution_role_may_assume_only_its_own_data_role" {
  assert {
    condition = alltrue([
      for f in keys(aws_iam_role.data) :
      length([for s in jsondecode(aws_iam_role_policy.function[f].policy).Statement : s if s.Sid == "AssumeDataRole"]) == 1
    ])
    error_message = "Every tool with table access must have exactly one AssumeDataRole statement."
  }

  assert {
    condition = alltrue([
      for f in keys(aws_iam_role.data) :
      flatten([
        for s in jsondecode(aws_iam_role_policy.function[f].policy).Statement : [s.Action, s.Resource] if s.Sid == "AssumeDataRole"
      ]) == ["sts:AssumeRole", "sts:TagSession", aws_iam_role.data[f].arn]
    ])
    error_message = "Each tool may assume only its own data role."
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.function["interceptor"].policy, "sts:")
    error_message = "The interceptor has no table access and no data role."
  }
}

run "each_data_role_trusts_only_its_execution_role" {
  assert {
    condition = join(",", sort(keys(aws_iam_role.data))) == join(",", sort([
      "search_policy", "get_pto_balance", "submit_pto_request", "cancel_pto_request",
      "escalate_to_hr", "get_my_requests", "list_pending_approvals", "decide_request", "get_team_calendar",
      "find_candidate_dates",
    ]))
    error_message = "Every tool with table access has a data role; the interceptor has none."
  }

  assert {
    condition = alltrue([
      for f, r in aws_iam_role.data :
      jsondecode(r.assume_role_policy).Statement == [{
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.function[f].arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      }]
    ])
    error_message = "Each data role must trust exactly its own execution role, and only with a tenant_id session tag."
  }

  assert {
    condition = alltrue([
      for f in keys(aws_iam_role.data) : alltrue([
        for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement :
        s.Condition == {
          Null = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
          }
        } if s.Sid == "UseTable"
      ])
    ])
    error_message = "Every data role's table statement must be limited to the session tag's tenant keys."
  }

  assert {
    condition     = alltrue([for r in aws_iam_role.data : length(r.name) <= 64])
    error_message = "IAM role names are limited to 64 characters."
  }
}

run "data_role_names_fit_in_64_chars_with_a_long_prefix" {
  variables {
    name_prefix = "agentic-hr-prod-long"
  }

  assert {
    condition     = alltrue([for r in aws_iam_role.data : length(r.name) <= 64])
    error_message = "Data role names must stay within 64 characters."
  }
}

run "data_roles_keep_exactly_the_previous_table_actions" {
  assert {
    condition = {
      for f in keys(aws_iam_role.data) : f => join(",", sort(flatten([
        for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement : s.Action if s.Sid == "UseTable"
      ])))
      } == {
      search_policy          = "dynamodb:PutItem"
      get_pto_balance        = "dynamodb:PutItem,dynamodb:Query"
      get_my_requests        = "dynamodb:PutItem,dynamodb:Query"
      escalate_to_hr         = "dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem"
      get_team_calendar      = "dynamodb:PutItem,dynamodb:Query"
      find_candidate_dates   = "dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query"
      list_pending_approvals = "dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query"
      submit_pto_request     = "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
      cancel_pto_request     = "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
      decide_request         = "dynamodb:ConditionCheckItem,dynamodb:DeleteItem,dynamodb:GetItem,dynamodb:PutItem,dynamodb:Query,dynamodb:UpdateItem"
    }
    error_message = "Each data role must hold exactly the table actions the tool had before."
  }

  assert {
    condition = alltrue([
      for f in keys(aws_iam_role.data) :
      join(",", sort(flatten([
        for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement : s.Action if s.Sid == "UseDataKey"
      ]))) == "kms:Decrypt,kms:GenerateDataKey"
      && flatten([for s in jsondecode(aws_iam_role_policy.data[f].policy).Statement : s.Resource if s.Sid == "UseDataKey"]) == [var.kms_key_arn]
    ])
    error_message = "Each data role keeps Decrypt and GenerateDataKey on the table key only."
  }
}

run "table_functions_get_the_data_role_and_table_arn" {
  assert {
    condition = alltrue([
      for f in keys(aws_iam_role.data) :
      aws_lambda_function.function[f].environment[0].variables["DATA_ROLE_ARN"] == aws_iam_role.data[f].arn
      && aws_lambda_function.function[f].environment[0].variables["TABLE_ARN"] == var.table_arn
      && aws_lambda_function.function[f].environment[0].variables["TABLE_NAME"] == var.table_name
    ])
    error_message = "Every table-using tool needs DATA_ROLE_ARN, TABLE_ARN and TABLE_NAME."
  }

  assert {
    condition     = !contains(keys(aws_lambda_function.function["interceptor"].environment[0].variables), "DATA_ROLE_ARN")
    error_message = "The interceptor has no data role."
  }
}

run "guardrail_denies_the_three_topics" {
  assert {
    condition     = toset([for t in aws_bedrock_guardrail.agent.topic_policy_config[0].topics_config : t.name]) == toset(["legal-advice", "medical-advice", "others-personal-data"])
    error_message = "The guardrail must carry exactly the three denied topics."
  }

  assert {
    condition     = alltrue([for t in aws_bedrock_guardrail.agent.topic_policy_config[0].topics_config : t.type == "DENY"])
    error_message = "Every topic must be DENY."
  }

  assert {
    condition     = alltrue([for t in aws_bedrock_guardrail.agent.topic_policy_config[0].topics_config : alltrue([for d in [lower(t.definition)] : !strcontains(d, "calendar") && !strcontains(d, "approval") && !strcontains(d, "time off")])])
    error_message = "Topic definitions must not cover calendar or approval questions."
  }
}

run "guardrail_filters_prompt_attacks_on_input_only" {
  assert {
    condition     = one([for f in aws_bedrock_guardrail.agent.content_policy_config[0].filters_config : f if f.type == "PROMPT_ATTACK"]).input_strength == "HIGH"
    error_message = "Prompt attacks are filtered at HIGH on input."
  }

  assert {
    condition     = one([for f in aws_bedrock_guardrail.agent.content_policy_config[0].filters_config : f if f.type == "PROMPT_ATTACK"]).output_strength == "NONE"
    error_message = "PROMPT_ATTACK output strength must be NONE."
  }

  assert {
    condition = alltrue([
      for f in aws_bedrock_guardrail.agent.content_policy_config[0].filters_config :
      f.input_strength == "MEDIUM" && f.output_strength == "MEDIUM" if f.type != "PROMPT_ATTACK"
    ])
    error_message = "The other content filters run at MEDIUM on both sides."
  }

  assert {
    condition     = length(aws_bedrock_guardrail.agent.content_policy_config[0].filters_config) == 6
    error_message = "Expect prompt attack plus hate, insults, sexual, violence and misconduct."
  }
}

run "guardrail_masks_email_and_phone_in_replies" {
  assert {
    condition     = toset([for p in aws_bedrock_guardrail.agent.sensitive_information_policy_config[0].pii_entities_config : p.type]) == toset(["EMAIL", "PHONE"])
    error_message = "Only email and phone are masked."
  }

  assert {
    condition     = alltrue([for p in aws_bedrock_guardrail.agent.sensitive_information_policy_config[0].pii_entities_config : p.output_action == "ANONYMIZE" && p.output_enabled])
    error_message = "Replies must anonymize email and phone."
  }

  assert {
    condition     = alltrue([for p in aws_bedrock_guardrail.agent.sensitive_information_policy_config[0].pii_entities_config : p.input_enabled == false])
    error_message = "Input is not masked: users may type their own details."
  }

  assert {
    condition     = aws_bedrock_guardrail.agent.blocked_input_messaging == aws_bedrock_guardrail.agent.blocked_outputs_messaging && strcontains(aws_bedrock_guardrail.agent.blocked_input_messaging, "HR ticket")
    error_message = "Blocked messages offer an HR ticket."
  }
}

run "runtime_uses_the_numbered_guardrail_version" {
  assert {
    condition     = aws_bedrock_guardrail_version.agent.skip_destroy == true
    error_message = "Old guardrail versions must stay for rollback."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["GUARDRAIL_ID"] == "gr1234abcd"
    error_message = "The runtime needs the guardrail id."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["GUARDRAIL_VERSION"] == "7" && aws_bedrockagentcore_agent_runtime.agent.environment_variables["GUARDRAIL_VERSION"] != "DRAFT"
    error_message = "The runtime must pin a numbered guardrail version."
  }

  assert {
    condition     = one([for s in jsondecode(aws_iam_role_policy.runtime.policy).Statement : s if s.Sid == "ApplyGuardrail"]).Resource == "arn:aws:bedrock:us-east-1:111111111111:guardrail/gr1234abcd"
    error_message = "ApplyGuardrail is allowed on this guardrail only."
  }
}

run "agent_meters_usage_through_its_own_data_role" {
  assert {
    condition = alltrue([
      for k in ["TABLE_NAME", "TABLE_ARN", "DATA_ROLE_ARN"] : contains(keys(aws_bedrockagentcore_agent_runtime.agent.environment_variables), k)
    ])
    error_message = "The agent needs the table, its ARN and its data role to meter usage."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["PRICE_IN_MICRO_USD_PER_1K"] == "800" && aws_bedrockagentcore_agent_runtime.agent.environment_variables["PRICE_OUT_MICRO_USD_PER_1K"] == "3200"
    error_message = "Prices default to the Nova Pro on-demand rates in micro-dollars per 1,000 tokens."
  }

  assert {
    condition     = jsondecode(aws_iam_role.data_agent.assume_role_policy).Statement[0].Principal.AWS == aws_iam_role.runtime.arn && jsondecode(aws_iam_role.data_agent.assume_role_policy).Statement[0].Condition.StringLike["aws:RequestTag/tenant_id"] == "?*"
    error_message = "Only the runtime role may assume the agent data role, and only with a tenant_id tag."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Action if s.Sid == "ReadUsage" || s.Sid == "ReadBudget"
    ] == ["dynamodb:GetItem", "dynamodb:GetItem"]
    error_message = "The agent reads with GetItem only."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "ReadUsage"
    ] == [["TENANT#$${aws:PrincipalTag/tenant_id}#USAGE#*"]]
    error_message = "Usage reads are limited to the tagged tenant's Usage partitions."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "ReadBudget"
    ] == [["TENANT#$${aws:PrincipalTag/tenant_id}"]]
    error_message = "Budget reads are limited to the tagged tenant's own partition."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Condition["ForAllValues:StringEquals"]["dynamodb:Attributes"] if s.Sid == "ReadBudget"
      ] == [["PK", "SK", "daily_tokens"]] && alltrue([
        for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Condition.Null["dynamodb:Attributes"] == "false" if s.Sid == "ReadBudget"
    ])
    error_message = "The budget read must name daily_tokens, and a read without a projection is denied."
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "MeterUsage"
    ] == [["TENANT#$${aws:PrincipalTag/tenant_id}#USAGE#*"]]
    error_message = "UpdateItem is limited to the tagged tenant's Usage partitions."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.data_agent.policy).Statement : s.Action if s.Sid == "MeterUsage"
    ]))) == "dynamodb:UpdateItem"
    error_message = "Metering needs UpdateItem and nothing else."
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.runtime.policy, "dynamodb:")
    error_message = "The runtime role has no table access of its own."
  }

  assert {
    condition     = jsondecode(aws_iam_role_policy.runtime_assume_data.policy).Statement[0].Resource == aws_iam_role.data_agent.arn && join(",", sort(jsondecode(aws_iam_role_policy.runtime_assume_data.policy).Statement[0].Action)) == "sts:AssumeRole,sts:TagSession"
    error_message = "The runtime role may only assume and tag the agent data role."
  }
}

run "agent_version_reaches_the_runtime_and_every_tool_lambda" {
  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["AGENT_VERSION"] == "abc123def456"
    error_message = "The runtime must carry the agent version."
  }

  assert {
    condition     = alltrue([for f in aws_lambda_function.function : f.environment[0].variables["AGENT_VERSION"] == "abc123def456"])
    error_message = "Every tool Lambda must carry the agent version."
  }
}

run "zip_upload_records_the_agent_version_as_metadata" {
  assert {
    condition     = aws_s3_object.agent.metadata["agent-version"] == "abc123def456"
    error_message = "The agent zip object must carry the agent-version metadata."
  }
}

run "default_runs_the_uploaded_zip_version" {
  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_artifact[0].code_configuration[0].code[0].s3[0].version_id == "v-123"
    error_message = "Without a pin the runtime runs the zip just uploaded."
  }
}

run "pin_overrides_the_uploaded_zip_version" {
  variables {
    agent_artifact_version_id = "pinned-version-1"
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_artifact[0].code_configuration[0].code[0].s3[0].version_id == "pinned-version-1"
    error_message = "A pinned version id must replace the uploaded one."
  }

  assert {
    condition     = aws_s3_object.agent.key == "agent/agent.zip"
    error_message = "The upload stays when the runtime is pinned."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["AGENT_VERSION"] == "old000000000"
    error_message = "A pinned runtime must carry the agent version of the pinned zip, not this build's."
  }

  assert {
    condition     = output.runtime_agent_version == "old000000000"
    error_message = "The module must export the version the runtime runs."
  }
}

run "pinned_zip_without_metadata_is_unknown" {
  variables {
    agent_artifact_version_id = "pinned-version-0"
  }

  override_data {
    target = data.aws_s3_object.pinned[0]
    values = { metadata = {} }
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["AGENT_VERSION"] == "unknown"
    error_message = "A pinned zip uploaded before the metadata existed runs as unknown."
  }
}

run "no_pin_reads_no_pinned_object_and_keeps_this_build_version" {
  assert {
    condition     = length(data.aws_s3_object.pinned) == 0
    error_message = "Without a pin there is no data source read."
  }

  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["AGENT_VERSION"] == "abc123def456"
    error_message = "Without a pin the runtime carries this build's version."
  }
}

run "an_empty_pin_is_rejected" {
  command = plan

  variables {
    agent_artifact_version_id = ""
  }

  expect_failures = [var.agent_artifact_version_id]
}

run "daily_token_budget_comes_from_variables" {
  variables {
    daily_token_budgets        = { acme = 1000000 }
    daily_token_budget_default = 150000
  }

  assert {
    condition     = jsondecode(aws_bedrockagentcore_agent_runtime.agent.environment_variables["DAILY_TOKEN_BUDGETS"]) == { acme = 1000000 } && aws_bedrockagentcore_agent_runtime.agent.environment_variables["DAILY_TOKEN_BUDGET_DEFAULT"] == "150000"
    error_message = "The runtime must get the per-tenant budget map and the default as environment variables."
  }
}

run "daily_token_budget_defaults_to_200000_with_no_map" {
  assert {
    condition     = aws_bedrockagentcore_agent_runtime.agent.environment_variables["DAILY_TOKEN_BUDGETS"] == "{}" && aws_bedrockagentcore_agent_runtime.agent.environment_variables["DAILY_TOKEN_BUDGET_DEFAULT"] == "200000"
    error_message = "With no variables set the budget is the 200,000 default and the map is empty."
  }
}

run "daily_token_budget_must_be_positive_whole_numbers" {
  command = plan

  variables {
    daily_token_budgets = { acme = 0 }
  }

  expect_failures = [var.daily_token_budgets]
}

run "daily_token_budget_default_must_be_positive" {
  command = plan

  variables {
    daily_token_budget_default = -1
  }

  expect_failures = [var.daily_token_budget_default]
}
