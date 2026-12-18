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

variable "lambda_source_dir" {
  description = "Directory that holds pre_token.py, the pre token generation handler (the repo's auth/ package)."
  type        = string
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
  description = "OAuth callback URLs for the web client. The hosted sign-in page redirects here with the code. Leave empty to keep hosted OAuth switched off."
  type        = list(string)
  default     = []
}

variable "logout_urls" {
  description = "URLs the hosted sign-in page may send users to after sign-out."
  type        = list(string)
  default     = []
}
