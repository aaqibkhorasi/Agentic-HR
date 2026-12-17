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

module "agent" {
  source = "../../modules/agent"

  name_prefix = local.name_prefix
  issuer_url  = module.auth.issuer_url
  client_id   = module.auth.client_id
  model_id    = "us.amazon.nova-2-lite-v1:0"

  table_name         = module.data.table_name
  table_arn          = module.data.table_arn
  kms_key_arn        = module.data.kms_key_arn
  vector_bucket_name = module.data.vector_bucket_name
  policy_index_name  = module.data.policy_index_name
  policy_index_arn   = module.data.policy_index_arn

  # Built by make build.
  agent_zip_path          = "${path.root}/../../../dist/agent.zip"
  tools_zip_path          = "${path.root}/../../../dist/tools.zip"
  artifacts_force_destroy = true
}

module "api" {
  source = "../../modules/api"

  name_prefix    = local.name_prefix
  issuer_url     = module.auth.issuer_url
  client_id      = module.auth.client_id
  runtime_arn    = module.agent.runtime_arn
  throttle_rate  = 5
  throttle_burst = 10
}
