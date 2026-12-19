"""AgentCore Runtime entrypoint for the NOC agent.

The container built from ``Dockerfile`` runs this module. AgentCore Runtime calls ``invoke`` with a
payload from the Step Functions workflow; the handler loads the incident and a read-only network
view, runs the agent with a Bedrock model behind a guardrail, writes every step to the DynamoDB
decision log, and returns the report and (if any) the change proposal for approval.

Dependencies that only exist on AWS are imported lazily, so the module imports cleanly in tests.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from aiops_noc.agent.agent import NocAgent
from aiops_noc.agent.correlate import Incident
from aiops_noc.agent.decision_log import DecisionLog
from aiops_noc.agent.guardrails import Budget, KillSwitch
from aiops_noc.agent.llm import BedrockReasoner, OfflineReasoner, Reasoner
from aiops_noc.agent.state import NetworkState

REQUIRED_FIELDS = ("incident_id", "tenant", "minute")


def validate_payload(payload: dict[str, Any]) -> None:
    missing = [f for f in REQUIRED_FIELDS if f not in payload]
    if missing:
        raise ValueError(f"payload missing {missing}")
    if not str(payload["incident_id"]).startswith("INC-"):
        raise ValueError("incident_id must look like INC-0001")


def build_reasoner(bedrock_client: Any = None) -> Reasoner:
    model_id = os.environ.get("BEDROCK_MODEL_ID", "")
    if not model_id or os.environ.get("NOC_REASONER", "bedrock") == "offline":
        return OfflineReasoner()
    if bedrock_client is None:  # pragma: no cover - real AWS path
        import boto3

        bedrock_client = boto3.client("bedrock-runtime")
    return BedrockReasoner(
        client=bedrock_client,
        model_id=model_id,
        guardrail_id=os.environ.get("BEDROCK_GUARDRAIL_ID") or None,
        guardrail_version=os.environ.get("BEDROCK_GUARDRAIL_VERSION", "DRAFT"),
    )


def invoke(
    payload: dict[str, Any],
    *,
    load_incident: Callable[[str], Incident],
    load_state: Callable[[int], NetworkState],
    log: DecisionLog,
    reasoner: Reasoner | None = None,
    kill_switch: KillSwitch | None = None,
) -> dict[str, Any]:
    validate_payload(payload)
    agent = NocAgent(
        reasoner=reasoner or build_reasoner(),
        log=log,
        kill_switch=kill_switch or KillSwitch(),
        budget_factory=lambda: Budget(
            max_usd=float(os.environ.get("NOC_MAX_USD_PER_INCIDENT", "0.75")),
            usd_per_1k_input=float(os.environ.get("MODEL_USD_PER_1K_INPUT", "0.003")),
            usd_per_1k_output=float(os.environ.get("MODEL_USD_PER_1K_OUTPUT", "0.015")),
        ),
    )
    report = agent.investigate(load_incident(payload["incident_id"]), load_state(int(payload["minute"])))
    return {"tenant": payload["tenant"], **report.to_dict()}


def create_app() -> Any:  # pragma: no cover - wiring for the AgentCore container
    from bedrock_agentcore.runtime import BedrockAgentCoreApp

    app = BedrockAgentCoreApp()

    @app.entrypoint
    def entry(payload: dict[str, Any]) -> dict[str, Any]:
        from aiops_noc.aws.wiring import aws_dependencies

        return invoke(payload, **aws_dependencies())

    return app


if __name__ == "__main__":  # pragma: no cover
    create_app().run()
