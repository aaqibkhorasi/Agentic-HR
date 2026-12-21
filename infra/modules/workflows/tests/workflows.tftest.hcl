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
        { model_arn = "arn:aws:bedrock:us-west-2::foundation-model/amazon.nova-pro-v1:0" },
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
  agent_version  = "abc123def456"
  tools_zip_path = "versions.tf"
}

run "manager_has_48_hours_by_default" {
  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).States.WaitForManager.TimeoutSeconds == 172800
    error_message = "The manager wait must time out after 172800 seconds by default."
  }

  assert {
    condition     = !contains(keys(jsondecode(aws_sfn_state_machine.approval.definition).States.WaitAfterEscalation), "TimeoutSeconds")
    error_message = "The escalated wait has no timeout."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).States.WaitForManager.Catch[0].ErrorEquals[0] == "States.Timeout"
    error_message = "A timeout must move the request to escalation."
  }
}

run "timeout_follows_variable" {
  variables {
    escalation_seconds = 60
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).States.WaitForManager.TimeoutSeconds == 60
    error_message = "escalation_seconds must set the timeout."
  }
}

run "retries_only_lambda_service_errors" {
  assert {
    condition = alltrue([
      for s in ["WaitForManager", "WaitAfterEscalation"] :
      join(",", sort(jsondecode(aws_sfn_state_machine.approval.definition).States[s].Retry[0].ErrorEquals)) == "Lambda.AWSLambdaException,Lambda.SdkClientException,Lambda.ServiceException,Lambda.TooManyRequestsException"
    ])
    error_message = "The hold task retries only Lambda service errors, so a notice is never sent twice."
  }
}

run "first_state_unwraps_the_pipe_array" {
  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).StartAt == "Unwrap"
    error_message = "The machine must start at Unwrap."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).States.Unwrap.InputPath == "$[0]" && jsondecode(aws_sfn_state_machine.approval.definition).States.Unwrap.Next == "Brief"
    error_message = "Pipes sends a one-element array; Unwrap must take its first item."
  }
}

run "notify_decision_retries_task_failures" {
  assert {
    condition = (
      jsondecode(aws_sfn_state_machine.approval.definition).States.NotifyDecision.Retry[0].ErrorEquals == ["States.TaskFailed"] &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.NotifyDecision.Retry[0].IntervalSeconds == 2 &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.NotifyDecision.Retry[0].MaxAttempts == 3 &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.NotifyDecision.Retry[0].BackoffRate == 2
    )
    error_message = "The decision notice retries task failures with backoff."
  }
}

run "machine_is_standard_logged_and_traced" {
  assert {
    condition     = aws_sfn_state_machine.approval.type == "STANDARD"
    error_message = "The workflow waits for days, so it must be Standard."
  }

  assert {
    condition     = aws_sfn_state_machine.approval.logging_configuration[0].level == "ERROR" && !aws_sfn_state_machine.approval.logging_configuration[0].include_execution_data
    error_message = "Log errors only, without execution data."
  }

  assert {
    condition     = aws_sfn_state_machine.approval.tracing_configuration[0].enabled
    error_message = "X-Ray tracing must be on."
  }
}

