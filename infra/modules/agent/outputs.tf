output "runtime_arn" {
  description = "ARN of the agent runtime; clients call it with a Cognito access token."
  value       = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_arn
}

output "runtime_id" {
  description = "Id of the agent runtime (its log group is /aws/bedrock-agentcore/runtimes/<id>-DEFAULT)."
  value       = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_id
}

output "gateway_url" {
  description = "MCP endpoint of the tools gateway."
  value       = aws_bedrockagentcore_gateway.tools.gateway_url
}

output "guardrail_id" {
  description = "Id of the agent guardrail."
  value       = aws_bedrock_guardrail.agent.guardrail_id
}

output "guardrail_version" {
  description = "Numbered guardrail version the runtime applies."
  value       = aws_bedrock_guardrail_version.agent.version
}

output "gateway_id" {
  description = "Id of the tools gateway."
  value       = aws_bedrockagentcore_gateway.tools.gateway_id
}

output "function_names" {
  description = "Tool and interceptor Lambda names."
  value       = { for k, f in aws_lambda_function.function : k => f.function_name }
}

output "model_id" {
  description = "Inference profile the agent runs on."
  value       = var.model_id
}

output "tool_log_groups" {
  description = "Log group name of each tool Lambda, keyed by tool name (the interceptor is left out)."
  value       = { for k, g in aws_cloudwatch_log_group.function : k => g.name if k != "interceptor" }
}

output "artifact_bucket" {
  description = "Bucket holding the versioned agent zip."
  value       = aws_s3_bucket.artifacts.id
}

output "artifact_key" {
  description = "Object key of the agent zip."
  value       = aws_s3_object.agent.key
}

output "runtime_agent_version" {
  description = "Agent version the runtime runs: the pinned zip's (\"unknown\" when it has no metadata) or the version of this build."
  value       = local.runtime_agent_version
}

output "gateway_arn" {
  description = "Gateway ARN."
  value       = aws_bedrockagentcore_gateway.tools.gateway_arn
}
