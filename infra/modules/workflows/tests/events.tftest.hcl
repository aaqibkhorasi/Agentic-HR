mock_provider "aws" {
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

  mock_resource "aws_cloudwatch_event_bus" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:event-bus/agentic-hr-test-pto-events" }
  }

  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:rule/agentic-hr-test-pto-events/test-rule" }
  }

  mock_resource "aws_cloudwatch_event_connection" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:connection/agentic-hr-test-webhook-acme/abc" }
  }

  mock_resource "aws_cloudwatch_event_api_destination" {
    defaults = { arn = "arn:aws:events:us-east-1:111111111111:api-destination/agentic-hr-test-webhook-acme/abc" }
  }

  mock_data "aws_secretsmanager_secret_version" {
    defaults = { secret_string = "synthetic-test-key" }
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
  tools_zip_path     = "versions.tf"
  nudge_tenants      = ["acme", "globex"]
}


run "event_source_mapping_reads_the_stream_with_retries_and_a_filter" {
  assert {
    condition = (
      aws_lambda_event_source_mapping.publisher.event_source_arn == var.table_stream_arn
      && aws_lambda_event_source_mapping.publisher.starting_position == "LATEST"
      && aws_lambda_event_source_mapping.publisher.batch_size == 10
      && aws_lambda_event_source_mapping.publisher.bisect_batch_on_function_error == true
      && aws_lambda_event_source_mapping.publisher.maximum_retry_attempts == 3
      && aws_lambda_event_source_mapping.publisher.maximum_record_age_in_seconds == 3600
      && aws_lambda_event_source_mapping.publisher.function_response_types == toset(["ReportBatchItemFailures"])
    )
    error_message = "Mapping: stream, LATEST, batch 10, bisect, 3 retries, 1 hour, batch item failures."
  }

  assert {
    condition     = aws_lambda_event_source_mapping.publisher.destination_config[0].on_failure[0].destination_arn == aws_sqs_queue.async_dlq.arn
    error_message = "Failed batches go to the dead-letter queue."
  }

  assert {
    condition = (
      jsondecode([for f in aws_lambda_event_source_mapping.publisher.filter_criteria[0].filter : f.pattern][0]).eventName == ["INSERT", "MODIFY"]
      && jsondecode([for f in aws_lambda_event_source_mapping.publisher.filter_criteria[0].filter : f.pattern][0]).dynamodb.Keys.SK.S == [{ prefix = "REQ#" }]
    )
    error_message = "The filter keeps INSERT and MODIFY records of REQ# items."
  }
}

run "publisher_function_settings" {
  assert {
    condition = (
      aws_lambda_function.publisher.handler == "workflows.events.publish.handler"
      && aws_lambda_function.publisher.environment[0].variables.TABLE_NAME == var.table_name
      && aws_lambda_function.publisher.environment[0].variables.EVENT_BUS_NAME == "agentic-hr-test-pto-events"
      && aws_cloudwatch_event_bus.pto.name == "agentic-hr-test-pto-events"
    )
    error_message = "The publisher gets the table name and the bus name."
  }
}

run "publisher_role_is_limited_to_event_claims_and_one_bus" {
  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Action if s.Sid == "CheckAndClaimEvents"][0] == ["dynamodb:GetItem", "dynamodb:PutItem"]
      && [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "CheckAndClaimEvents"][0] == ["TENANT#*#EVENT"]
      && [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Condition.Null["dynamodb:LeadingKeys"] if s.Sid == "CheckAndClaimEvents"][0] == "false"
    )
    error_message = "Table writes only on TENANT#*#EVENT keys."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Resource if s.Action == "events:PutEvents"] == [aws_cloudwatch_event_bus.pto.arn]
      && [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Resource if s.Sid == "ReadStream"][0] == var.table_stream_arn
      && [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Action if s.Sid == "ReadStream"][0] == ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator", "dynamodb:ListStreams"]
    )
    error_message = "PutEvents on the bus only; stream read on the stream only."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Resource if s.Action == "sqs:SendMessage"] == [aws_sqs_queue.async_dlq.arn]
    error_message = "The publisher may send only to the dead-letter queue."
  }
}

