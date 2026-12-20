# HR admin API: employees and balances, balance adjustments, the HR ticket queue,
# per-session traces and the handbook upload, behind the same JWT authorizer as /chat.
# One Lambda; every route refuses unless the verified role is hr, in Python. Table access
# is in the data role below, not in the execution role. The execution role may also put
# one handbook file per tenant in the bundle bucket and start and list executions of the
# re-index machine.

data "aws_partition" "current" {}

locals {
  admin_name = "${var.name_prefix}-admin-api"

  admin_routes = {
    employees     = "GET /admin/employees"
    adjust        = "POST /admin/balances/{employee_id}/adjust"
    tickets       = "GET /admin/tickets"
    sessions      = "GET /admin/sessions"
    session       = "GET /admin/sessions/{session_id}"
    policy_upload = "POST /admin/policy"
    policy_status = "GET /admin/policy"
  }
}

resource "aws_cloudwatch_log_group" "admin" {
  name              = "/aws/lambda/${local.admin_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "admin" {
  name = local.admin_name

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

# The admin API reads and writes the table only through this data role, which just the
# admin execution role may assume, and only with a tenant_id session tag. The table
# statement allows only keys that start with the tagged tenant, on the table and GSI1
# (the HR ticket queue, TENANT#<t>#HRQUEUE). A transaction is authorised by the item
# actions it contains (Put, Update, ConditionCheck), so there is no TransactWriteItems
# action to list. The handler also narrows each session with a LeadingKeys policy.
resource "aws_iam_role" "admin_data" {
  name = "${var.name_prefix}-data-admin-api"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.admin.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "admin_data" {
  name = "least-privilege"
  role = aws_iam_role.admin_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "UseTable"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem",
          "dynamodb:ConditionCheckItem",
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

resource "aws_iam_role_policy" "admin" {
  name = "least-privilege"
  role = aws_iam_role.admin.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.admin.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.admin_data.arn
      },
      {
        # The code builds the key from the validated tenant id, so a caller can only write
        # its own tenant's file. IAM limits the path to the one file name under tenants/;
        # it does not tie the tenant folder to the caller.
        Sid      = "PutHandbook"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "arn:${data.aws_partition.current.partition}:s3:::${var.bundle_bucket_name}/tenants/*/handbook.md"
      },
      {
        # One CMK encrypts the table and the bundle bucket.
        Sid      = "UseBundleKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
      {
        Sid      = "StartAndListReindex"
        Effect   = "Allow"
        Action   = ["states:StartExecution", "states:ListExecutions"]
        Resource = var.reindex_state_machine_arn
      },
    ]
  })
}

resource "aws_lambda_function" "admin" {
  function_name    = local.admin_name
  role             = aws_iam_role.admin.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "tools.admin_api.handler.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 15

  environment {
    variables = {
      TABLE_NAME          = var.table_name
      TABLE_ARN           = var.table_arn
      DATA_ROLE_ARN       = aws_iam_role.admin_data.arn
      AGENT_VERSION       = var.agent_version
      BUNDLE_BUCKET       = var.bundle_bucket_name
      REINDEX_MACHINE_ARN = var.reindex_state_machine_arn
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.admin.name
  }

  depends_on = [aws_iam_role_policy.admin]
}

resource "aws_apigatewayv2_integration" "admin" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.admin.invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
  timeout_milliseconds   = 15000
}

resource "aws_lambda_permission" "admin" {
  statement_id  = "AllowAdminApiInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.admin.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/*"
}

resource "aws_apigatewayv2_route" "admin" {
  for_each           = local.admin_routes
  api_id             = aws_apigatewayv2_api.this.id
  route_key          = each.value
  target             = "integrations/${aws_apigatewayv2_integration.admin.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}
