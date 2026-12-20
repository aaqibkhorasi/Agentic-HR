# Confirm route: POST /actions/{action_id}/confirm, behind the same JWT authorizer as /chat.
# After the employee clicks Confirm, the client calls it to flip a PROPOSED action to
# CONFIRMED; the agent's write tool then consumes it. The model has no tool that reaches
# this route. Table access is in the data role below, not in the execution role, and the
# data role can only update and read its confirmation item and put audit records.

locals {
  confirm_name = "${var.name_prefix}-confirm-action"
}

resource "aws_cloudwatch_log_group" "confirm" {
  name              = "/aws/lambda/${local.confirm_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "confirm" {
  name = local.confirm_name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "lambda.amazonaws.com" }
        Action    = "sts:AssumeRole"
      },
    ]
  })
}

# Only the confirm execution role may assume this role, and only with a tenant_id
# session tag; its table statement allows only keys that start with the tagged tenant.
resource "aws_iam_role" "confirm_data" {
  name = "${var.name_prefix}-data-confirm"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.confirm.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "confirm_data" {
  name = "least-privilege"
  role = aws_iam_role.confirm_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # Confirm flips the caller's own confirmation item (key TENANT#<t>) and reads it back
      # for the reply. The transaction checks UpdateItem and PutItem per item.
      {
        Sid      = "ConfirmItem"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
        Resource = [var.table_arn]
        Condition = {
          Null = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}"]
          }
        }
      },
      # The audit record (key TENANT#<t>#AUDIT#<date>) is the only thing it may put.
      {
        Sid      = "PutAudit"
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem"]
        Resource = [var.table_arn]
        Condition = {
          Null = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}#AUDIT#*"]
          }
        }
      },
      {
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
  })
}

resource "aws_iam_role_policy" "confirm" {
  name = "least-privilege"
  role = aws_iam_role.confirm.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.confirm.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.confirm_data.arn
      },
    ]
  })
}

resource "aws_lambda_function" "confirm" {
  function_name    = local.confirm_name
  role             = aws_iam_role.confirm.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "tools.confirm_action.handler.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 15

  environment {
    variables = {
      TABLE_NAME    = var.table_name
      TABLE_ARN     = var.table_arn
      DATA_ROLE_ARN = aws_iam_role.confirm_data.arn
      AGENT_VERSION = var.agent_version
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.confirm.name
  }

  depends_on = [aws_iam_role_policy.confirm]
}

resource "aws_apigatewayv2_integration" "confirm" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.confirm.invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
  timeout_milliseconds   = 15000
}

resource "aws_lambda_permission" "confirm" {
  statement_id  = "AllowConfirmActionInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.confirm.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/POST/actions/*/confirm"
}

resource "aws_apigatewayv2_route" "confirm" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /actions/{action_id}/confirm"
  target             = "integrations/${aws_apigatewayv2_integration.confirm.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}
