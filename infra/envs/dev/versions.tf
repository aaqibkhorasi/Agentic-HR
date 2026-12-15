terraform {
  required_version = ">= 1.11"

  # Bucket and region come from backend.hcl (see backend.hcl.example and make tf-backend).
  backend "s3" {
    key          = "envs/dev/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}
