variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "deletion_protection" {
  description = "Block deletion of the table. Turn on in prod."
  type        = bool
  default     = false
}

variable "kms_deletion_window_days" {
  description = "Days before a scheduled KMS key deletion takes effect."
  type        = number
  default     = 30

  validation {
    condition     = var.kms_deletion_window_days >= 7 && var.kms_deletion_window_days <= 30
    error_message = "kms_deletion_window_days must be between 7 and 30."
  }
}

variable "vectors_force_destroy" {
  description = "Let terraform destroy the vector bucket even when it holds vectors. Dev only."
  type        = bool
  default     = false
}
