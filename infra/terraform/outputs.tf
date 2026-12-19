output "lake_bucket" {
  value = aws_s3_bucket.lake.bucket
}

output "agent_runtime_arn" {
  value = aws_bedrockagentcore_agent_runtime.noc.agent_runtime_arn
}

output "agent_ecr_repository" {
  value = aws_ecr_repository.agent.repository_url
}

output "approval_api_endpoint" {
  value = aws_apigatewayv2_api.approvals.api_endpoint
}

output "incident_state_machine_arn" {
  value = aws_sfn_state_machine.incident.arn
}

output "training_pipeline_name" {
  value = aws_sagemaker_pipeline.anomaly.pipeline_name
}

output "kill_switch_parameter" {
  value = aws_ssm_parameter.kill_switch.name
}
