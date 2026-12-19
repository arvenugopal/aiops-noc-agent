data "aws_iam_policy_document" "assume" {
  for_each = {
    lambda    = "lambda.amazonaws.com"
    sfn       = "states.amazonaws.com"
    sagemaker = "sagemaker.amazonaws.com"
    firehose  = "firehose.amazonaws.com"
    scheduler = "scheduler.amazonaws.com"
    agentcore = "bedrock-agentcore.amazonaws.com"
  }
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = [each.value]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

# ---------------------------------------------------------------- Lambda: one role per function
locals {
  table_arns = {
    signals   = aws_dynamodb_table.signals.arn
    incidents = aws_dynamodb_table.incidents.arn
    approvals = aws_dynamodb_table.approvals.arn
    log       = aws_dynamodb_table.decision_log.arn
  }
  lambda_statements = {
    ingest = [
      { actions = ["dynamodb:PutItem", "dynamodb:BatchWriteItem"], resources = [local.table_arns.signals] },
    ]
    correlate_tick = [
      { actions = ["dynamodb:Scan", "dynamodb:Query"], resources = [local.table_arns.signals] },
      { actions = ["dynamodb:PutItem"], resources = [local.table_arns.incidents] },
      { actions = ["states:StartExecution"], resources = [aws_sfn_state_machine.incident.arn] },
    ]
    invoke_agent = [
      { actions = ["bedrock-agentcore:InvokeAgentRuntime"], resources = ["${aws_bedrockagentcore_agent_runtime.noc.agent_runtime_arn}*"] },
    ]
    request_approval = [
      { actions = ["dynamodb:PutItem"], resources = [local.table_arns.approvals, local.table_arns.log] },
      { actions = ["dynamodb:Query"], resources = [local.table_arns.log] },
    ]
    approval = [
      { actions = ["dynamodb:GetItem", "dynamodb:PutItem"], resources = [local.table_arns.approvals] },
      { actions = ["dynamodb:PutItem", "dynamodb:Query"], resources = [local.table_arns.log] },
      { actions = ["states:SendTaskSuccess", "states:SendTaskFailure"], resources = [aws_sfn_state_machine.incident.arn] },
    ]
    execute = [
      { actions = ["dynamodb:GetItem"], resources = [local.table_arns.approvals] },
      { actions = ["dynamodb:PutItem", "dynamodb:Query"], resources = [local.table_arns.log] },
      { actions = ["s3:GetObject"], resources = ["${aws_s3_bucket.lake.arn}/telemetry/curated/*"] },
      { actions = ["ssm:GetParameter"], resources = [aws_ssm_parameter.kill_switch.arn] },
    ]
    drift_monitor = [
      { actions = ["s3:GetObject"], resources = ["${aws_s3_bucket.lake.arn}/telemetry/curated/*", "${aws_s3_bucket.lake.arn}/models/*"] },
      { actions = ["sagemaker:StartPipelineExecution"], resources = [aws_sagemaker_pipeline.anomaly.arn] },
      { actions = ["cloudwatch:PutMetricData"], resources = ["*"], namespace = "NOC/AIOps" },
    ]
  }
}

resource "aws_iam_role" "lambda" {
  for_each           = local.functions
  name               = "${local.prefix}-${replace(each.key, "_", "-")}"
  assume_role_policy = data.aws_iam_policy_document.assume["lambda"].json
}

data "aws_iam_policy_document" "lambda" {
  for_each = local.functions
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.fn[each.key].arn}:*"]
  }
  statement {
    sid       = "Tracing"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.noc.arn]
  }
  dynamic "statement" {
    for_each = local.lambda_statements[each.key]
    content {
      actions   = statement.value.actions
      resources = statement.value.resources
      dynamic "condition" {
        for_each = try([statement.value.namespace], [])
        content {
          test     = "StringEquals"
          variable = "cloudwatch:namespace"
          values   = [condition.value]
        }
      }
    }
  }
}

resource "aws_iam_role_policy" "lambda" {
  for_each = local.functions
  name     = "least-privilege"
  role     = aws_iam_role.lambda[each.key].id
  policy   = data.aws_iam_policy_document.lambda[each.key].json
}

# ---------------------------------------------------------------- AgentCore runtime
resource "aws_iam_role" "agent_runtime" {
  name               = "${local.prefix}-agent-runtime"
  assume_role_policy = data.aws_iam_policy_document.assume["agentcore"].json
}

