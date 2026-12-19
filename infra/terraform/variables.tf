variable "region" {
  description = "AWS Region. Singapore by default for data residency."
  type        = string
  default     = "ap-southeast-1"
}

variable "environment" {
  description = "Environment name, used in resource names and tags."
  type        = string
  default     = "sin1"
}

variable "name" {
  description = "Name prefix for every resource."
  type        = string
  default     = "noc-aiops"
}

variable "bedrock_model_arn" {
  description = "Bedrock inference profile or foundation model ARN the agent reasons with."
  type        = string
}

variable "agent_image_uri" {
  description = "Container image for the AgentCore runtime (built from Dockerfile, pushed to the ECR repo)."
  type        = string
}

variable "pipeline_image_uri" {
  description = "Container image for SageMaker processing, training and inference (same Dockerfile)."
  type        = string
}

variable "lambda_package_path" {
  description = "Zip of src/ plus dependencies for the Lambda functions (built by `make lambda-zip`)."
  type        = string
  default     = "../../build/lambda.zip"
}

variable "agent_subnet_ids" {
  description = "Private subnets for the AgentCore runtime. Empty runs it in PUBLIC network mode."
  type        = list(string)
  default     = []
}

variable "agent_security_group_ids" {
  description = "Security groups for the AgentCore runtime in VPC mode."
  type        = list(string)
  default     = []
}

variable "approval_expiry_minutes" {
  description = "How long an approval request stays valid."
  type        = number
  default     = 30
}

variable "executor_live" {
  description = "Allow the executor to send commands to devices. Keep false until the pilot is signed off."
  type        = bool
  default     = false
}

variable "monthly_budget_usd" {
  description = "Monthly cost budget for everything tagged with this stack."
  type        = number
  default     = 1500
}

variable "budget_alert_email" {
  description = "Address that receives budget and alarm notifications."
  type        = string
}

variable "max_usd_per_incident" {
  description = "Hard cap on model spend for one incident investigation."
  type        = number
  default     = 0.75
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 90
}
