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
  description = "Browser origins allowed to call the API. Empty means no CORS (no web UI yet)."
  type        = list(string)
  default     = []
}
