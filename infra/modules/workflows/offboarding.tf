# Operator-run offboarding: two Standard state machines, each one Lambda task, started
# only by an operator (make offboard-employee, make offboard-tenant). No schedule, no
# API route, no agent tool. Each machine fails when the report is not verified or the
# request was refused, so the ExecutionsFailed alarm fires.
#
# Employee deletion runs through a tenant data role (LeadingKeys, no Scan). Tenant
# offboarding needs one Scan, which LeadingKeys cannot scope, so it has its own
# operator-only role that neither the agent nor the API can reach.

locals {
  offboard_employee_name = "${var.name_prefix}-offboard-employee"
  offboard_tenant_name   = "${var.name_prefix}-offboard-tenant"
  offboard_machines = {
    employee = { name = "${var.name_prefix}-offboard-employee", function_arn = aws_lambda_function.offboard_employee.arn }
    tenant   = { name = "${var.name_prefix}-offboard-tenant", function_arn = aws_lambda_function.offboard_tenant.arn }
  }

  offboard_log_actions = ["logs:CreateLogStream", "logs:PutLogEvents"]
}

# ---- employee deletion ----------------------------------------------------

resource "aws_cloudwatch_log_group" "offboard_employee" {
  name              = "/aws/lambda/${local.offboard_employee_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "offboard_employee" {
  name               = local.offboard_employee_name
  assume_role_policy = local.allow_assume["lambda"]
}

resource "aws_iam_role" "offboard_employee_data" {
  name = "${var.name_prefix}-data-offboard-employee"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.offboard_employee.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

# BatchWriteItem is what the SDK batch writer calls for the deletes. No Scan: the code
# reads with Query and GetItem only.
resource "aws_iam_role_policy" "offboard_employee_data" {
  name = "least-privilege"
  role = aws_iam_role.offboard_employee_data.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadAndEditTenantData"
        Effect = "Allow"
        Action = [
          "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem",
          "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
        ]
        Resource = var.table_arn
        Condition = {
          Null                      = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"] }
        }
      },
      {
        Sid      = "QueryApproverQueue"
        Effect   = "Allow"
        Action   = "dynamodb:Query"
        Resource = "${var.table_arn}/index/GSI1"
        Condition = {
          Null                      = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}", "TENANT#$${aws:PrincipalTag/tenant_id}#*"] }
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

resource "aws_iam_role_policy" "offboard_employee" {
  name = "least-privilege"
  role = aws_iam_role.offboard_employee.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = local.offboard_log_actions
        Resource = "${aws_cloudwatch_log_group.offboard_employee.arn}:*"
      },
      {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.offboard_employee_data.arn
      },
      {
        # The bundle's employees.json is rewritten without the person and its older versions
        # are deleted. IAM cannot scope a key to the tenant tag here: the code builds the key
        # from the validated tenant id, and the path is limited to one file name.
        Sid      = "ListBundleVersions"
        Effect   = "Allow"
        Action   = "s3:ListBucketVersions"
        Resource = aws_s3_bucket.onboarding.arn
        Condition = {
          StringLike = { "s3:prefix" = ["tenants/*"] }
        }
      },
      {
        Sid      = "ChangeBundleEmployees"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:DeleteObjectVersion"]
        Resource = "${aws_s3_bucket.onboarding.arn}/tenants/*/employees.json"
      },
      {
        # One CMK encrypts the table and the bundle bucket.
        Sid      = "UseBundleKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
      {
        Sid    = "ManageEmployeeUser"
        Effect = "Allow"
        Action = [
          "cognito-idp:AdminGetUser", "cognito-idp:ListUsersInGroup",
          "cognito-idp:AdminDisableUser", "cognito-idp:AdminUserGlobalSignOut",
          "cognito-idp:AdminDeleteUser",
        ]
        Resource = var.user_pool_arn
      },
    ]
  })
}

