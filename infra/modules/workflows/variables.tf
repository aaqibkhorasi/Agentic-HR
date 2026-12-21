variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "tools_zip_path" {
  description = "Path to dist/tools.zip (make build); the hold function runs from it."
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

variable "table_stream_arn" {
  description = "ARN of the table stream that starts the workflow."
  type        = string
}

variable "kms_key_arn" {
  description = "Data KMS key: encrypts the table, its stream and the notices topic."
  type        = string
}

variable "escalation_seconds" {
  description = "How long the manager has to decide before the request escalates (default 48 hours)."
  type        = number
  default     = 172800
}

variable "log_retention_days" {
  description = "Retention for the hold function and state machine log groups."
  type        = number
  default     = 14
}

variable "user_pool_id" {
  description = "Cognito user pool that onboarding creates tenant users in."
  type        = string
}

variable "user_pool_arn" {
  description = "ARN of the user pool."
  type        = string
}

variable "vector_bucket_name" {
  description = "S3 Vectors bucket that holds the policy index."
  type        = string
}

variable "policy_index_name" {
  description = "Name of the policy index the handbook is embedded into."
  type        = string
}

variable "policy_index_arn" {
  description = "ARN of the policy index."
  type        = string
}

variable "embedding_model_id" {
  description = "Bedrock model that embeds handbooks; must match ingest/embed.py and the search tool."
  type        = string
  default     = "amazon.titan-embed-text-v2:0"
}

variable "onboarding_force_destroy" {
  description = "Let terraform destroy the bundle bucket even when it holds bundles. Dev only."
  type        = bool
  default     = false
}

variable "model_id" {
  description = "Bedrock inference profile id of the agent model (the same one the agent uses); the briefing step asks it for a short summary."
  type        = string
}

variable "price_in_micro_usd_per_1k" {
  description = "Price of 1,000 input tokens of the agent model, in micro-dollars, for the per-tenant cost estimate."
  type        = number
  default     = 800
}

variable "price_out_micro_usd_per_1k" {
  description = "Price of 1,000 output tokens of the agent model, in micro-dollars."
  type        = number
  default     = 3200
}

variable "nudge_tenants" {
  description = "Tenants the nightly nudge job covers, passed in the schedule input. There is no tenant registry, so a new tenant is added here. Never list load-test tenants."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for t in var.nudge_tenants : can(regex("^[a-z][a-z0-9-]{1,30}$", t))])
    error_message = "Each nudge tenant id must match ^[a-z][a-z0-9-]{1,30}$."
  }
}

variable "protected_tenants" {
  description = "Tenants that tenant offboarding refuses to delete. Required, no default. An empty list makes tenant offboarding refuse every tenant."
  type        = list(string)

  validation {
    condition     = alltrue([for t in var.protected_tenants : can(regex("^[a-z][a-z0-9-]{1,30}$", t))])
    error_message = "Each protected tenant id must match ^[a-z][a-z0-9-]{1,30}$."
  }
}

variable "event_webhooks" {
  description = "Tenants that get their PTO events posted to a webhook, by tenant id. Each entry has an HTTPS url and the ARN of a Secrets Manager secret that holds the API key (the operator creates the secret; never put the key here)."
  type = map(object({
    url                = string
    api_key_secret_arn = string
  }))
  default = {}

  validation {
    condition     = alltrue([for t in keys(var.event_webhooks) : can(regex("^[a-z][a-z0-9-]{1,30}$", t))])
    error_message = "Each webhook tenant id must match ^[a-z][a-z0-9-]{1,30}$."
  }

  validation {
    condition     = alltrue([for w in values(var.event_webhooks) : startswith(w.url, "https://")])
    error_message = "Each webhook url must start with https://."
  }
}

variable "agent_version" {
  description = "Agent build id (dist/agent_version.txt, written by make build); stamped on audit records through the AGENT_VERSION environment variable."
  type        = string
  default     = "unknown"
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
