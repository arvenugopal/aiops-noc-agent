# Syslog collectors -> Firehose (Lambda transform normalises and redacts) -> S3 raw zone.
resource "aws_kinesis_firehose_delivery_stream" "syslog" {
  name        = "${local.prefix}-syslog"
  destination = "extended_s3"

  server_side_encryption {
    enabled  = true
    key_type = "CUSTOMER_MANAGED_CMK"
    key_arn  = aws_kms_key.noc.arn
  }

  extended_s3_configuration {
    role_arn            = aws_iam_role.firehose.arn
    bucket_arn          = aws_s3_bucket.lake.arn
    prefix              = "telemetry/raw/syslog/!{timestamp:yyyy/MM/dd}/"
    error_output_prefix = "telemetry/raw/errors/!{firehose:error-output-type}/"
    buffering_interval  = 60
    buffering_size      = 5
    compression_format  = "GZIP"
    kms_key_arn         = aws_kms_key.noc.arn

    processing_configuration {
      enabled = true
      processors {
        type = "Lambda"
        parameters {
          parameter_name  = "LambdaArn"
          parameter_value = "${aws_lambda_function.fn["ingest"].arn}:$LATEST"
        }
      }
    }
  }
}

# Threshold alarms on streamed interface counters arrive as CloudWatch alarm state changes.
resource "aws_cloudwatch_event_rule" "alarm_state" {
  name        = "${local.prefix}-alarm-state"
  description = "CloudWatch alarm state changes for NOC metrics"
  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    detail = {
      configuration = { metrics = { metricStat = { metric = { namespace = ["NOC/Interfaces"] } } } }
    }
  })
}

resource "aws_cloudwatch_event_target" "alarm_state" {
  rule = aws_cloudwatch_event_rule.alarm_state.name
  arn  = aws_lambda_function.fn["ingest"].arn
}

resource "aws_lambda_permission" "alarm_state" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.fn["ingest"].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.alarm_state.arn
}

# Correlator every minute; drift check daily at 02:00 Singapore time.
resource "aws_scheduler_schedule" "correlate" {
  name                = "${local.prefix}-correlate"
  schedule_expression = "rate(1 minute)"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_lambda_function.fn["correlate_tick"].arn
    role_arn = aws_iam_role.scheduler.arn
  }
}

resource "aws_scheduler_schedule" "drift" {
  name                         = "${local.prefix}-drift"
  schedule_expression          = "cron(0 2 * * ? *)"
  schedule_expression_timezone = "Asia/Singapore"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_lambda_function.fn["drift_monitor"].arn
    role_arn = aws_iam_role.scheduler.arn
  }
}
