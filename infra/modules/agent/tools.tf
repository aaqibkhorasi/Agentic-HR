# Tool Lambdas and the gateway request interceptor, all from dist/tools.zip.
# Each function has its own role with only what that function needs. They read
# the caller's identity from headers the interceptor sets, never from the event.

locals {
  functions = {
    interceptor = {
      handler = "tools.interceptor.handler.handler"
      memory  = 256
      timeout = 5
      env     = { CLIENT_ID = var.client_id }
    }
    search_policy = {
      handler = "tools.search_policy.handler.handler"
      memory  = 512
      timeout = 15
      env = {
        VECTOR_BUCKET = var.vector_bucket_name
        POLICY_INDEX  = var.policy_index_name
        TABLE_NAME    = var.table_name
      }
    }
    get_pto_balance = {
      handler = "tools.get_pto_balance.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    submit_pto_request = {
      handler = "tools.submit_pto_request.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    cancel_pto_request = {
      handler = "tools.cancel_pto_request.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    escalate_to_hr = {
      handler = "tools.escalate_to_hr.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    get_my_requests = {
      handler = "tools.get_my_requests.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    list_pending_approvals = {
      handler = "tools.list_pending_approvals.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    decide_request = {
      handler = "tools.decide_request.handler.handler"
      memory  = 256
      timeout = 15
      env     = { TABLE_NAME = var.table_name }
    }
    get_team_calendar = {
      handler = "tools.get_team_calendar.handler.handler"
      memory  = 256
      timeout = 10
      env     = { TABLE_NAME = var.table_name }
    }
    find_candidate_dates = {
      handler = "tools.find_candidate_dates.handler.handler"
      memory  = 256
      timeout = 15
      env     = { TABLE_NAME = var.table_name }
    }
  }

  # Table actions for the request tools. A transaction needs no action of its
  # own: each item in it is checked as Put, Update, Delete or ConditionCheck.
  # Writes to a table with a customer managed key need GenerateDataKey too.
  request_tool_actions = {
    # DeleteItem spends the one-time confirmation (CONFIRM# item) in the booking transaction.
    submit_pto_request = [
      "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem",
      "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem",
    ]
    cancel_pto_request = [
      "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem",
      "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem",
    ]
    # One transaction puts the ticket, the idempotency record and the audit item and
    # spends the one-time confirmation (DeleteItem); GetItem reads the stored reply of a
    # repeated call and the confirmation.
    escalate_to_hr = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
    # Read tools also put one audit item per call.
    get_my_requests = ["dynamodb:Query", "dynamodb:PutItem"]
    # Manager tools. The queue is read through GSI1; names come from GetItem.
    list_pending_approvals = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"]
    get_team_calendar      = ["dynamodb:Query", "dynamodb:PutItem"]
    # Reads the tenant record, the caller's profile and balance (GetItem), and the team's
    # profiles and requests (Query); puts one audit item.
    find_candidate_dates = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"]
    decide_request = [
      "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem",
      "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem",
    ]
  }
  # Tools that query the pending queue need the GSI1 index ARN as well.
  tools_using_approver_index = ["list_pending_approvals", "decide_request"]
  # Table access lives in the tool's data role, not in its execution role. The
  # execution role may only assume that data role; the tool then narrows the
  # session to one tenant's keys.
  request_tool_data_permissions = {
    for name, actions in local.request_tool_actions : name => [
      {
        Sid      = "UseTable"
        Effect   = "Allow"
        Action   = actions
        Resource = concat([var.table_arn], contains(local.tools_using_approver_index, name) ? ["${var.table_arn}/index/GSI1"] : [])
      },
      {
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
  }

  # A cancel or a decision resumes the approval workflow waiting on the request.
  # states:SendTaskSuccess has no resource types in the AWS Service
  # Authorization Reference (the task token authorises the call), so "*"
  # is the only value IAM accepts. state_machine_arn only switches it on.
  request_tool_permissions = {
    for name, actions in local.request_tool_actions : name => [
      for s in [1] : {
        Sid      = "ResumeWorkflow"
        Effect   = "Allow"
        Action   = "states:SendTaskSuccess"
        Resource = "*"
      } if contains(["cancel_pto_request", "decide_request"], name) && var.state_machine_arn != ""
    ]
  }

  # Data roles for the two read tools; the request tools are above.
  read_tool_data_permissions = {
    search_policy = [
      {
        Sid      = "UseTable"
        Effect   = "Allow"
        Action   = "dynamodb:PutItem"
        Resource = var.table_arn
      },
      {
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
    get_pto_balance = [
      {
        Sid      = "UseTable"
        Effect   = "Allow"
        Action   = ["dynamodb:Query", "dynamodb:PutItem"]
        Resource = var.table_arn
      },
      {
        Sid      = "UseDataKey"
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = var.kms_key_arn
      },
    ]
  }
  # Limits a data role's table statement to the keys of the tenant on the session tag.
  tenant_tag_condition = {
    Condition = {
      Null = { "dynamodb:LeadingKeys" = "false" }
      "ForAllValues:StringLike" = {
        "dynamodb:LeadingKeys" = [
          "TENANT#$${aws:PrincipalTag/tenant_id}",
          "TENANT#$${aws:PrincipalTag/tenant_id}#*",
        ]
      }
    }
  }
  data_role_permissions = merge(local.read_tool_data_permissions, local.request_tool_data_permissions)

  # What each function may do besides writing its own logs and assuming its
  # data role. Table access is in the data roles above.
  function_permissions = {
    interceptor = []
    search_policy = [
      {
        Sid      = "QueryPolicyIndex"
        Effect   = "Allow"
        Action   = ["s3vectors:QueryVectors", "s3vectors:GetVectors"]
        Resource = var.policy_index_arn
      },
      {
        # The vector bucket is encrypted with the data key, so reading the
        # index needs Decrypt. This is not table access: the table is only
        # reachable through the tenant data role.
        Sid      = "DecryptPolicyIndex"
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = var.kms_key_arn
      },
      {
        Sid      = "EmbedQuery"
        Effect   = "Allow"
        Action   = "bedrock:InvokeModel"
        Resource = "arn:${local.partition}:bedrock:${local.region}::foundation-model/${var.embedding_model_id}"
      },
    ]
    get_pto_balance = []
  }
}

resource "aws_cloudwatch_log_group" "function" {
  for_each          = local.functions
  name              = "/aws/lambda/${var.name_prefix}-${replace(each.key, "_", "-")}"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "function" {
  for_each = local.functions
  name     = "${var.name_prefix}-${replace(each.key, "_", "-")}"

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

# One data role per tool that touches the table. Only that tool's execution role
# may assume it, and only with a tenant_id session tag (an untagged AssumeRole
# fails). The role's own table statement allows only keys that start with the
# tagged tenant, and the tool also passes a session policy with the same limit.
# A freshly created role can take a few seconds to become assumable; the next
# call tries again.
resource "aws_iam_role" "data" {
  for_each = local.data_role_permissions
  name     = "${var.name_prefix}-data-${replace(each.key, "_", "-")}"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.function[each.key].arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "data" {
  for_each = local.data_role_permissions
  name     = "least-privilege"
  role     = aws_iam_role.data[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      for s in each.value : merge(s, s.Sid == "UseTable" ? local.tenant_tag_condition : {})
    ]
  })
}

resource "aws_iam_role_policy" "function" {
  for_each = local.functions
  name     = "least-privilege"
  role     = aws_iam_role.function[each.key].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid      = "WriteOwnLogs"
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "${aws_cloudwatch_log_group.function[each.key].arn}:*"
        },
      ],
      merge(local.function_permissions, local.request_tool_permissions)[each.key],
      [for s in [1] : {
        Sid      = "AssumeDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.data[each.key].arn
      } if contains(keys(local.data_role_permissions), each.key)],
    )
  })
}

resource "aws_lambda_function" "function" {
  for_each         = local.functions
  function_name    = "${var.name_prefix}-${replace(each.key, "_", "-")}"
  role             = aws_iam_role.function[each.key].arn
  runtime          = "python3.12"
  architectures    = ["arm64"]
  handler          = each.value.handler
  filename         = var.tools_zip_path
  source_code_hash = filebase64sha256(var.tools_zip_path)
  memory_size      = each.value.memory
  timeout          = each.value.timeout

  environment {
    variables = merge(
      each.value.env,
      { AGENT_VERSION = var.agent_version },
      contains(keys(local.data_role_permissions), each.key) ? {
        DATA_ROLE_ARN = aws_iam_role.data[each.key].arn
        TABLE_ARN     = var.table_arn
      } : {},
    )
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.function[each.key].name
  }

  depends_on = [aws_iam_role_policy.function]
}
