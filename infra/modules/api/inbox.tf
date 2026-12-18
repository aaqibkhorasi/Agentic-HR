# Inbox API: GET /inbox and POST /inbox/{request_id}/decision, behind the same JWT
# authorizer as /chat. One Lambda that reuses the list and decide tool code, so
# role checks, idempotency and audit stay in Python. Its permissions mirror the
# decide_request tool Lambda, which already includes Query for the pending list.
# Table access is in the data role below, not in the execution role.

locals {
  inbox_name = "${var.name_prefix}-inbox-api"
}

resource "aws_cloudwatch_log_group" "inbox" {
  name              = "/aws/lambda/${local.inbox_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "inbox" {
  name = local.inbox_name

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

# The inbox reads the table only through this data role, which just the inbox
# execution role may assume, and only with a tenant_id session tag. The role's
# table statement allows only keys that start with the tagged tenant. A freshly
# created role can take a few seconds to become assumable; the next call tries
# again.
resource "aws_iam_role" "inbox_data" {
  name = "${var.name_prefix}-data-inbox-api"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.inbox.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "inbox_data" {
  name = "least-privilege"
  role = aws_iam_role.inbox_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "UseTable"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem",
          "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem",
        ]
        Resource = [var.table_arn, "${var.table_arn}/index/GSI1"]
        Condition = {
          Null = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = [
              "TENANT#$${aws:PrincipalTag/tenant_id}",
              "TENANT#$${aws:PrincipalTag/tenant_id}#*",
            ]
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

resource "aws_iam_role_policy" "inbox" {
  name = "least-privilege"
  role = aws_iam_role.inbox.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.inbox.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.inbox_data.arn
      },
      # A decision resumes the approval workflow. states:SendTaskSuccess has no
      # resource types (the task token authorises the call), so "*" is required.
      {
        Sid      = "ResumeWorkflow"
        Effect   = "Allow"
        Action   = "states:SendTaskSuccess"
        Resource = "*"
      },
    ]
  })
}

resource "aws_lambda_function" "inbox" {
  function_name    = local.inbox_name
  role             = aws_iam_role.inbox.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "tools.inbox_api.handler.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 15

  environment {
    variables = {
      TABLE_NAME    = var.table_name
      TABLE_ARN     = var.table_arn
      DATA_ROLE_ARN = aws_iam_role.inbox_data.arn
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.inbox.name
  }

  depends_on = [aws_iam_role_policy.inbox]
}

resource "aws_apigatewayv2_integration" "inbox" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.inbox.invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
  timeout_milliseconds   = 15000
}

resource "aws_lambda_permission" "inbox" {
  statement_id  = "AllowInboxApiInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.inbox.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/*"
}

resource "aws_apigatewayv2_route" "inbox_list" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "GET /inbox"
  target             = "integrations/${aws_apigatewayv2_integration.inbox.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}

resource "aws_apigatewayv2_route" "inbox_decide" {
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "POST /inbox/{request_id}/decision"
  target             = "integrations/${aws_apigatewayv2_integration.inbox.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}
