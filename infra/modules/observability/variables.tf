variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "runtime_id" {
  description = "Id of the agent runtime. Its log group, created by AgentCore, is /aws/bedrock-agentcore/runtimes/<id>-DEFAULT and must exist (it appears with the first invocation)."
  type        = string
}

variable "tool_log_groups" {
  description = "Log group name of each tool Lambda, keyed by tool name (the interceptor is not a tool). Metric filters count tool_call and tool_error lines in them."
  type        = map(string)
}

variable "api_log_groups" {
  description = "Log group of each API Lambda that catches its own errors (inbox, confirm), keyed by function. These handlers return 500 instead of failing, so the Lambda Errors metric never moves; a filter counts their error lines."
  type        = map(string)
  default     = {}
}

variable "approval_state_machine_arn" {
  description = "ARN of the approval state machine."
  type        = string
}

variable "onboarding_state_machine_arn" {
  description = "ARN of the tenant onboarding state machine."
  type        = string
}

variable "nudge_state_machine_arn" {
  description = "ARN of the nightly nudge state machine."
  type        = string
}

variable "offboard_employee_state_machine_arn" {
  description = "ARN of the operator-run employee offboarding state machine."
  type        = string
}

variable "offboard_tenant_state_machine_arn" {
  description = "ARN of the operator-run tenant offboarding state machine."
  type        = string
}

variable "reindex_state_machine_arn" {
  description = "ARN of the policy re-index state machine."
  type        = string
}

variable "price_in_micro_usd_per_1k" {
  description = "Price of 1,000 input tokens in micro-dollars, for the dashboard's cost estimate. Keep equal to the agent module's value."
  type        = number
}

variable "price_out_micro_usd_per_1k" {
  description = "Price of 1,000 output tokens in micro-dollars, for the dashboard's cost estimate."
  type        = number
}

variable "alarm_email" {
  description = "Email address subscribed to the alarm topic. Empty means no subscription (the owner confirms the subscription by mail)."
  type        = string
  default     = ""
}

variable "kms_deletion_window_days" {
  description = "Waiting period before the alarm topic key is deleted."
  type        = number
  default     = 30
}

variable "agent_log_retention_days" {
  description = "Retention of the agent runtime log group."
  type        = number
  default     = 30
}

variable "lambda_function_names" {
  description = "Names of the Lambda functions that get an Errors alarm (tools, interceptor, inbox API, confirm action)."
  type        = list(string)
  default     = []
}

variable "dlq_name" {
  description = "Name of the async dead-letter queue. An alarm fires when it holds a message."
  type        = string
}

variable "runtime_arn" {
  description = "Agent runtime ARN, whose AgentCore spans are sent to X-Ray."
  type        = string
  default     = ""
}

variable "gateway_arn" {
  description = "Gateway ARN, whose AgentCore spans (one per tool call) are sent to X-Ray."
  type        = string
  default     = ""
}

variable "trace_agentcore" {
  description = "Send the runtime's and the gateway's AgentCore spans to X-Ray."
  type        = bool
  default     = false
}

variable "enable_transaction_search" {
  description = "Turn on CloudWatch Transaction Search for the account and Region. One environment per account sets this."
  type        = bool
  default     = false
}
