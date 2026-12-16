# AgentCore Gateway: one MCP endpoint for the agent's tools.
#
# Identity flow (docs/diagrams/agent-identity-flow.drawio.png):
# - the gateway accepts only access tokens from our Cognito app client,
# - a REQUEST interceptor reads the token and sets x-tenant-id, x-employee-id
#   and x-role on every call; its headers override any the caller sent,
# - each target allowlists exactly those three headers, which reach the tool
#   Lambda in its client context.

locals {
  gateway_name     = "${var.name_prefix}-tools"
  discovery_url    = "${var.issuer_url}/.well-known/openid-configuration"
  identity_headers = ["x-tenant-id", "x-employee-id", "x-role"]
}

resource "aws_iam_role" "gateway" {
  name = "${var.name_prefix}-gateway"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "bedrock-agentcore.amazonaws.com" }
        Action    = "sts:AssumeRole"
        Condition = {
          StringEquals = { "aws:SourceAccount" = local.account_id }
          ArnLike = {
            "aws:SourceArn" = "arn:${local.partition}:bedrock-agentcore:${local.region}:${local.account_id}:gateway/${local.gateway_name}-*"
          }
        }
      },
    ]
  })
}

# The gateway calls the tools and the interceptor with this role, and nothing else.
resource "aws_iam_role_policy" "gateway" {
  name = "invoke-tools"
  role = aws_iam_role.gateway.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeToolsAndInterceptor"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = [for f in aws_lambda_function.function : f.arn]
      },
    ]
  })
}

resource "aws_bedrockagentcore_gateway" "tools" {
  name            = local.gateway_name
  description     = "HR agent tools; identity comes from the caller's access token."
  role_arn        = aws_iam_role.gateway.arn
  protocol_type   = "MCP"
  authorizer_type = "CUSTOM_JWT"

  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url   = local.discovery_url
      allowed_clients = [var.client_id]
    }
  }

  interceptor_configuration {
    interception_points = ["REQUEST"]

    interceptor {
      lambda {
        arn = aws_lambda_function.function["interceptor"].arn
      }
    }

    input_configuration {
      pass_request_headers = true
    }
  }

  depends_on = [aws_iam_role_policy.gateway]
}

resource "aws_bedrockagentcore_gateway_target" "search_policy" {
  name               = "policy"
  description        = "Search the caller's company handbook."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.identity_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["search_policy"].arn

        tool_schema {
          inline_payload {
            name        = "search_policy"
            description = "Search the employee's company handbook. Returns the most relevant sections with their section ids, to cite in the answer."

            input_schema {
              type = "object"

              property {
                name        = "query"
                type        = "string"
                description = "What to look for, in plain words (1 to 500 characters)."
                required    = true
              }
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "get_pto_balance" {
  name               = "pto"
  description        = "The caller's own leave balances."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.identity_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["get_pto_balance"].arn

        tool_schema {
          inline_payload {
            name        = "get_pto_balance"
            description = "Get the signed-in employee's own leave balances (vacation, sick, personal) in hours. Takes no arguments."

            input_schema {
              type = "object"
            }
          }
        }
      }
    }
  }
}
