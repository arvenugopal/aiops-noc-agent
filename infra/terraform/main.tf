data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  prefix     = "${var.name}-${var.environment}"
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  tags = {
    Application = "noc-aiops"
    Environment = var.environment
    ManagedBy   = "terraform"
    DataClass   = "network-telemetry"
  }
  lambda_env = {
    SIGNALS_TABLE        = aws_dynamodb_table.signals.name
    INCIDENTS_TABLE      = aws_dynamodb_table.incidents.name
    APPROVALS_TABLE      = aws_dynamodb_table.approvals.name
    DECISION_LOG_TABLE   = aws_dynamodb_table.decision_log.name
    LAKE_BUCKET          = aws_s3_bucket.lake.bucket
    KILL_SWITCH_PARAM    = aws_ssm_parameter.kill_switch.name
    APPROVAL_EXPIRY_MIN  = tostring(var.approval_expiry_minutes)
    EXECUTOR_LIVE        = tostring(var.executor_live)
    PIPELINE_NAME        = aws_sagemaker_pipeline.anomaly.pipeline_name
    CHAMPION_MODEL_KEY   = "models/champion/model.joblib"
    YESTERDAY_KEY        = "telemetry/curated/yesterday.npz"
    TENANT               = var.environment
    POWERTOOLS_LOG_LEVEL = "INFO"
  }
}

resource "aws_kms_key" "noc" {
  description             = "${local.prefix}: telemetry lake, decision log, logs"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = data.aws_iam_policy_document.kms.json
}

resource "aws_kms_alias" "noc" {
  name          = "alias/${local.prefix}"
  target_key_id = aws_kms_key.noc.key_id
}

data "aws_iam_policy_document" "kms" {
  statement {
    sid       = "AccountAdmin"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${local.account_id}:root"]
    }
  }
  statement {
    sid       = "CloudWatchLogs"
    actions   = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_ssm_parameter" "kill_switch" {
  name        = "/${local.prefix}/agent/kill-switch"
  description = "Set to 'on' to stop all agent activity and change execution immediately."
  type        = "String"
  value       = "off"
  lifecycle {
    ignore_changes = [value] # operated by people, not by Terraform
  }
}
