variable "price_in_micro_usd_per_1k" {
  description = "Price of 1,000 input tokens of the agent model in micro-dollars (Nova Pro on-demand), for the per-tenant cost estimate."
  type        = number
  default     = 800
}

variable "price_out_micro_usd_per_1k" {
  description = "Price of 1,000 output tokens of the agent model in micro-dollars (Nova Pro on-demand)."
  type        = number
  default     = 3200
}

variable "alarm_email" {
  description = "Email address for the alarm topic. Empty means no subscription."
  type        = string
  default     = ""
}

variable "event_webhooks" {
  description = "Tenants that get their PTO events posted to a webhook: tenant id to an HTTPS url and the ARN of the Secrets Manager secret holding the API key. Set it in a gitignored tfvars file; never put a key here."
  type = map(object({
    url                = string
    api_key_secret_arn = string
  }))
  default = {}
}

variable "agent_artifact_version_id" {
  description = "S3 version id of an earlier agent zip to run (rollback). Null runs the zip uploaded by this apply. Set by make rollback-agent in rollback.auto.tfvars (gitignored); the pin stays until make rollback-agent VERSION=latest."
  type        = string
  default     = null
}
