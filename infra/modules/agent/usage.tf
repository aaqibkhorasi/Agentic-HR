# The agent's own data role: token metering and the daily budget check.
#
# Like the tools, the agent has no table access in its runtime role. It assumes this
# role per tenant, with a tenant_id session tag and a session policy limited to that
# tenant's keys. The role may read the tenant's Usage items and the daily_tokens
# attribute of the budget item, and update Usage items only: UpdateItem is limited to the TENANT#<t>#USAGE#*
# partition keys, so it cannot change the tenant's other records.

resource "aws_iam_role" "data_agent" {
  name = "${var.name_prefix}-data-agent"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.runtime.arn }
        Action    = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringLike                  = { "aws:RequestTag/tenant_id" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["tenant_id"] }
        }
      },
    ]
  })
}

resource "aws_iam_role_policy" "data_agent" {
  name = "least-privilege"
  role = aws_iam_role.data_agent.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadUsage"
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = var.table_arn
        Condition = {
          Null = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}#USAGE#*"]
          }
        }
      },
      {
        # The budget lives in the tenant's own partition, next to employee profiles, so the
        # read is limited to the one attribute it needs (the call sends ProjectionExpression).
        # dynamodb:Select is not used: GetItem has no Select parameter.
        Sid      = "ReadBudget"
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = var.table_arn
        Condition = {
          Null = { "dynamodb:LeadingKeys" = "false", "dynamodb:Attributes" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}"]
          }
          "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["PK", "SK", "daily_tokens"] }
        }
      },
      {
        Sid      = "MeterUsage"
        Effect   = "Allow"
        Action   = "dynamodb:UpdateItem"
        Resource = var.table_arn
        Condition = {
          Null = { "dynamodb:LeadingKeys" = "false" }
          "ForAllValues:StringLike" = {
            "dynamodb:LeadingKeys" = ["TENANT#$${aws:PrincipalTag/tenant_id}#USAGE#*"]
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

# The only table-related permission of the runtime role.
resource "aws_iam_role_policy" "runtime_assume_data" {
  name = "assume-data-role"
  role = aws_iam_role.runtime.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "AssumeAgentDataRole"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = aws_iam_role.data_agent.arn
      },
    ]
  })
}
