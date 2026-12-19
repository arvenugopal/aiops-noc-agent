# Training pipeline: features -> train -> evaluate -> gate -> register (PendingManualApproval).
resource "aws_sagemaker_model_package_group" "anomaly" {
  model_package_group_name        = "${local.prefix}-anomaly"
  model_package_group_description = "Network telemetry anomaly detector (Isolation Forest); promotion needs a named approver"
}

resource "aws_sagemaker_pipeline" "anomaly" {
  pipeline_name         = "${local.prefix}-anomaly-training"
  pipeline_display_name = "${local.prefix}-anomaly-training"
  role_arn              = aws_iam_role.sagemaker.arn
  pipeline_definition = templatefile("${path.module}/pipeline/noc-anomaly-pipeline.json.tftpl", {
    role_arn            = aws_iam_role.sagemaker.arn
    image_uri           = var.pipeline_image_uri
    bucket              = aws_s3_bucket.lake.bucket
    model_package_group = aws_sagemaker_model_package_group.anomaly.model_package_group_name
    kms_key_arn         = aws_kms_key.noc.arn
  })
}

# Weekly retrain even without drift, so the model never goes stale; drift_monitor can start one sooner.
resource "aws_scheduler_schedule" "weekly_retrain" {
  name                         = "${local.prefix}-weekly-retrain"
  schedule_expression          = "cron(0 3 ? * SUN *)"
  schedule_expression_timezone = "Asia/Singapore"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = "arn:${local.partition}:scheduler:::aws-sdk:sagemaker:startPipelineExecution"
    role_arn = aws_iam_role.scheduler.arn
    input = jsonencode({
      PipelineName                 = aws_sagemaker_pipeline.anomaly.pipeline_name
      PipelineExecutionDescription = "scheduled weekly retrain"
    })
  }
}

# When a person approves a model package, EventBridge notifies the ops channel; the deployment job
# (CI, from the approved package ARN) updates the serverless endpoint. Rejected packages never deploy.
resource "aws_cloudwatch_event_rule" "model_approved" {
  name = "${local.prefix}-model-approved"
  event_pattern = jsonencode({
    source        = ["aws.sagemaker"]
    "detail-type" = ["SageMaker Model Package State Change"]
    detail = {
      ModelPackageGroupName = [aws_sagemaker_model_package_group.anomaly.model_package_group_name]
      ModelApprovalStatus   = ["Approved"]
    }
  })
}

resource "aws_cloudwatch_event_target" "model_approved" {
  rule = aws_cloudwatch_event_rule.model_approved.name
  arn  = aws_sns_topic.ops.arn
}
