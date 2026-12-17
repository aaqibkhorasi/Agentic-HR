mock_provider "aws" {
  mock_resource "aws_apigatewayv2_api" {
    defaults = {
      id           = "abc123"
      api_endpoint = "https://abc123.execute-api.us-east-1.amazonaws.com"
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
}

variables {
  name_prefix = "agentic-hr-test"
  issuer_url  = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TEST"
  client_id   = "client-123"
  runtime_arn = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/agentic_hr_test_agent-abc"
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
}
