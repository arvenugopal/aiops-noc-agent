"""Thin Lambda entry points. Each builds its AWS clients and delegates to tested code.

Function            Trigger                                   Delegates to
------------------- ----------------------------------------- ---------------------------------------
ingest              Firehose transform, EventBridge           ingest_handler.handler
correlate_tick      EventBridge Scheduler, every minute       agent.correlate + start Step Functions
invoke_agent        Step Functions task                       AgentCore InvokeAgentRuntime
drift_monitor       EventBridge Scheduler, daily              pipeline.drift + StartPipelineExecution
request_approval    Step Functions waitForTaskToken           ApprovalGate.request + approvals table
approval            API Gateway HTTP API (Cognito JWT)        approval_api.handler
execute             Step Functions task, after approval       agent.executor.Executor (dry run default)
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from aiops_noc.agent.approval import ApprovalGate
from aiops_noc.agent.decision_log import DecisionLog
from aiops_noc.agent.runbooks import ChangeProposal
from aiops_noc.aws import approval_api, ingest_handler
from aiops_noc.aws.stores import DynamoApprovalStore, DynamoLogStore


def _minute() -> int:
    return int(time.time() // 60)


def _ddb_table(env: str) -> Any:  # pragma: no cover - AWS only
    import boto3

    return boto3.resource("dynamodb").Table(os.environ[env])


def _log() -> DecisionLog:  # pragma: no cover - AWS only
    return DecisionLog(DynamoLogStore(_ddb_table("DECISION_LOG_TABLE")))


def drift_monitor(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    """Daily: measure drift of the champion model on yesterday's telemetry; start a retrain if needed."""
    import tempfile

    import boto3

    from aiops_noc.pipeline.drift import decide_retrain, measure_drift
    from aiops_noc.pipeline.features import build_features
    from aiops_noc.pipeline.model import AnomalyModel
    from aiops_noc.telemetry.simulator import Telemetry

    s3, bucket = boto3.client("s3"), os.environ["LAKE_BUCKET"]
    model = AnomalyModel.from_bytes(s3.get_object(Bucket=bucket, Key=os.environ["CHAMPION_MODEL_KEY"])["Body"].read())
    with tempfile.NamedTemporaryFile(suffix=".npz") as fh:
        s3.download_fileobj(bucket, os.environ["YESTERDAY_KEY"], fh)
        fh.flush()
        report = measure_drift(model, build_features(Telemetry.load(fh.name)).X)
    decision = decide_retrain(report)
    boto3.client("cloudwatch").put_metric_data(
        Namespace="NOC/AIOps",
        MetricData=[
            {"MetricName": "MaxFeaturePSI", "Value": report.max_feature[1]},
            {"MetricName": "AlertRate", "Value": report.alert_rate},
        ],
    )
    if decision.retrain:
        boto3.client("sagemaker").start_pipeline_execution(
            PipelineName=os.environ["PIPELINE_NAME"],
            PipelineExecutionDescription="; ".join(decision.reasons)[:3000],
        )
    return {"drift": report.to_dict(), "decision": decision.to_dict()}


def correlate_tick(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    """Every minute: correlate recent signals and start one investigation per incident open >= 10 min."""
    import boto3

    from aiops_noc.agent.correlate import correlate
    from aiops_noc.aws.signals import recent_signals
    from aiops_noc.telemetry.topology import build_reference_topology

    now = _minute()
    alarms, anomalies = recent_signals(_ddb_table("SIGNALS_TABLE"), since_minute=now - 60)
    incidents = correlate(build_reference_topology(), alarms, anomalies)
    sfn, started = boto3.client("stepfunctions"), []
    for inc in incidents:
        if now - inc.opened_minute < 10:
            continue
        name = f"{inc.incident_id}-{inc.opened_minute}"
        try:
            sfn.start_execution(
                stateMachineArn=os.environ["STATE_MACHINE_ARN"],
                name=name,  # execution names are unique, so an incident is investigated once
                input=json.dumps(
                    {
                        "incident_id": inc.incident_id,
                        "tenant": os.environ.get("TENANT", "default"),
                        "minute": now,
                    }
                ),
            )
            started.append(name)
        except sfn.exceptions.ExecutionAlreadyExists:
            pass
    return {"incidents": len(incidents), "started": started}


def ingest(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    return ingest_handler.handler(event, context, table=_ddb_table("SIGNALS_TABLE"))


def approval(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    import boto3

    return approval_api.handler(
        event,
        context,
        store=DynamoApprovalStore(_ddb_table("APPROVALS_TABLE")),
        sfn=boto3.client("stepfunctions"),
        log=_log(),
        now_minute=_minute(),
    )


def proposal_from_payload(p: dict[str, Any]) -> ChangeProposal:
    return ChangeProposal(
        proposal_id=p["proposal_id"],
        incident_id=p["incident_id"],
        category=p["category"],
        title=p.get("title", p["category"]),
        risk=p["risk"],
        devices=tuple(p["devices"]),
        commands={k: tuple(v) for k, v in p["commands"].items()},
        rollback={k: tuple(v) for k, v in p["rollback"].items()},
        prechecks=tuple(p["prechecks"]),
        postchecks=tuple(p["postchecks"]),
        params=dict(p["params"]),
        approvers_required=2 if p["risk"] == "high" else 1,
        follow_up=p.get("follow_up", ""),
        blast_radius=p.get("blast_radius", ""),
    )


def request_approval(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    proposal = proposal_from_payload(event["proposal"])
    req = ApprovalGate(expiry_minutes=int(os.environ.get("APPROVAL_EXPIRY_MIN", "30"))).request(proposal, _minute())
    DynamoApprovalStore(_ddb_table("APPROVALS_TABLE")).put(req, event["taskToken"])
    _log().append(proposal.incident_id, "approval_requested", req.to_dict())
    return {"request_id": req.request_id, "proposal_hash": req.proposal_hash}


def invoke_agent(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    import boto3

    client = boto3.client("bedrock-agentcore")
    resp = client.invoke_agent_runtime(
        agentRuntimeArn=os.environ["AGENT_RUNTIME_ARN"],
        runtimeSessionId=f"{event['incident_id']}-{event['minute']}".ljust(33, "0"),
        payload=json.dumps(event).encode(),
    )
    body = resp["response"].read() if hasattr(resp.get("response"), "read") else resp.get("response", b"{}")
    return json.loads(body)


def execute(event: dict[str, Any], context: Any) -> dict[str, Any]:  # pragma: no cover - AWS only
    """Runs only with an approved request. Live device access is off unless EXECUTOR_LIVE=true."""
    from aiops_noc.agent.executor import Executor, MockDeviceDriver
    from aiops_noc.aws.lake import load_state

    store = DynamoApprovalStore(_ddb_table("APPROVALS_TABLE"))
    req, _ = store.get(event["request_id"])
    proposal = proposal_from_payload(event["proposal"])
    executor = Executor(MockDeviceDriver(), live=os.environ.get("EXECUTOR_LIVE", "false") == "true")
    result = executor.execute(proposal, req, load_state(_minute()))
    _log().append(proposal.incident_id, "execution", result.to_dict())
    return result.to_dict()