resource "aws_lambda_function" "offboard_employee" {
  function_name    = local.offboard_employee_name
  role             = aws_iam_role.offboard_employee.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.offboarding.employee.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 256
  timeout          = 900

  environment {
    variables = {
      TABLE_NAME    = var.table_name
      TABLE_ARN     = var.table_arn
      DATA_ROLE_ARN = aws_iam_role.offboard_employee_data.arn
      AGENT_VERSION = var.agent_version
      USER_POOL_ID  = var.user_pool_id
      BUNDLE_BUCKET = aws_s3_bucket.onboarding.id
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.offboard_employee.name
  }

  depends_on = [aws_iam_role_policy.offboard_employee]
}

# ---- tenant offboarding ---------------------------------------------------

resource "aws_cloudwatch_log_group" "offboard_tenant" {
  name              = "/aws/lambda/${local.offboard_tenant_name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "offboard_tenant" {
  name               = local.offboard_tenant_name
  assume_role_policy = local.allow_assume["lambda"]
}

# Scan is on the table only (not its indexes) and is the only Scan in the system.
resource "aws_iam_role_policy" "offboard_tenant" {
  name = "least-privilege"
  role = aws_iam_role.offboard_tenant.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = local.offboard_log_actions
        Resource = "${aws_cloudwatch_log_group.offboard_tenant.arn}:*"
      },
      {
        Sid      = "ScanAndDeleteTenantItems"
        Effect   = "Allow"
        Action   = ["dynamodb:Scan", "dynamodb:BatchWriteItem"]
        Resource = var.table_arn
      },
      {
        Sid    = "RemoveTenantUsersAndGroup"
        Effect = "Allow"
        Action = [
          "cognito-idp:ListUsers", "cognito-idp:ListUsersInGroup", "cognito-idp:GetGroup",
          "cognito-idp:DeleteGroup", "cognito-idp:AdminDisableUser",
          "cognito-idp:AdminUserGlobalSignOut", "cognito-idp:AdminDeleteUser",
        ]
        Resource = var.user_pool_arn
      },
      {
        Sid      = "ListBundleBucket"
        Effect   = "Allow"
        Action   = "s3:ListBucketVersions"
        Resource = aws_s3_bucket.onboarding.arn
        Condition = {
          StringLike = { "s3:prefix" = ["tenants/*"] }
        }
      },
      {
        Sid    = "DeleteTenantBundles"
        Effect = "Allow"
        # Every delete names a version id, so DeleteObject is not needed.
        Action   = "s3:DeleteObjectVersion"
        Resource = "${aws_s3_bucket.onboarding.arn}/tenants/*"
      },
      {
        Sid      = "WriteReports"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = "${aws_s3_bucket.onboarding.arn}/offboarding-reports/*"
      },
      {
        Sid      = "RemovePolicyVectors"
        Effect   = "Allow"
        Action   = ["s3vectors:GetVectors", "s3vectors:DeleteVectors"]
        Resource = var.policy_index_arn
      },
      {
        # One CMK encrypts the table and the bundle bucket.
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
  })
}

resource "aws_lambda_function" "offboard_tenant" {
  function_name    = local.offboard_tenant_name
  role             = aws_iam_role.offboard_tenant.arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = "workflows.offboarding.tenant.handler"
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = 512
  timeout          = 900

  environment {
    variables = {
      TABLE_NAME        = var.table_name
      USER_POOL_ID      = var.user_pool_id
      BUNDLE_BUCKET     = aws_s3_bucket.onboarding.id
      VECTOR_BUCKET     = var.vector_bucket_name
      POLICY_INDEX      = var.policy_index_name
      PROTECTED_TENANTS = join(",", var.protected_tenants)
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.offboard_tenant.name
  }

  depends_on = [aws_iam_role_policy.offboard_tenant]
}

# ---- state machines -------------------------------------------------------

resource "aws_cloudwatch_log_group" "offboard_machine" {
  for_each          = local.offboard_machines
  name              = "/aws/vendedlogs/states/${each.value.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "offboard_machine" {
  for_each           = local.offboard_machines
  name               = "${each.value.name}-machine"
  assume_role_policy = local.allow_assume["states"]
}

resource "aws_iam_role_policy" "offboard_machine" {
  for_each = local.offboard_machines
  name     = "least-privilege"
  role     = aws_iam_role.offboard_machine[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeFunction"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = each.value.function_arn
      },
      {
        # The log delivery APIs and X-Ray do not support resource-level
        # permissions, so these two statements need "*".
        Sid    = "DeliverLogs"
        Effect = "Allow"
        Action = [
          "logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery",
          "logs:DeleteLogDelivery", "logs:ListLogDeliveries", "logs:PutResourcePolicy",
          "logs:DescribeResourcePolicies", "logs:DescribeLogGroups",
        ]
        Resource = "*"
      },
      {
        Sid      = "Trace"
        Effect   = "Allow"
        Action   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"]
        Resource = "*"
      },
    ]
  })
}

resource "aws_sfn_state_machine" "offboard_employee" {
  name     = local.offboard_employee_name
  role_arn = aws_iam_role.offboard_machine["employee"].arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/../../../workflows/offboarding/employee.asl.json", {
    function_arn = aws_lambda_function.offboard_employee.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.offboard_machine["employee"].arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.offboard_machine]
}

resource "aws_sfn_state_machine" "offboard_tenant" {
  name     = local.offboard_tenant_name
  role_arn = aws_iam_role.offboard_machine["tenant"].arn
  type     = "STANDARD"

  definition = templatefile("${path.module}/../../../workflows/offboarding/tenant.asl.json", {
    function_arn = aws_lambda_function.offboard_tenant.arn
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.offboard_machine["tenant"].arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.offboard_machine]
}
