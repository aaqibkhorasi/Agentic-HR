variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "deletion_protection" {
  description = "Block deletion of the user pool. Turn on in prod."
  type        = bool
  default     = false
}

variable "user_pool_tier" {
  description = "Cognito feature plan. ESSENTIALS is needed for access token customization."
  type        = string
  default     = "ESSENTIALS"

  validation {
    condition     = contains(["LITE", "ESSENTIALS", "PLUS"], var.user_pool_tier)
    error_message = "user_pool_tier must be LITE, ESSENTIALS or PLUS."
  }
}

variable "pre_token_generation_lambda_arn" {
  description = "Optional Lambda that copies identity claims into the access token. The caller grants Cognito permission to invoke it."
  type        = string
  default     = null
}

variable "access_token_validity_minutes" {
  description = "Lifetime of access and ID tokens, in minutes."
  type        = number
  default     = 60

  validation {
    condition     = var.access_token_validity_minutes >= 5 && var.access_token_validity_minutes <= 1440
    error_message = "Token validity must be between 5 and 1440 minutes."
  }
}

variable "refresh_token_validity_days" {
  description = "Lifetime of refresh tokens, in days."
  type        = number
  default     = 30

  validation {
    condition     = var.refresh_token_validity_days >= 1 && var.refresh_token_validity_days <= 3650
    error_message = "Refresh token validity must be between 1 and 3650 days."
  }
}

variable "callback_urls" {
  description = "OAuth callback URLs for the web client. Empty until a hosted sign-in page is added."
  type        = list(string)
  default     = []
}
