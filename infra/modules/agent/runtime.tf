# AgentCore Runtime: the HR agent, deployed from the code zip in S3.
#
# Only access tokens from our Cognito app client may call it. The Authorization
# header is allowlisted so the agent can forward the same token to the gateway.

locals {
  # Runtime names allow letters, digits and underscores only.
  runtime_name = replace("${var.name_prefix}-agent", "-", "_")
}

data "aws_bedrock_inference_profile" "agent" {
  inference_profile_id = var.model_id
}

resource "aws_iam_role" "runtime" {
  name = "${var.name_prefix}-agent-runtime"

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
            "aws:SourceArn" = "arn:${local.partition}:bedrock-agentcore:${local.region}:${local.account_id}:*"
          }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "runtime" {
  name = "run-agent"
  role = aws_iam_role.runtime.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "InvokeAgentModel"
        Effect = "Allow"
        Action = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
        Resource = concat(
          [data.aws_bedrock_inference_profile.agent.inference_profile_arn],
          [for m in data.aws_bedrock_inference_profile.agent.models : m.model_arn],
        )
      },
      {
        Sid      = "ApplyGuardrail"
        Effect   = "Allow"
        Action   = "bedrock:ApplyGuardrail"
        Resource = aws_bedrock_guardrail.agent.guardrail_arn
      },
      {
        Sid      = "ReadAgentCode"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${aws_s3_bucket.artifacts.arn}/agent/*"
      },
      {
        Sid      = "DecryptAgentCode"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = var.kms_key_arn
      },
      {
        Sid      = "CreateRuntimeLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:DescribeLogStreams"]
        Resource = "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*"
      },
      {
        Sid      = "DescribeLogGroups"
        Effect   = "Allow"
        Action   = "logs:DescribeLogGroups"
        Resource = "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:*"
      },
      {
        Sid      = "WriteRuntimeLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*"
      },
      {
        Sid      = "Tracing"
        Effect   = "Allow"
        Action   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"]
        Resource = "*"
      },
      {
        Sid       = "Metrics"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "bedrock-agentcore" } }
      },
    ]
  })
}

resource "aws_bedrockagentcore_agent_runtime" "agent" {
  agent_runtime_name = local.runtime_name
  description        = "HR policy and PTO agent."
  role_arn           = aws_iam_role.runtime.arn

  agent_runtime_artifact {
    code_configuration {
      # ADOT starts the agent so Strands spans reach AgentCore observability.
      entry_point = ["opentelemetry-instrument", "main.py"]
      runtime     = "PYTHON_3_12"

      code {
        s3 {
          bucket     = aws_s3_bucket.artifacts.id
          prefix     = aws_s3_object.agent.key
          version_id = coalesce(var.agent_artifact_version_id, aws_s3_object.agent.version_id)
        }
      }
    }
  }

  authorizer_configuration {
    custom_jwt_authorizer {
      discovery_url   = local.discovery_url
      allowed_clients = [var.client_id]
    }
  }

  request_header_configuration {
    request_header_allowlist = ["Authorization"]
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  protocol_configuration {
    server_protocol = "HTTP"
  }

  environment_variables = {
    GATEWAY_URL = aws_bedrockagentcore_gateway.tools.gateway_url
    MODEL_ID    = var.model_id

    AGENT_VERSION = local.runtime_agent_version

    GUARDRAIL_ID      = aws_bedrock_guardrail.agent.guardrail_id
    GUARDRAIL_VERSION = aws_bedrock_guardrail_version.agent.version

    # Token metering and the budget check (agent/usage.py).
    TABLE_NAME                 = var.table_name
    TABLE_ARN                  = var.table_arn
    DATA_ROLE_ARN              = aws_iam_role.data_agent.arn
    PRICE_IN_MICRO_USD_PER_1K  = tostring(var.price_in_micro_usd_per_1k)
    PRICE_OUT_MICRO_USD_PER_1K = tostring(var.price_out_micro_usd_per_1k)

    # Daily token budget (tools/shared/usage.py): per-tenant map, then the default.
    DAILY_TOKEN_BUDGETS        = jsonencode(var.daily_token_budgets)
    DAILY_TOKEN_BUDGET_DEFAULT = tostring(var.daily_token_budget_default)

    # Traces carry timings, tokens, tool names and status, never message text: an empty
    # unredacted list makes Strands redact every prompt, answer, tool input and tool result,
    # and the Bedrock auto-instrumentation does not copy message content.
    OTEL_SEMCONV_STABILITY_OPT_IN                      = "gen_ai_unredacted_attributes="
    OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT = "false"
  }

  depends_on = [aws_iam_role_policy.runtime, aws_iam_role_policy.runtime_assume_data]
}
