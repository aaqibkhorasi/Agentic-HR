# AgentCore Gateway: one MCP endpoint for the agent's tools.
#
# Identity flow (docs/diagrams/agent-identity-flow.drawio.png):
# - the gateway accepts only access tokens from our Cognito app client,
# - a REQUEST interceptor reads the token and sets x-tenant-id, x-employee-id
#   and x-role on every call; its headers override any the caller sent,
# - each target allowlists those three headers plus x-session-id (kept by the
#   interceptor only if well formed), which reach the tool Lambda in its
#   client context.

locals {
  gateway_name     = "${var.name_prefix}-tools"
  discovery_url    = "${var.issuer_url}/.well-known/openid-configuration"
  identity_headers = ["x-tenant-id", "x-employee-id", "x-role"]
  # x-session-id is a correlation id for audit records, never identity.
  target_headers = concat(local.identity_headers, ["x-session-id"])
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
    allowed_request_headers = local.target_headers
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
    allowed_request_headers = local.target_headers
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

# Request tools. Their schemas take dates, a leave type and a request id, never
# a tenant or employee id: whose requests they touch comes from the headers.
resource "aws_bedrockagentcore_gateway_target" "submit_pto_request" {
  name               = "submit"
  description        = "Book time off for the caller."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["submit_pto_request"].arn

        tool_schema {
          inline_payload {
            name        = "submit_pto_request"
            description = "Book time off for the signed-in employee. Checks balance, notice, probation, blackout dates and overlaps, then sends the request to their manager. Only call it after the employee has confirmed the dates and leave type."

            input_schema {
              type = "object"

              property {
                name        = "start"
                type        = "string"
                description = "First day off, YYYY-MM-DD."
                required    = true
              }

              property {
                name        = "end"
                type        = "string"
                description = "Last day off, YYYY-MM-DD. The same as start for one day."
                required    = true
              }

              property {
                name        = "leave_type"
                type        = "string"
                description = "VACATION, SICK or PERSONAL."
                required    = true
              }

              property {
                name        = "note"
                type        = "string"
                description = "Optional note for the manager, up to 500 characters."
              }
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "cancel_pto_request" {
  name               = "cancel"
  description        = "Cancel one of the caller's pending requests."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["cancel_pto_request"].arn

        tool_schema {
          inline_payload {
            name        = "cancel_pto_request"
            description = "Cancel one of the signed-in employee's pending time off requests and return its hours to their balance. Only call it after the employee has confirmed which request."

            input_schema {
              type = "object"

              property {
                name        = "request_id"
                type        = "string"
                description = "The request id from get_my_requests or submit_pto_request, for example r_0123456789ab."
                required    = true
              }
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "escalate_to_hr" {
  name               = "escalate"
  description        = "Open an HR ticket for the caller."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["escalate_to_hr"].arn

        tool_schema {
          inline_payload {
            name        = "escalate_to_hr"
            description = "Open an HR ticket so HR contacts the signed-in employee. Only call it after the employee has agreed to open a ticket. Reply with the ticket id."
            input_schema {
              type = "object"

              property {
                name        = "topic"
                type        = "string"
                description = "The question the HR agent could not answer, as a short, neutral topic of at most 120 characters, with no personal data beyond what HR needs."
                required    = true
              }

              property {
                name        = "details"
                type        = "string"
                description = "Optional extra detail for HR, at most 1000 characters."
                required    = false
              }
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "get_my_requests" {
  name               = "requests"
  description        = "The caller's own time off requests."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["get_my_requests"].arn

        tool_schema {
          inline_payload {
            name        = "get_my_requests"
            description = "List the signed-in employee's own time off requests with their ids, dates, hours and status, newest first. Takes no arguments."

            input_schema {
              type = "object"
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "find_candidate_dates" {
  name               = "dates"
  description        = "Best windows of time off in a month for the caller, ranked by team load."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["find_candidate_dates"].arn

        tool_schema {
          inline_payload {
            name        = "find_candidate_dates"
            description = "Find the best windows of consecutive business days for the signed-in employee to take time off in a month, when the team is least busy. Each window is checked against the company rules, so only bookable windows are returned, ranked, with counts of teammates off, team events, holidays and a reason. Never rank or invent dates yourself."

            input_schema {
              type = "object"

              property {
                name        = "month"
                type        = "string"
                description = "The month to search, YYYY-MM."
                required    = true
              }

              property {
                name        = "days"
                type        = "integer"
                description = "How many business days off, from 1 to 10."
                required    = true
              }

              property {
                name        = "leave_type"
                type        = "string"
                description = "VACATION, SICK or PERSONAL. Defaults to VACATION."
              }
            }
          }
        }
      }
    }
  }
}

# Manager tools. Only managers and HR are offered them (agent/tools_by_role.py),
# and each tool checks the request's approver itself. Like the request tools,
# their schemas carry no tenant or employee ids.

resource "aws_bedrockagentcore_gateway_target" "list_pending_approvals" {
  name               = "approvals"
  description        = "Requests waiting for the caller's approval."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["list_pending_approvals"].arn

        tool_schema {
          inline_payload {
            name        = "list_pending_approvals"
            description = "List the time off requests waiting for the signed-in manager's approval, oldest first, with their ids, employee names, dates, hours and notes. Takes no arguments."

            input_schema {
              type = "object"
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "decide_request" {
  name               = "decide"
  description        = "Approve or reject a request waiting on the caller."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["decide_request"].arn

        tool_schema {
          inline_payload {
            name        = "decide_request"
            description = "Approve or reject one time off request that is waiting for the signed-in manager. Only call it after the manager has confirmed which request and the decision."

            input_schema {
              type = "object"

              property {
                name        = "request_id"
                type        = "string"
                description = "The request id from list_pending_approvals, for example r_0123456789ab."
                required    = true
              }

              property {
                name        = "decision"
                type        = "string"
                description = "APPROVE or REJECT."
                required    = true
              }

              property {
                name        = "reason"
                type        = "string"
                description = "Optional reason, up to 500 characters."
              }
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "get_team_calendar" {
  name               = "calendar"
  description        = "Approved time off of the caller's direct reports."
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id

  credential_provider_configuration {
    gateway_iam_role {}
  }

  metadata_configuration {
    allowed_request_headers = local.target_headers
  }

  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.function["get_team_calendar"].arn

        tool_schema {
          inline_payload {
            name        = "get_team_calendar"
            description = "Show the approved time off of the signed-in manager's direct reports that overlaps a date range of up to 92 days, sorted by start date."

            input_schema {
              type = "object"

              property {
                name        = "start"
                type        = "string"
                description = "First day of the range, YYYY-MM-DD."
                required    = true
              }

              property {
                name        = "end"
                type        = "string"
                description = "Last day of the range, YYYY-MM-DD."
                required    = true
              }
            }
          }
        }
      }
    }
  }
}
