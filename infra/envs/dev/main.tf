locals {
  project     = "agentic-hr"
  environment = "dev"
  name_prefix = "${local.project}-${local.environment}"
  # The agent model; the approval briefing step uses it too.
  model_id = "us.amazon.nova-pro-v1:0"
  # Written by make build (scripts/agent_version.py); stamped on audit records.
  agent_version = trimspace(file("${path.root}/../../../dist/agent_version.txt"))
}

# The site has no dependency on auth or api (its CSP uses regional wildcards), so
# auth can take the CloudFront address for its callback and logout URLs.
module "web" {
  source = "../../modules/web"

  name_prefix   = local.name_prefix
  site_dir      = "${path.root}/../../../web"
  force_destroy = true
}

module "auth" {
  source = "../../modules/auth"

  name_prefix         = local.name_prefix
  deletion_protection = false
  lambda_source_dir   = "${path.root}/../../../auth"
  callback_urls       = ["${module.web.site_url}/index.html", "http://localhost:8000/index.html"]
  logout_urls         = ["${module.web.site_url}/index.html", "http://localhost:8000/index.html"]
}

module "data" {
  source = "../../modules/data"

  name_prefix              = local.name_prefix
  deletion_protection      = false
  kms_deletion_window_days = 7
  vectors_force_destroy    = true
}

module "workflows" {
  source = "../../modules/workflows"

  name_prefix      = local.name_prefix
  table_name       = module.data.table_name
  table_arn        = module.data.table_arn
  table_stream_arn = module.data.table_stream_arn
  kms_key_arn      = module.data.kms_key_arn

  # The briefing step uses the agent's model and the same token prices.
  model_id                   = local.model_id
  price_in_micro_usd_per_1k  = var.price_in_micro_usd_per_1k
  price_out_micro_usd_per_1k = var.price_out_micro_usd_per_1k

  daily_token_budgets        = var.daily_token_budgets
  daily_token_budget_default = var.daily_token_budget_default

  # Tenants the nightly nudge job covers. Load-test tenants are never listed.
  nudge_tenants = ["acme", "globex"]

  # Tenant offboarding refuses these tenants.
  protected_tenants = ["acme", "globex"]
  event_webhooks    = var.event_webhooks

  user_pool_id             = module.auth.user_pool_id
  user_pool_arn            = module.auth.user_pool_arn
  vector_bucket_name       = module.data.vector_bucket_name
  policy_index_name        = module.data.policy_index_name
  policy_index_arn         = module.data.policy_index_arn
  onboarding_force_destroy = true

  # Built by make build.
  tools_zip_path = "${path.root}/../../../dist/tools.zip"
  agent_version  = local.agent_version
}

module "agent" {
  source = "../../modules/agent"

  name_prefix = local.name_prefix
  issuer_url  = module.auth.issuer_url
  client_id   = module.auth.client_id
  model_id    = local.model_id

  table_name         = module.data.table_name
  table_arn          = module.data.table_arn
  kms_key_arn        = module.data.kms_key_arn
  vector_bucket_name = module.data.vector_bucket_name
  policy_index_name  = module.data.policy_index_name
  policy_index_arn   = module.data.policy_index_arn
  state_machine_arn  = module.workflows.state_machine_arn

  price_in_micro_usd_per_1k  = var.price_in_micro_usd_per_1k
  price_out_micro_usd_per_1k = var.price_out_micro_usd_per_1k

  daily_token_budgets        = var.daily_token_budgets
  daily_token_budget_default = var.daily_token_budget_default

  # Built by make build.
  agent_zip_path          = "${path.root}/../../../dist/agent.zip"
  tools_zip_path          = "${path.root}/../../../dist/tools.zip"
  artifacts_force_destroy = true

  agent_version             = local.agent_version
  agent_artifact_version_id = var.agent_artifact_version_id
}

module "api" {
  source = "../../modules/api"

  name_prefix    = local.name_prefix
  issuer_url     = module.auth.issuer_url
  client_id      = module.auth.client_id
  runtime_arn    = module.agent.runtime_arn
  throttle_rate  = 5
  throttle_burst = 10

  cors_allow_origins = [module.web.site_url, "http://localhost:8000"]
  table_name         = module.data.table_name
  table_arn          = module.data.table_arn
  kms_key_arn        = module.data.kms_key_arn

  bundle_bucket_name        = module.workflows.onboarding_bucket_name
  reindex_state_machine_arn = module.workflows.reindex_policy_state_machine_arn

  # Built by make build.
  tools_zip_path = "${path.root}/../../../dist/tools.zip"
  agent_version  = local.agent_version
}

module "observability" {
  source = "../../modules/observability"

  name_prefix                  = local.name_prefix
  runtime_id                   = module.agent.runtime_id
  runtime_arn                  = module.agent.runtime_arn
  gateway_arn                  = module.agent.gateway_arn
  trace_agentcore              = true
  enable_transaction_search    = true
  tool_log_groups              = module.agent.tool_log_groups
  api_log_groups               = module.api.api_log_groups
  approval_state_machine_arn   = module.workflows.state_machine_arn
  onboarding_state_machine_arn = module.workflows.onboarding_state_machine_arn
  nudge_state_machine_arn      = module.workflows.nudge_state_machine_arn
  dlq_name                     = module.workflows.async_dlq_name

  offboard_employee_state_machine_arn = module.workflows.offboard_employee_state_machine_arn
  offboard_tenant_state_machine_arn   = module.workflows.offboard_tenant_state_machine_arn
  reindex_state_machine_arn           = module.workflows.reindex_policy_state_machine_arn
  price_in_micro_usd_per_1k           = var.price_in_micro_usd_per_1k
  price_out_micro_usd_per_1k          = var.price_out_micro_usd_per_1k
  alarm_email                         = var.alarm_email
  lambda_function_names = concat(
    values(module.agent.function_names),
    [
      module.api.inbox_function_name,
      module.api.admin_function_name,
      module.api.confirm_function_name,
      module.auth.pre_token_function_name,
      module.workflows.hold_function_name,
      module.workflows.brief_function_name,
      module.workflows.nudge_function_name,
      module.workflows.onboarding_steps_function_name,
      module.workflows.offboard_employee_function_name,
      module.workflows.offboard_tenant_function_name,
      module.workflows.reindex_policy_function_name,
      module.workflows.event_publisher_function_name,
      module.workflows.calendar_function_name,
    ],
  )
  kms_deletion_window_days = 7
}

# Settings the web app reads at start-up. Written here, not in the web module,
# because it needs the outputs of auth and api, and auth needs the site URL.
resource "aws_s3_object" "config" {
  bucket        = module.web.bucket_name
  key           = "config.json"
  content_type  = "application/json"
  cache_control = "no-store"
  content = jsonencode({
    api_url        = module.api.api_endpoint
    cognito_domain = module.auth.domain
    client_id      = module.auth.client_id
    redirect_uri   = "${module.web.site_url}/index.html"
    logout_uri     = "${module.web.site_url}/index.html"
  })
}
