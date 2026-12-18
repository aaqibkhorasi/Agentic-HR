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
