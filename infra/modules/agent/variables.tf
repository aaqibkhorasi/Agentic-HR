variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "issuer_url" {
  description = "Cognito token issuer URL; the JWT authorizers read its OpenID discovery document."
  type        = string
}

variable "client_id" {
  description = "Cognito app client id. Only its access tokens may call the runtime and the gateway."
  type        = string
}

variable "model_id" {
  description = "Bedrock inference profile id for the agent model, for example us.amazon.nova-2-lite-v1:0."
  type        = string
}

variable "table_name" {
  description = "Application DynamoDB table."
  type        = string
}

variable "table_arn" {
  description = "ARN of the application table."
  type        = string
}

variable "kms_key_arn" {
  description = "Data KMS key: encrypts the table, the vectors and the deployment artifacts."
  type        = string
}

variable "vector_bucket_name" {
  description = "Vector bucket holding the policy index."
  type        = string
}

variable "policy_index_name" {
  description = "Shared policy index."
  type        = string
}

variable "policy_index_arn" {
  description = "ARN of the shared policy index."
  type        = string
}

variable "embedding_model_id" {
  description = "Bedrock model that embeds search queries; must match the model used at ingest."
  type        = string
  default     = "amazon.titan-embed-text-v2:0"
}

variable "agent_zip_path" {
  description = "Path to dist/agent.zip (make build)."
  type        = string
}

variable "tools_zip_path" {
  description = "Path to dist/tools.zip (make build)."
  type        = string
}

variable "artifacts_force_destroy" {
  description = "Allow destroying the artifact bucket while it still holds versions. True only in dev."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  description = "Retention for the tool and interceptor Lambda log groups."
  type        = number
  default     = 14
}

variable "state_machine_arn" {
  description = "ARN of the approval state machine. When set, the cancel tool may resume its waiting executions (states:SendTaskSuccess); empty means no permission."
  type        = string
  default     = ""
}

variable "price_in_micro_usd_per_1k" {
  description = "Price of 1,000 input tokens of the agent model, in micro-dollars (1 USD = 1,000,000). Used for the per-tenant cost estimate."
  type        = number
  default     = 800
}

variable "price_out_micro_usd_per_1k" {
  description = "Price of 1,000 output tokens of the agent model, in micro-dollars."
  type        = number
  default     = 3200
}

variable "agent_version" {
  description = "Agent build id (dist/agent_version.txt, written by make build); stamped on audit records through the AGENT_VERSION environment variable."
  type        = string
  default     = "unknown"
}

variable "agent_artifact_version_id" {
  description = "S3 version id of an earlier agent zip to run (rollback). Null runs the zip uploaded by this apply. Tool Lambdas are not rolled back by this."
  type        = string
  default     = null

  validation {
    condition     = var.agent_artifact_version_id == null || try(length(var.agent_artifact_version_id) > 0, false)
    error_message = "agent_artifact_version_id must be null or a non-empty S3 version id."
  }
}

variable "daily_token_budgets" {
  description = "Daily token budget per tenant: tenant id to tokens a day (positive whole numbers). Overrides the tenant's budget item. Set in the environment, not here."
  type        = map(number)
  default     = {}

  validation {
    condition     = alltrue([for v in values(var.daily_token_budgets) : v > 0 && v == floor(v)])
    error_message = "Each daily token budget must be a positive whole number."
  }
}

variable "daily_token_budget_default" {
  description = "Daily token budget for a tenant with no entry in daily_token_budgets and no budget item."
  type        = number
  default     = 200000

  validation {
    condition     = var.daily_token_budget_default > 0 && var.daily_token_budget_default == floor(var.daily_token_budget_default)
    error_message = "daily_token_budget_default must be a positive whole number."
  }
}
