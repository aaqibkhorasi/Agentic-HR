# Public HTTP API for the chat UI: POST /chat, checked by a Cognito JWT
# authorizer and forwarded unchanged to the AgentCore Runtime, which verifies
# the same token again. API Gateway is the front door, not the security
# boundary: the runtime and the tool gateway check identity themselves.

locals {
  # arn:aws:bedrock-agentcore:<region>:<account>:runtime/<id>
  arn_parts      = split(":", var.runtime_arn)
  runtime_region = local.arn_parts[3]
  runtime_id     = split("/", local.arn_parts[5])[1]
  # The runtime id plus accountId, not the URL-encoded ARN: API Gateway decodes
  # %2F in an integration path, which breaks the ARN form (404 UnknownOperation).
  runtime_url = "https://bedrock-agentcore.${local.runtime_region}.amazonaws.com/runtimes/${local.runtime_id}/invocations?accountId=${local.arn_parts[4]}&qualifier=DEFAULT"
}

resource "aws_apigatewayv2_api" "this" {
  name          = "${var.name_prefix}-api"
  protocol_type = "HTTP"
  description   = "Chat API in front of the HR agent."

  dynamic "cors_configuration" {
    for_each = length(var.cors_allow_origins) > 0 ? [1] : []
    content {
      allow_origins = var.cors_allow_origins
      allow_methods = ["GET", "POST", "OPTIONS"]
      allow_headers = ["authorization", "content-type", "x-amzn-bedrock-agentcore-runtime-session-id"]
      max_age       = 300
    }
  }
}

resource "aws_apigatewayv2_authorizer" "jwt" {
  api_id           = aws_apigatewayv2_api.this.id
  name             = "cognito"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    issuer = var.issuer_url
    # Cognito access tokens have no aud claim; the authorizer then checks client_id.
    audience = [var.client_id]
  }
}

resource "aws_apigatewayv2_integration" "runtime" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "HTTP_PROXY"
  integration_method     = "POST"
  integration_uri        = local.runtime_url
  payload_format_version = "1.0"
  timeout_milliseconds   = 30000
  # No header mappings: API Gateway refuses to set X-Amzn-* headers, so clients
  # send the runtime's session header (X-Amzn-Bedrock-AgentCore-Runtime-Session-Id)
  # themselves and it is passed through with the rest of the request.
}

resource "aws_apigatewayv2_route" "chat" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /chat"
  target             = "integrations/${aws_apigatewayv2_integration.runtime.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.this.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_rate_limit  = var.throttle_rate
    throttling_burst_limit = var.throttle_burst
  }

  # Tenant and role only: enough for per-tenant traffic and errors, no personal ids.
  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.access.arn
    format = jsonencode({
      requestId          = "$context.requestId"
      routeKey           = "$context.routeKey"
      status             = "$context.status"
      latencyMs          = "$context.responseLatency"
      integrationLatency = "$context.integrationLatency"
      integrationStatus  = "$context.integrationStatus"
      authorizerError    = "$context.authorizer.error"
      tenantId           = "$context.authorizer.claims.tenant_id"
      role               = "$context.authorizer.claims.role"
    })
  }
}
