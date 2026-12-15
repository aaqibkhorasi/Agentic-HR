locals {
  project     = "agentic-hr"
  environment = "dev"
  name_prefix = "${local.project}-${local.environment}"
}

module "auth" {
  source = "../../modules/auth"

  name_prefix         = local.name_prefix
  deletion_protection = false
  lambda_source_dir   = "${path.root}/../../../auth"
}
