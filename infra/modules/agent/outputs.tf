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