run "pipe_starts_only_on_new_pending_requests" {
  assert {
    condition     = jsondecode(aws_pipes_pipe.approval_start.source_parameters[0].filter_criteria[0].filter[0].pattern).eventName == ["INSERT"]
    error_message = "Only INSERT events start a workflow."
  }

  assert {
    condition     = jsondecode(aws_pipes_pipe.approval_start.source_parameters[0].filter_criteria[0].filter[0].pattern).dynamodb.NewImage.SK.S[0].prefix == "REQ#"
    error_message = "Only REQ# items start a workflow."
  }

  assert {
    condition     = jsondecode(aws_pipes_pipe.approval_start.source_parameters[0].filter_criteria[0].filter[0].pattern).dynamodb.NewImage.status.S == ["PENDING"]
    error_message = "Only PENDING requests start a workflow."
  }

  assert {
    condition     = aws_pipes_pipe.approval_start.source == var.table_stream_arn && aws_pipes_pipe.approval_start.target == aws_sfn_state_machine.approval.arn
    error_message = "The pipe reads the table stream and starts the state machine."
  }

  assert {
    condition     = aws_pipes_pipe.approval_start.source_parameters[0].dynamodb_stream_parameters[0].starting_position == "LATEST" && aws_pipes_pipe.approval_start.source_parameters[0].dynamodb_stream_parameters[0].batch_size == 1
    error_message = "Read from LATEST, one record at a time."
  }

  assert {
    condition     = aws_pipes_pipe.approval_start.target_parameters[0].step_function_state_machine_parameters[0].invocation_type == "FIRE_AND_FORGET"
    error_message = "The pipe must not wait for the execution."
  }

  assert {
    condition     = alltrue([for k in ["pk", "sk", "request_id", "approver_id"] : contains(keys(jsondecode(aws_pipes_pipe.approval_start.target_parameters[0].input_template)), k)])
    error_message = "The input carries pk, sk, request_id and approver_id."
  }
}

run "pipe_input_placeholders_are_unescaped" {
  assert {
    condition = alltrue([
      for t in ["<$.dynamodb.NewImage.PK.S>", "<$.dynamodb.NewImage.SK.S>", "<$.dynamodb.NewImage.request_id.S>", "<$.dynamodb.NewImage.approver_id.S>"] :
      strcontains(aws_pipes_pipe.approval_start.target_parameters[0].input_template, t)
    ])
    error_message = "The raw input template must hold literal <$.path> tokens; Pipes cannot substitute escaped ones."
  }

  assert {
    condition     = !strcontains(aws_pipes_pipe.approval_start.target_parameters[0].input_template, "\\u003c")
    error_message = "The input template must not be HTML-escaped."
  }
}

run "topic_uses_the_data_key" {
  assert {
    condition     = aws_sns_topic.notices.kms_master_key_id == var.kms_key_arn
    error_message = "The notices topic must be encrypted with the data key."
  }

  assert {
    condition     = aws_sns_topic.notices.name == "agentic-hr-test-notices"
    error_message = "Topic name must be <name_prefix>-notices."
  }
}

run "hold_role_is_least_privilege" {
  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.hold.policy).Statement : s.Action if s.Sid == "UseTable"
    ]))) == "dynamodb:GetItem,dynamodb:PutItem,dynamodb:UpdateItem"
    error_message = "The hold function reads, marks and audits; it never deletes or scans."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.hold.policy).Statement : s.Resource == var.table_arn if s.Sid == "UseTable"
    ])
    error_message = "Table access is limited to the table, not its indexes."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.hold.policy).Statement : s.Action if s.Sid == "UseDataKey"
    ]))) == "kms:Decrypt,kms:GenerateDataKey"
    error_message = "The hold function needs only Decrypt and GenerateDataKey on the key."
  }

  assert {
    condition     = join(",", sort([for s in jsondecode(aws_iam_role_policy.hold.policy).Statement : s.Sid])) == "PublishNotices,ResumeWorkflow,UseDataKey,UseTable,WriteOwnLogs"
    error_message = "The hold role has exactly these statements."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.hold.policy).Statement : s.Resource != "*" if s.Sid != "ResumeWorkflow"
    ])
    error_message = "Only states:SendTaskSuccess, which has no resource types, may use *."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.hold.policy).Statement : s.Action if s.Sid == "ResumeWorkflow"] == ["states:SendTaskSuccess"]
    error_message = "The hold function may only send task success."
  }
}

run "hold_function_is_configured" {
  assert {
    condition     = aws_lambda_function.hold.handler == "workflows.approval.hold.handler" && aws_lambda_function.hold.memory_size == 256 && aws_lambda_function.hold.timeout == 10
    error_message = "hold_for_decision: handler, 256 MB, 10 s."
  }

  assert {
    condition     = aws_lambda_function.hold.environment[0].variables["TABLE_NAME"] == var.table_name && aws_lambda_function.hold.environment[0].variables["TOPIC_ARN"] == aws_sns_topic.notices.arn
    error_message = "The hold function needs the table name and the topic ARN."
  }
}

