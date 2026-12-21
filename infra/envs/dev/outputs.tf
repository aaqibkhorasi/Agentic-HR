output "user_pool_id" {
  description = "Cognito user pool id."
  value       = module.auth.user_pool_id
}

output "user_pool_client_id" {
  description = "Web app client id."
  value       = module.auth.client_id
}

output "issuer_url" {
  description = "Token issuer URL for JWT authorizers."
  value       = module.auth.issuer_url
}

output "jwks_url" {
  description = "JSON Web Key Set URL for verifying tokens."
  value       = module.auth.jwks_url
}

output "table_name" {
  description = "Application DynamoDB table."
  value       = module.data.table_name
}

output "table_arn" {
  description = "ARN of the application table."
  value       = module.data.table_arn
}

output "vector_bucket_name" {
  description = "Vector bucket for policy chunks."
  value       = module.data.vector_bucket_name
}

output "policy_index_name" {
  description = "Shared policy index."
  value       = module.data.policy_index_name
}

output "runtime_arn" {
  description = "Agent runtime; call it with a Cognito access token (make chat)."
  value       = module.agent.runtime_arn
}

output "gateway_url" {
  description = "MCP endpoint of the tools gateway."
  value       = module.agent.gateway_url
}

output "guardrail_id" {
  description = "Id of the agent guardrail (make eval LOCAL=1 applies it)."
  value       = module.agent.guardrail_id
}

output "guardrail_version" {
  description = "Numbered guardrail version the agent applies."
  value       = module.agent.guardrail_version
}

output "model_id" {
  description = "Inference profile the agent runs on (labels eval results)."
  value       = module.agent.model_id
}

output "api_url" {
  description = "Chat endpoint (POST /chat with a Cognito access token)."
  value       = module.api.api_url
}

output "api_access_log_group" {
  description = "CloudWatch log group with the API access logs."
  value       = module.api.access_log_group
}

output "approval_state_machine_arn" {
  description = "Approval workflow state machine."
  value       = module.workflows.state_machine_arn
}

output "nudge_function_name" {
  description = "Nightly nudge function."
  value       = module.workflows.nudge_function_name
}

output "nudge_state_machine_arn" {
  description = "Nightly nudge state machine."
  value       = module.workflows.nudge_state_machine_arn
}

output "notices_topic_arn" {
  description = "SNS topic for approval notices."
  value       = module.workflows.notices_topic_arn
}

output "site_url" {
  description = "Web app address (CloudFront)."
  value       = module.web.site_url
}

output "cognito_domain" {
  description = "Hosted sign-in domain."
  value       = module.auth.domain
}

output "onboarding_state_machine_arn" {
  description = "Tenant onboarding workflow state machine."
  value       = module.workflows.onboarding_state_machine_arn
}

output "onboarding_bucket_name" {
  description = "Bucket for tenant bundles (tenants/<tenant_id>/)."
  value       = module.workflows.onboarding_bucket_name
}

output "name_prefix" {
  description = "Prefix of the resource names, for example in the integration tests."
  value       = local.name_prefix
}

output "dashboard_name" {
  description = "CloudWatch dashboard for the HR agent."
  value       = module.observability.dashboard_name
}

output "dashboard_url" {
  description = "Console address of the dashboard."
  value       = module.observability.dashboard_url
}

output "alarm_topic_arn" {
  description = "SNS topic the alarms publish to."
  value       = module.observability.alarm_topic_arn
}

output "agent_log_group" {
  description = "Log group of the agent runtime."
  value       = module.observability.agent_log_group
}

output "offboard_employee_function_name" {
  description = "Employee deletion function."
  value       = module.workflows.offboard_employee_function_name
}

output "offboard_employee_state_machine_arn" {
  description = "Operator-run employee offboarding state machine."
  value       = module.workflows.offboard_employee_state_machine_arn
}

output "offboard_tenant_function_name" {
  description = "Tenant offboarding function."
  value       = module.workflows.offboard_tenant_function_name
}

output "offboard_tenant_state_machine_arn" {
  description = "Operator-run tenant offboarding state machine."
  value       = module.workflows.offboard_tenant_state_machine_arn
}

output "async_dlq_name" {
  description = "Dead-letter queue for the approval pipe and the nudge schedule."
  value       = module.workflows.async_dlq_name
}

output "pto_event_bus_name" {
  description = "Custom event bus the PTO events are published on."
  value       = module.workflows.pto_event_bus_name
}

output "reindex_policy_state_machine_arn" {
  description = "Policy re-index state machine (started by the HR admin API)."
  value       = module.workflows.reindex_policy_state_machine_arn
}

output "agent_artifact_bucket" {
  description = "Bucket holding the versioned agent zip."
  value       = module.agent.artifact_bucket
}

output "agent_artifact_key" {
  description = "Object key of the agent zip."
  value       = module.agent.artifact_key
}

output "runtime_agent_version" {
  description = "Agent version the runtime runs (the pinned zip's when the runtime is pinned)."
  value       = module.agent.runtime_agent_version
}

output "agent_artifact_pin" {
  description = "S3 version id the runtime is pinned to, or none. Set by make rollback-agent (rollback.auto.tfvars)."
  value       = coalesce(var.agent_artifact_version_id, "none")
}
