"""Builds AWS-backed dependencies for the runtime. Only imported inside the AgentCore container."""

from __future__ import annotations

import os
from typing import Any

from aiops_noc.agent.decision_log import DecisionLog
from aiops_noc.agent.guardrails import KillSwitch
from aiops_noc.aws.stores import DynamoLogStore


def aws_dependencies() -> dict[str, Any]:  # pragma: no cover - needs AWS
    import boto3

    ddb = boto3.resource("dynamodb")
    ssm = boto3.client("ssm")
    kill_param = os.environ["KILL_SWITCH_PARAM"]

    def kill() -> bool:
        return ssm.get_parameter(Name=kill_param)["Parameter"]["Value"].lower() == "on"

    from aiops_noc.aws.lake import (  # Athena/S3 readers, see docs/aws-architecture.md
        load_incident,
        load_state,
    )

    return {
        "load_incident": load_incident,
        "load_state": load_state,
        "log": DecisionLog(DynamoLogStore(ddb.Table(os.environ["DECISION_LOG_TABLE"]))),
        "kill_switch": KillSwitch(reader=kill),
    }
