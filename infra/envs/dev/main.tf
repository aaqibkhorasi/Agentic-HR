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

module "data" {
  source = "../../modules/data"

  name_prefix              = local.name_prefix
  deletion_protection      = false
  kms_deletion_window_days = 7
  vectors_force_destroy    = true
}
