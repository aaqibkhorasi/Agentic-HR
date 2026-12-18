variable "name_prefix" {
  description = "Prefix for resource names, for example agentic-hr-dev."
  type        = string
}

variable "site_dir" {
  description = "Directory with the web files to upload (the repo's web/). config.example.json is skipped."
  type        = string
}

variable "force_destroy" {
  description = "Allow destroying the bucket while it still holds objects. Dev only."
  type        = bool
  default     = false
}
