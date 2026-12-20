variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "issuer_url" {
  description = "Cognito user pool issuer URL the JWT authorizer trusts."
  type        = string
}

variable "client_id" {
  description = "Cognito app client id; the only audience the JWT authorizer accepts."
  type        = string
}

variable "runtime_arn" {
  description = "AgentCore Runtime ARN that POST /chat forwards to."
  type        = string
}

variable "throttle_rate" {
  description = "Steady-state requests per second for the whole stage."
  type        = number
  default     = 5
}

variable "throttle_burst" {
  description = "Burst requests for the whole stage."
  type        = number
  default     = 10
}

variable "log_retention_days" {
  description = "Retention for the access log group."
  type        = number
  default     = 14
}

variable "cors_allow_origins" {
  description = "Browser origins allowed to call the API. Empty means no CORS."
  type        = list(string)
  default     = []
}

variable "table_name" {
  description = "Application DynamoDB table the inbox Lambda reads and writes."
  type        = string
}

variable "table_arn" {
  description = "ARN of the application table."
  type        = string
}

variable "kms_key_arn" {
  description = "KMS key that encrypts the table."
  type        = string
}

variable "tools_zip_path" {
  description = "Path to dist/tools.zip (built by make build); the inbox handler is in it."
  type        = string
}

variable "bundle_bucket_name" {
  description = "Onboarding bundle bucket; the admin API puts tenants/<tenant>/handbook.md there."
  type        = string
}

variable "reindex_state_machine_arn" {
  description = "ARN of the policy re-index state machine the admin API starts and lists."
  type        = string
}

variable "agent_version" {
  description = "Agent build id (dist/agent_version.txt, written by make build); stamped on audit records through the AGENT_VERSION environment variable."
  type        = string
  default     = "unknown"
}