run "machine_and_pipe_roles_are_narrow" {
  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.machine.policy).Statement : s.Resource != "*" if !contains(["DeliverLogs", "Trace"], s.Sid)
    ])
    error_message = "Only log delivery and X-Ray, which need *, may use it."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.machine.policy).Statement : s.Action if s.Sid == "InvokeHold"] == ["lambda:InvokeFunction"]
    error_message = "The machine invokes only the hold function."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.pipe.policy).Statement : s.Resource != "*"
    ])
    error_message = "The pipe role names its resources."
  }

  assert {
    condition = join(",", sort(flatten([
      for s in jsondecode(aws_iam_role_policy.pipe.policy).Statement : s.Action
    ]))) == "dynamodb:DescribeStream,dynamodb:GetRecords,dynamodb:GetShardIterator,kms:Decrypt,sqs:SendMessage,states:StartExecution"
    error_message = "The pipe reads the stream, decrypts, starts executions and sends to the dead-letter queue."
  }
}

run "outputs" {
  assert {
    condition     = output.state_machine_arn == aws_sfn_state_machine.approval.arn && output.notices_topic_arn == aws_sns_topic.notices.arn && output.hold_function_name == "agentic-hr-test-hold-for-decision"
    error_message = "Outputs must give the machine ARN, the topic ARN and the hold function name."
  }
}

run "brief_state_sits_between_unwrap_and_the_wait_and_never_blocks_it" {
  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Next == "WaitForManager"
    error_message = "Brief must lead to WaitForManager."
  }

  assert {
    condition = (
      jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.TimeoutSeconds == 30 &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.ResultPath == null
    )
    error_message = "Brief times out after 30 seconds and keeps no result."
  }

  assert {
    condition = (
      length(jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Catch) == 1 &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Catch[0].ErrorEquals == ["States.ALL"] &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Catch[0].Next == "WaitForManager" &&
      jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Catch[0].ResultPath == "$.brief_error"
    )
    error_message = "Any briefing failure must fall through to WaitForManager."
  }

  assert {
    condition = (
      jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Retry[0].MaxAttempts == 1 &&
      join(",", sort(jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Retry[0].ErrorEquals)) == "Lambda.AWSLambdaException,Lambda.SdkClientException,Lambda.ServiceException,Lambda.TooManyRequestsException"
    )
    error_message = "Brief retries once, and only Lambda service errors."
  }

  assert {
    condition     = jsondecode(aws_sfn_state_machine.approval.definition).States.Brief.Parameters.Payload == { "pk.$" = "$.pk", "sk.$" = "$.sk" }
    error_message = "Brief receives only the request keys."
  }
}

run "machine_may_invoke_the_brief_function" {
  assert {
    condition = length([
      for s in jsondecode(aws_iam_role_policy.machine.policy).Statement :
      s if s.Sid == "InvokeBrief" && s.Action == "lambda:InvokeFunction" && s.Resource == aws_lambda_function.brief.arn
    ]) == 1
    error_message = "The state machine role must be allowed to invoke the brief function."
  }
}

