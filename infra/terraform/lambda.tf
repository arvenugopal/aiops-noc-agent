locals {
  functions = {
    ingest           = { handler = "aiops_noc.aws.lambdas.ingest", timeout = 60, memory = 512 }
    correlate_tick   = { handler = "aiops_noc.aws.lambdas.correlate_tick", timeout = 60, memory = 1024 }
    invoke_agent     = { handler = "aiops_noc.aws.lambdas.invoke_agent", timeout = 300, memory = 512 }
    request_approval = { handler = "aiops_noc.aws.lambdas.request_approval", timeout = 30, memory = 256 }
    approval         = { handler = "aiops_noc.aws.lambdas.approval", timeout = 30, memory = 256 }
    execute          = { handler = "aiops_noc.aws.lambdas.execute", timeout = 300, memory = 1024 }
    drift_monitor    = { handler = "aiops_noc.aws.lambdas.drift_monitor", timeout = 900, memory = 3008 }
  }
}

resource "aws_cloudwatch_log_group" "fn" {
  for_each          = local.functions
  name              = "/aws/lambda/${local.prefix}-${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.noc.arn
}

resource "aws_lambda_function" "fn" {
  for_each         = local.functions
  function_name    = "${local.prefix}-${each.key}"
  role             = aws_iam_role.lambda[each.key].arn
  handler          = each.value.handler
  runtime          = "python3.12"
  architectures    = ["arm64"]
  filename         = var.lambda_package_path
  source_code_hash = try(filebase64sha256(var.lambda_package_path), null)
  timeout          = each.value.timeout
  memory_size      = each.value.memory
  kms_key_arn      = aws_kms_key.noc.arn

  environment {
    variables = merge(local.lambda_env, {
      STATE_MACHINE_ARN = "arn:${local.partition}:states:${var.region}:${local.account_id}:stateMachine:${local.prefix}-incident"
      AGENT_RUNTIME_ARN = aws_bedrockagentcore_agent_runtime.noc.agent_runtime_arn
    })
  }

  tracing_config {
    mode = "Active"
  }

  logging_config {
    log_format = "JSON"
    log_group  = aws_cloudwatch_log_group.fn[each.key].name
  }
}