run "publisher_role_denies_every_employee_partition" {
  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Effect if s.Sid == "NeverTouchEmployeePartitions"][0] == "Deny"
      && [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Action if s.Sid == "NeverTouchEmployeePartitions"][0] == "dynamodb:*"
      && [for s in jsondecode(aws_iam_role_policy.publisher.policy).Statement : s.Condition["ForAnyValue:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "NeverTouchEmployeePartitions"][0] == ["TENANT#*#EMP#*"]
    )
    error_message = "An explicit Deny on TENANT#*#EMP#* keys for the publisher."
  }
}

run "calendar_function_and_data_role_cover_tenant_keys_only" {
  assert {
    condition = (
      aws_lambda_function.calendar.handler == "workflows.events.calendar.handler"
      && aws_lambda_function.calendar.environment[0].variables.TABLE_NAME == var.table_name
      && aws_lambda_function.calendar.environment[0].variables.TABLE_ARN == var.table_arn
      && aws_lambda_function.calendar.environment[0].variables.DATA_ROLE_ARN == aws_iam_role.calendar_data.arn
    )
    error_message = "The calendar function needs the table and its data role."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.calendar_data.policy).Statement : s.Action if s.Sid == "KeepCalendarEntries"][0] == ["dynamodb:PutItem", "dynamodb:DeleteItem"]
      && [for s in jsondecode(aws_iam_role_policy.calendar_data.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "KeepCalendarEntries"][0] == ["TENANT#$${aws:PrincipalTag/tenant_id}#EMP#*"]
    )
    error_message = "Put and delete only on the session tenant's employee partitions."
  }

  assert {
    condition = (
      [for s in jsondecode(aws_iam_role_policy.calendar_data.policy).Statement : s.Action if s.Sid == "CheckEmployeeExists"][0] == ["dynamodb:GetItem"]
      && [for s in jsondecode(aws_iam_role_policy.calendar_data.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] if s.Sid == "CheckEmployeeExists"][0] == ["TENANT#$${aws:PrincipalTag/tenant_id}"]
    )
    error_message = "Read the employee item only under the session tenant's own key."
  }

  assert {
    condition     = length([for s in jsondecode(aws_iam_role_policy.calendar_data.policy).Statement : s if try(s.Action[0], "") != "kms:Decrypt" && !contains(["KeepCalendarEntries", "CheckEmployeeExists"], s.Sid)]) == 0
    error_message = "The data role has no other table statements."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.calendar.policy).Statement : s.Resource if s.Sid == "AssumeDataRole"][0] == aws_iam_role.calendar_data.arn
    error_message = "The function role may assume only its data role."
  }
}

run "rule_matches_approved_and_cancelled_and_targets_the_calendar_with_retry_and_dlq" {
  assert {
    condition = (
      jsondecode(aws_cloudwatch_event_rule.calendar.event_pattern).source == ["agentic-hr.pto"]
      && jsondecode(aws_cloudwatch_event_rule.calendar.event_pattern).detail-type == ["PTOApproved", "PTOCancelled"]
      && aws_cloudwatch_event_rule.calendar.event_bus_name == "agentic-hr-test-pto-events"
    )
    error_message = "The rule matches the two detail types from source agentic-hr.pto on the PTO bus."
  }

  assert {
    condition = (
      aws_cloudwatch_event_target.calendar.arn == aws_lambda_function.calendar.arn
      && aws_cloudwatch_event_target.calendar.retry_policy[0].maximum_retry_attempts == 3
      && aws_cloudwatch_event_target.calendar.retry_policy[0].maximum_event_age_in_seconds == 3600
      && aws_cloudwatch_event_target.calendar.dead_letter_config[0].arn == aws_sqs_queue.async_dlq.arn
    )
    error_message = "The target retries 3 times within an hour, then dead-letters."
  }

  assert {
    condition     = aws_lambda_permission.calendar_from_bus.principal == "events.amazonaws.com" && aws_lambda_permission.calendar_from_bus.source_arn == aws_cloudwatch_event_rule.calendar.arn
    error_message = "Only the rule may invoke the calendar function."
  }
}

