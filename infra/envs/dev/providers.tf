# Region and account come from the developer's AWS profile.
provider "aws" {
  default_tags {
    tags = {
      Project     = local.project
      Environment = local.environment
      ManagedBy   = "terraform"
    }
  }
}
