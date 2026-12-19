# Incident workflow: investigate -> (proposal?) -> wait for human approval -> execute -> done.
# The approval step is a waitForTaskToken task: nothing proceeds until the approval API releases it.
resource "aws_sfn_state_machine" "incident" {
  name     = "${local.prefix}-incident"
  role_arn = aws_iam_role.sfn.arn
  type     = "STANDARD"

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.sfn.arn}:*"
    include_execution_data = false
    level                  = "ERROR"
  }

  tracing_configuration {
    enabled = true
  }

  definition = jsonencode({
    Comment = "NOC incident: investigate, request approval, execute approved change"
    StartAt = "Investigate"
    States = {
      Investigate = {
        Type           = "Task"
        Resource       = "arn:${local.partition}:states:::lambda:invoke"
        Parameters     = { FunctionName = aws_lambda_function.fn["invoke_agent"].arn, "Payload.$" = "$" }
        ResultSelector = { "report.$" = "$.Payload" }
        ResultPath     = "$.investigation"
        Retry          = [{ ErrorEquals = ["Lambda.TooManyRequestsException", "Lambda.ServiceException"], MaxAttempts = 3, BackoffRate = 2, IntervalSeconds = 5 }]
        Next           = "HasProposal"
      }
      HasProposal = {
        Type    = "Choice"
        Choices = [{ Variable = "$.investigation.report.proposal", IsPresent = true, Next = "ProposalNotNull" }]
        Default = "AdvisoryOnly"
      }
      ProposalNotNull = {
        Type    = "Choice"
        Choices = [{ Variable = "$.investigation.report.proposal", IsNull = true, Next = "AdvisoryOnly" }]
        Default = "RequestApproval"
      }
      RequestApproval = {
        Type     = "Task"
        Resource = "arn:${local.partition}:states:::lambda:invoke.waitForTaskToken"
        Parameters = {
          FunctionName = aws_lambda_function.fn["request_approval"].arn
          Payload = {
            "taskToken.$" = "$$.Task.Token"
            "proposal.$"  = "$.investigation.report.proposal"
          }
        }
        TimeoutSeconds = var.approval_expiry_minutes * 60
        ResultPath     = "$.approval"
        Catch = [
          { ErrorEquals = ["Rejected"], ResultPath = "$.error", Next = "Rejected" },
          { ErrorEquals = ["States.Timeout"], ResultPath = "$.error", Next = "ApprovalExpired" }
        ]
        Next = "Execute"
      }
      Execute = {
        Type     = "Task"
        Resource = "arn:${local.partition}:states:::lambda:invoke"
        Parameters = {
          FunctionName = aws_lambda_function.fn["execute"].arn
          Payload = {
            "request_id.$" = "$.approval.request_id"
            "proposal.$"   = "$.investigation.report.proposal"
          }
        }
        ResultSelector = { "result.$" = "$.Payload" }
        ResultPath     = "$.execution"
        End            = true
      }
      AdvisoryOnly    = { Type = "Succeed", Comment = "Diagnosis posted; no automated change proposed" }
      Rejected        = { Type = "Succeed", Comment = "A person rejected the proposal; nothing was changed" }
      ApprovalExpired = { Type = "Succeed", Comment = "Nobody approved in time; nothing was changed" }
    }
  })
}

resource "aws_cloudwatch_log_group" "sfn" {
  name              = "/aws/states/${local.prefix}-incident"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.noc.arn
}
