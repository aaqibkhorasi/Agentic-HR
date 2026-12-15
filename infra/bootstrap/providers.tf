# Region and account come from the developer's AWS profile.
provider "aws" {
  default_tags {
    tags = {
      Project   = "agentic-hr"
      Component = "terraform-state"
      ManagedBy = "terraform"
    }
  }
}