data "aws_iam_policy_document" "agent_runtime" {
  statement {
    sid       = "PullImage"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    resources = [aws_ecr_repository.agent.arn]
  }
  statement {
    sid       = "EcrToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "InvokeConfiguredModelOnly"
    actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    resources = [var.bedrock_model_arn, "arn:${local.partition}:bedrock:*::foundation-model/*"]
    condition {
      test     = "StringLike"
      variable = "bedrock:InferenceProfileArn"
      values   = [var.bedrock_model_arn]
    }
  }
  statement {
    sid       = "Guardrail"
    actions   = ["bedrock:ApplyGuardrail"]
    resources = [aws_bedrock_guardrail.noc.guardrail_arn]
  }
  statement {
    sid       = "DecisionLogAppendOnly"
    actions   = ["dynamodb:PutItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.decision_log.arn]
  }
  statement {
    sid       = "ReadIncidents"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.incidents.arn]
  }
  statement {
    sid       = "ReadCuratedTelemetry"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.lake.arn}/telemetry/curated/*"]
  }
  statement {
    sid       = "KillSwitch"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.kill_switch.arn]
  }
  statement {
    sid       = "Kms"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.noc.arn]
  }
  statement {
    sid       = "Observability"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "xray:PutTraceSegments", "xray:PutTelemetryRecords", "cloudwatch:PutMetricData"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "agent_runtime" {
  name   = "agent-runtime"
  role   = aws_iam_role.agent_runtime.id
  policy = data.aws_iam_policy_document.agent_runtime.json
}

# ---------------------------------------------------------------- Step Functions
resource "aws_iam_role" "sfn" {
  name               = "${local.prefix}-sfn"
  assume_role_policy = data.aws_iam_policy_document.assume["sfn"].json
}

data "aws_iam_policy_document" "sfn" {
  statement {
    actions   = ["lambda:InvokeFunction"]
    resources = [for k in ["invoke_agent", "request_approval", "execute"] : aws_lambda_function.fn[k].arn]
  }
  statement {
    actions   = ["logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery", "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups"]
    resources = ["*"]
  }
  statement {
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "xray:GetSamplingRules", "xray:GetSamplingTargets"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "sfn" {
  name   = "sfn"
  role   = aws_iam_role.sfn.id
  policy = data.aws_iam_policy_document.sfn.json
}

# ---------------------------------------------------------------- SageMaker pipeline
resource "aws_iam_role" "sagemaker" {
  name               = "${local.prefix}-sagemaker"
  assume_role_policy = data.aws_iam_policy_document.assume["sagemaker"].json
}

data "aws_iam_policy_document" "sagemaker" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject", "s3:ListBucket"]
    resources = [aws_s3_bucket.lake.arn, "${aws_s3_bucket.lake.arn}/telemetry/curated/*", "${aws_s3_bucket.lake.arn}/pipeline/*"]
  }
  statement {
    actions   = ["sagemaker:CreateProcessingJob", "sagemaker:CreateTrainingJob", "sagemaker:DescribeProcessingJob", "sagemaker:DescribeTrainingJob", "sagemaker:CreateModelPackage", "sagemaker:AddTags"]
    resources = ["arn:${local.partition}:sagemaker:${var.region}:${local.account_id}:*"]
  }
  statement {
    actions   = ["iam:PassRole"]
    resources = ["arn:${local.partition}:iam::${local.account_id}:role/${local.prefix}-sagemaker"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["sagemaker.amazonaws.com"]
    }
  }
  statement {
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    actions   = ["kms:Decrypt", "kms:GenerateDataKey", "kms:CreateGrant", "kms:DescribeKey"]
    resources = [aws_kms_key.noc.arn]
  }
  statement {
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "cloudwatch:PutMetricData"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "sagemaker" {
  name   = "pipeline"
  role   = aws_iam_role.sagemaker.id
  policy = data.aws_iam_policy_document.sagemaker.json
}

# ---------------------------------------------------------------- Firehose and Scheduler
resource "aws_iam_role" "firehose" {
  name               = "${local.prefix}-firehose"
  assume_role_policy = data.aws_iam_policy_document.assume["firehose"].json
}

data "aws_iam_policy_document" "firehose" {
  statement {
    actions   = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:GetBucketLocation", "s3:ListBucket"]
    resources = [aws_s3_bucket.lake.arn, "${aws_s3_bucket.lake.arn}/telemetry/raw/*"]
  }
  statement {
    actions   = ["lambda:InvokeFunction", "lambda:GetFunctionConfiguration"]
    resources = ["${aws_lambda_function.fn["ingest"].arn}*"]
  }
  statement {
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.noc.arn]
  }
}

resource "aws_iam_role_policy" "firehose" {
  name   = "firehose"
  role   = aws_iam_role.firehose.id
  policy = data.aws_iam_policy_document.firehose.json
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.prefix}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.assume["scheduler"].json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.fn["correlate_tick"].arn, aws_lambda_function.fn["drift_monitor"].arn]
  }
  statement {
    actions   = ["sagemaker:StartPipelineExecution"]
    resources = [aws_sagemaker_pipeline.anomaly.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "scheduler"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}
