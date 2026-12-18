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