run "brief_data_role_is_tenant_scoped_and_narrow" {
  assert {
    condition = (
      jsondecode(aws_iam_role.brief_data.assume_role_policy).Statement[0].Principal.AWS == aws_iam_role.brief.arn &&
      jsondecode(aws_iam_role.brief_data.assume_role_policy).Statement[0].Condition.StringLike["aws:RequestTag/tenant_id"] == "?*"
    )
    error_message = "Only the brief role may assume its data role, and only with a tenant_id tag."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement :
      s.Condition.Null["dynamodb:LeadingKeys"] == "false" if s.Sid != "UseDataKey"
    ])
    error_message = "Every table statement requires a leading key."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "ReadTenantData"][0].Action == ["dynamodb:GetItem", "dynamodb:Query"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "ReadTenantData"][0].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"]
    )
    error_message = "Reads are limited to the tagged tenant's keys."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateRequestItems"][0].Action == ["dynamodb:UpdateItem"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateRequestItems"][0].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["TENANT#$${aws:PrincipalTag/tenant_id}#EMP#*"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateRequestItems"][0].Condition["ForAllValues:StringEquals"]["dynamodb:Attributes"] == ["PK", "SK", "briefing", "status"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateRequestItems"][0].Condition.Null == { "dynamodb:LeadingKeys" = "false", "dynamodb:Attributes" = "false" }
    )
    error_message = "UpdateItem on request items may touch only the briefing (and read status)."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateUsageItems"][0].Action == ["dynamodb:UpdateItem"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateUsageItems"][0].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["TENANT#$${aws:PrincipalTag/tenant_id}#USAGE#*"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateUsageItems"][0].Condition["ForAllValues:StringEquals"]["dynamodb:Attributes"] == ["PK", "SK", "input_tokens", "output_tokens", "requests", "est_cost_micro_usd"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "UpdateUsageItems"][0].Condition.Null == { "dynamodb:LeadingKeys" = "false", "dynamodb:Attributes" = "false" }
    )
    error_message = "UpdateItem on usage items may touch only the token counters."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "PutAuditItems"][0].Action == ["dynamodb:PutItem"] &&
      [for s in jsondecode(aws_iam_role_policy.brief_data.policy).Statement : s if s.Sid == "PutAuditItems"][0].Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["TENANT#$${aws:PrincipalTag/tenant_id}#AUDIT#*"]
    )
    error_message = "PutItem only on audit items of the tagged tenant."
  }

  assert {
    condition     = length(aws_iam_role.brief_data.name) <= 64
    error_message = "IAM role names are limited to 64 characters."
  }
}

run "brief_function_may_call_only_the_agent_model" {
  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.brief.policy).Statement : s if s.Sid == "InvokeBriefModel"][0].Action == "bedrock:InvokeModel" &&
      toset([for s in jsondecode(aws_iam_role_policy.brief.policy).Statement : s if s.Sid == "InvokeBriefModel"][0].Resource) == toset([
        "arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.amazon.nova-pro-v1:0",
        "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0",
        "arn:aws:bedrock:us-west-2::foundation-model/amazon.nova-pro-v1:0",
      ])
    )
    error_message = "InvokeModel only on the model's inference profile and its foundation models."
  }

  assert {
    condition = length([
      for s in jsondecode(aws_iam_role_policy.brief.policy).Statement : s if s.Resource == "*"
    ]) == 0
    error_message = "The brief function role has no wildcard resource."
  }

  assert {
    condition = (
      length([for s in jsondecode(aws_iam_role_policy.brief.policy).Statement : s if s.Sid == "AssumeDataRole" && s.Resource == aws_iam_role.brief_data.arn]) == 1 &&
      length([for s in jsondecode(aws_iam_role_policy.brief.policy).Statement : s if can(regex("dynamodb", jsonencode(s.Action)))]) == 0
    )
    error_message = "The function reaches the table only through its data role."
  }
}

run "brief_function_environment" {
  assert {
    condition = (
      aws_lambda_function.brief.handler == "workflows.approval.brief.handler" &&
      aws_lambda_function.brief.timeout < 30 &&
      aws_lambda_function.brief.environment[0].variables.TABLE_NAME == "agentic-hr-test-hr-agent" &&
      aws_lambda_function.brief.environment[0].variables.TABLE_ARN == var.table_arn &&
      aws_lambda_function.brief.environment[0].variables.DATA_ROLE_ARN == aws_iam_role.brief_data.arn &&
      aws_lambda_function.brief.environment[0].variables.MODEL_ID == "us.amazon.nova-pro-v1:0" &&
      aws_lambda_function.brief.environment[0].variables.PRICE_IN_MICRO_USD_PER_1K == "800" &&
      aws_lambda_function.brief.environment[0].variables.PRICE_OUT_MICRO_USD_PER_1K == "3200"
    )
    error_message = "The brief function needs the table, data role, model and prices."
  }
}