run "queue_policy_lets_the_publisher_and_the_event_rules_send" {
  assert {
    condition = (
      [for s in jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement : s.Principal.AWS if s.Sid == "PublisherSendsFailedBatches"] == [aws_iam_role.publisher.arn]
      && [for s in jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement : s.Principal.Service if s.Sid == "EventRulesSendFailedEvents"] == ["events.amazonaws.com"]
      && [for s in jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement : s.Condition.ArnEquals["aws:SourceArn"] if s.Sid == "EventRulesSendFailedEvents"][0] == [aws_cloudwatch_event_rule.calendar.arn]
    )
    error_message = "The publisher role and the calendar rule may send."
  }

  assert {
    condition = alltrue([
      for s in jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement :
      s.Action == "sqs:SendMessage" && s.Effect == "Allow" && s.Resource == aws_sqs_queue.async_dlq.arn
    ])
    error_message = "The queue policy allows only sqs:SendMessage on this queue."
  }
}

run "no_webhooks_by_default" {
  assert {
    condition = (
      length(aws_cloudwatch_event_connection.webhook) == 0
      && length(aws_cloudwatch_event_api_destination.webhook) == 0
      && length(aws_cloudwatch_event_rule.webhook) == 0
      && length(aws_cloudwatch_event_target.webhook) == 0
      && length(aws_iam_role.webhook) == 0
    )
    error_message = "No webhook resources without event_webhooks."
  }
}

run "one_webhook_builds_connection_destination_rule_and_target" {
  variables {
    event_webhooks = {
      acme = {
        url                = "https://hooks.example.com/pto"
        api_key_secret_arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:acme-hook-key"
      }
    }
  }

  assert {
    condition = (
      aws_cloudwatch_event_connection.webhook["acme"].authorization_type == "API_KEY"
      && aws_cloudwatch_event_api_destination.webhook["acme"].invocation_endpoint == "https://hooks.example.com/pto"
      && aws_cloudwatch_event_api_destination.webhook["acme"].http_method == "POST"
    )
    error_message = "API-key connection and a POST destination at the url."
  }

  assert {
    condition = (
      jsondecode(aws_cloudwatch_event_rule.webhook["acme"].event_pattern).detail.tenant_id == ["acme"]
      && jsondecode(aws_cloudwatch_event_rule.webhook["acme"].event_pattern).detail-type == ["PTORequested", "PTOApproved", "PTOCancelled"]
      && aws_cloudwatch_event_rule.webhook["acme"].event_bus_name == "agentic-hr-test-pto-events"
    )
    error_message = "The rule filters on the tenant id and the three detail types."
  }

  assert {
    condition = (
      aws_cloudwatch_event_target.webhook["acme"].retry_policy[0].maximum_retry_attempts == 3
      && aws_cloudwatch_event_target.webhook["acme"].retry_policy[0].maximum_event_age_in_seconds == 3600
      && aws_cloudwatch_event_target.webhook["acme"].dead_letter_config[0].arn == aws_sqs_queue.async_dlq.arn
    )
    error_message = "The webhook target retries and dead-letters."
  }

  assert {
    condition = (
      aws_cloudwatch_event_target.webhook["acme"].input_transformer[0].input_paths["detail"] == "$.detail"
      && aws_cloudwatch_event_target.webhook["acme"].input_transformer[0].input_template == "<detail>"
    )
    error_message = "The webhook body is the event detail only, with no account id."
  }

  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.webhook[0].policy).Statement : s.Action] == ["events:InvokeApiDestination"]
    error_message = "The webhook role may only invoke API destinations."
  }

  assert {
    condition     = length(jsondecode(aws_sqs_queue_policy.async_dlq.policy).Statement) == 4
    error_message = "The queue policy keeps four statements."
  }
}

run "webhook_url_must_be_https" {
  command = plan
  variables {
    event_webhooks = {
      acme = {
        url                = "http://hooks.example.com/pto"
        api_key_secret_arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:acme-hook-key"
      }
    }
  }

  expect_failures = [var.event_webhooks]
}

run "webhook_tenant_key_must_be_a_valid_tenant_id" {
  command = plan
  variables {
    event_webhooks = {
      "Bad Tenant" = {
        url                = "https://hooks.example.com/pto"
        api_key_secret_arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:acme-hook-key"
      }
    }
  }

  expect_failures = [var.event_webhooks]
}

run "outputs_name_the_bus_and_functions" {
  assert {
    condition = (
      output.pto_event_bus_name == "agentic-hr-test-pto-events"
      && output.pto_event_bus_arn == aws_cloudwatch_event_bus.pto.arn
      && output.event_publisher_function_name == "agentic-hr-test-event-publisher"
      && output.calendar_function_name == "agentic-hr-test-calendar-events"
    )
    error_message = "Bus and function outputs."
  }
}
