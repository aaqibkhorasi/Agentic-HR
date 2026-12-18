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
