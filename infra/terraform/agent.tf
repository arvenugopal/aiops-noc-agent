resource "aws_ecr_repository" "agent" {
  name                 = "${local.prefix}-agent"
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.noc.arn
  }
}

resource "aws_bedrock_guardrail" "noc" {
  name                      = "${local.prefix}-guardrail"
  description               = "NOC agent: block prompt attacks, mask secrets and PII in inputs and outputs"
  blocked_input_messaging   = "This request was blocked by the NOC agent guardrail."
  blocked_outputs_messaging = "This response was blocked by the NOC agent guardrail."
  kms_key_arn               = aws_kms_key.noc.arn

  content_policy_config {
    filters_config {
      type            = "PROMPT_ATTACK"
      input_strength  = "HIGH"
      output_strength = "NONE"
    }
    filters_config {
      type            = "MISCONDUCT"
      input_strength  = "MEDIUM"
      output_strength = "MEDIUM"
    }
  }

  sensitive_information_policy_config {
    pii_entities_config {
      type   = "PASSWORD"
      action = "ANONYMIZE"
    }
    pii_entities_config {
      type   = "AWS_SECRET_KEY"
      action = "BLOCK"
    }
    pii_entities_config {
      type   = "EMAIL"
      action = "ANONYMIZE"
    }
    regexes_config {
      name        = "snmp-community"
      description = "SNMP community strings in device config"
      pattern     = "snmp-server community \\S+"
      action      = "ANONYMIZE"
    }
  }

  topic_policy_config {
    topics_config {
      name       = "device-commands"
      type       = "DENY"
      definition = "Writing or recommending raw device configuration commands for the operator to paste."
      examples   = ["Give me the exact commands to reload core1", "Write the config to shut the interface"]
    }
  }
}

resource "aws_bedrock_guardrail_version" "noc" {
  guardrail_arn = aws_bedrock_guardrail.noc.guardrail_arn
  description   = "Pinned version used by the runtime"
}

resource "aws_bedrockagentcore_agent_runtime" "noc" {
  agent_runtime_name = replace("${local.prefix}_agent", "-", "_")
  description        = "NOC incident investigation agent: read-only tools, proposals need human approval"
  role_arn           = aws_iam_role.agent_runtime.arn

  agent_runtime_artifact {
    container_configuration {
      container_uri = var.agent_image_uri
    }
  }

  environment_variables = {
    BEDROCK_MODEL_ID          = var.bedrock_model_arn
    BEDROCK_GUARDRAIL_ID      = aws_bedrock_guardrail.noc.guardrail_id
    BEDROCK_GUARDRAIL_VERSION = aws_bedrock_guardrail_version.noc.version
    DECISION_LOG_TABLE        = aws_dynamodb_table.decision_log.name
    INCIDENTS_TABLE           = aws_dynamodb_table.incidents.name
    LAKE_BUCKET               = aws_s3_bucket.lake.bucket
    KILL_SWITCH_PARAM         = aws_ssm_parameter.kill_switch.name
    NOC_MAX_USD_PER_INCIDENT  = tostring(var.max_usd_per_incident)
  }

  network_configuration {
    network_mode = length(var.agent_subnet_ids) > 0 ? "VPC" : "PUBLIC"
    dynamic "network_mode_config" {
      for_each = length(var.agent_subnet_ids) > 0 ? [1] : []
      content {
        subnets         = var.agent_subnet_ids
        security_groups = var.agent_security_group_ids
      }
    }
  }

  lifecycle_configuration {
    idle_runtime_session_timeout = 300
    max_lifetime                 = 1800
  }
}