run "async_dlq_is_encrypted_and_kept_two_weeks" {
  assert {
    condition     = aws_sqs_queue.async_dlq.name == "agentic-hr-test-async-dlq" && aws_sqs_queue.async_dlq.sqs_managed_sse_enabled == true && aws_sqs_queue.async_dlq.message_retention_seconds == 1209600
    error_message = "The queue is <prefix>-async-dlq, SSE-SQS encrypted, 14-day retention."
  }

  assert {
    condition     = output.async_dlq_name == "agentic-hr-test-async-dlq" && output.async_dlq_arn == aws_sqs_queue.async_dlq.arn
    error_message = "The queue name and ARN are outputs."
  }
}

run "pipe_retries_three_times_within_an_hour_then_dead_letters" {
  assert {
    condition     = aws_pipes_pipe.approval_start.source_parameters[0].dynamodb_stream_parameters[0].maximum_retry_attempts == 3 && aws_pipes_pipe.approval_start.source_parameters[0].dynamodb_stream_parameters[0].maximum_record_age_in_seconds == 3600
    error_message = "The pipe retries 3 times and drops records older than an hour."
  }

  assert {
    condition     = aws_pipes_pipe.approval_start.source_parameters[0].dynamodb_stream_parameters[0].dead_letter_config[0].arn == aws_sqs_queue.async_dlq.arn
    error_message = "Failed records go to the dead-letter queue."
  }
}

run "scheduler_retries_three_times_within_an_hour_then_dead_letters" {
  assert {
    condition     = aws_scheduler_schedule.nudges.target[0].retry_policy[0].maximum_retry_attempts == 3 && aws_scheduler_schedule.nudges.target[0].retry_policy[0].maximum_event_age_in_seconds == 3600
    error_message = "The schedule retries 3 times within an hour."
  }

  assert {
    condition     = aws_scheduler_schedule.nudges.target[0].dead_letter_config[0].arn == aws_sqs_queue.async_dlq.arn
    error_message = "Failed starts go to the dead-letter queue."
  }
}

run "only_the_pipe_and_scheduler_roles_may_send_to_the_queue" {
  assert {
    condition = alltrue([
      for p in [aws_iam_role_policy.pipe.policy, aws_iam_role_policy.nudges_scheduler.policy] :
      [for s in jsondecode(p).Statement : s.Resource if s.Action == "sqs:SendMessage"] == [aws_sqs_queue.async_dlq.arn]
    ])
    error_message = "Each role may send only to this queue."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement :
      s.Action == "sqs:SendMessage" && s.Effect == "Allow" && s.Resource == aws_sqs_queue.async_dlq.arn
    ])
    error_message = "The queue policy allows only sqs:SendMessage on this queue."
  }

  assert {
    condition     = sort([for s in jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement : s.Principal.AWS if try(s.Principal.AWS, null) != null]) == sort([aws_iam_role.pipe.arn, aws_iam_role.nudges_scheduler.arn, aws_iam_role.publisher.arn])
    error_message = "Only the pipe, scheduler and publisher roles are role principals (the events service is covered in events.tftest.hcl)."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.nudges_scheduler.policy).Statement : s.Action if s.Sid == "StartNudges"] == ["states:StartExecution"]
    error_message = "The scheduler role still starts only the nudge machine."
  }
}

run "audit_writing_hold_lambda_carries_the_agent_version" {
  assert {
    condition     = alltrue([for f in [aws_lambda_function.hold, aws_lambda_function.brief] : f.environment[0].variables["AGENT_VERSION"] == "abc123def456"])
    error_message = "Lambdas that write audit records must carry the agent version."
  }
}

run "brief_function_gets_the_daily_token_budget" {
  variables {
    daily_token_budgets        = { acme = 1000000 }
    daily_token_budget_default = 150000
  }

  assert {
    condition     = jsondecode(aws_lambda_function.brief.environment[0].variables.DAILY_TOKEN_BUDGETS) == { acme = 1000000 } && aws_lambda_function.brief.environment[0].variables.DAILY_TOKEN_BUDGET_DEFAULT == "150000"
    error_message = "The brief function checks the same daily budget as the agent."
  }
}
