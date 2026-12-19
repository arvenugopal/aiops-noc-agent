"""Monthly run-cost model for the AWS deployment.

Every unit price carries its source and whether it was read from the provider's page or is an
assumption to confirm in the AWS Pricing Calculator for ap-southeast-1. Volumes are driven by a few
inputs an operator can actually estimate: device count, incidents per day after correlation, and how
much the agent reads per incident.
"""

from __future__ import annotations

from dataclasses import dataclass, field

AGENTCORE_PRICING = "https://aws.amazon.com/bedrock/agentcore/pricing/ (read 2026-12-19)"


@dataclass(frozen=True)
class Price:
    usd: float
    unit: str
    source: str
    verified: bool


PRICES: dict[str, Price] = {
    "agentcore_vcpu_hour": Price(0.1276, "per vCPU-hour, Runtime arm, consumption", AGENTCORE_PRICING, True),
    "agentcore_gb_hour": Price(0.0169, "per GB-hour, Runtime arm, consumption", AGENTCORE_PRICING, True),
    "agentcore_gateway_1k": Price(0.005, "per 1,000 Gateway invocations", AGENTCORE_PRICING, True),
    # Assumptions: confirm for ap-southeast-1 and for the model you choose before quoting.
    "model_input_1m": Price(3.00, "per 1M input tokens", "assumption: set from your Bedrock model's price", False),
    "model_output_1m": Price(15.00, "per 1M output tokens", "assumption: set from your Bedrock model's price", False),
    "guardrail_1k_text_units": Price(
        0.15, "per 1,000 text units per policy", "assumption: Bedrock pricing page", False
    ),
    "endpoint_hour": Price(0.12, "per hour, one small CPU real-time endpoint instance", "assumption", False),
    "pipeline_run": Price(1.50, "per training pipeline run (3 small jobs, about 20 min each)", "assumption", False),
    "lambda_gb_second": Price(0.0000133334, "per GB-second, arm", "assumption: Lambda pricing page", False),
    "dynamodb_1m_writes": Price(1.25, "per 1M on-demand write request units", "assumption", False),
    "firehose_gb": Price(0.029, "per GB ingested", "assumption", False),
    "s3_gb_month": Price(0.025, "per GB-month, Standard", "assumption", False),
    "cloudwatch_logs_gb": Price(0.70, "per GB ingested", "assumption", False),
}


@dataclass(frozen=True)
class Volumes:
    devices: int = 2000
    incidents_per_day: int = 60  # after correlation; raw alarms are 20 to 40 times this
    model_calls_per_incident: int = 7
    input_tokens_per_call: int = 3500
    output_tokens_per_call: int = 300
    agent_seconds_per_incident: int = 90
    agent_vcpu: float = 1.0
    agent_gb: float = 2.0
    tool_calls_per_incident: int = 8
    syslog_gb_per_day: float = 6.0
    endpoint_instances: int = 1
    pipeline_runs_per_month: int = 6  # weekly plus drift-triggered
    lambda_gb_seconds_per_day: float = 40_000
    log_writes_per_incident: int = 25


@dataclass
class CostLine:
    item: str
    monthly_usd: float
    basis: str
    verified: bool


@dataclass
class CostEstimate:
    lines: list[CostLine] = field(default_factory=list)

    @property
    def total(self) -> float:
        return round(sum(line.monthly_usd for line in self.lines), 2)

    @property
    def verified_share(self) -> float:
        v = sum(line.monthly_usd for line in self.lines if line.verified)
        return round(v / self.total, 3) if self.total else 0.0

    def per_incident(self, incidents_per_month: int) -> float:
        return round(self.total / max(incidents_per_month, 1), 3)

    def markdown(self) -> str:
        rows = ["| Item | USD / month | Basis | Price source |", "| --- | ---: | --- | --- |"]
        for line in self.lines:
            rows.append(
                f"| {line.item} | {line.monthly_usd:,.2f} | {line.basis} | "
                f"{'read from AWS page' if line.verified else 'assumption, confirm'} |"
            )
        rows.append(f"| **Total** | **{self.total:,.2f}** | | |")
        return "\n".join(rows)


def estimate(v: Volumes | None = None, days: int = 30) -> CostEstimate:
    v = v or Volumes()
    p = PRICES
    inc = v.incidents_per_day * days
    tokens_in = inc * v.model_calls_per_incident * v.input_tokens_per_call
    tokens_out = inc * v.model_calls_per_incident * v.output_tokens_per_call
    agent_hours = inc * v.agent_seconds_per_incident / 3600
    est = CostEstimate()

    def add(item: str, usd: float, basis: str, *keys: str) -> None:
        est.lines.append(CostLine(item, round(usd, 2), basis, all(p[k].verified for k in keys)))

    add(
        "Bedrock model tokens",
        tokens_in / 1e6 * p["model_input_1m"].usd + tokens_out / 1e6 * p["model_output_1m"].usd,
        f"{inc:,} incidents x {v.model_calls_per_incident} calls x {v.input_tokens_per_call:,}/{v.output_tokens_per_call} tokens",
        "model_input_1m",
        "model_output_1m",
    )
    text_units = inc * v.model_calls_per_incident * (v.input_tokens_per_call * 4 / 1000 + 1)
    add(
        "Bedrock Guardrail",
        text_units / 1000 * p["guardrail_1k_text_units"].usd * 2,
        "2 policies on every call",
        "guardrail_1k_text_units",
    )
    add(
        "AgentCore Runtime",
        agent_hours * (v.agent_vcpu * p["agentcore_vcpu_hour"].usd + v.agent_gb * p["agentcore_gb_hour"].usd),
        f"{agent_hours:,.0f} active hours at {v.agent_vcpu} vCPU / {v.agent_gb} GB",
        "agentcore_vcpu_hour",
        "agentcore_gb_hour",
    )
    add(
        "AgentCore Gateway",
        inc * v.tool_calls_per_incident / 1000 * p["agentcore_gateway_1k"].usd,
        f"{v.tool_calls_per_incident} tool calls per incident",
        "agentcore_gateway_1k",
    )
    add(
        "SageMaker scoring endpoint",
        v.endpoint_instances * 24 * days * p["endpoint_hour"].usd,
        f"{v.endpoint_instances} instance always on",
        "endpoint_hour",
    )
    add(
        "SageMaker training pipeline",
        v.pipeline_runs_per_month * p["pipeline_run"].usd,
        f"{v.pipeline_runs_per_month} runs",
        "pipeline_run",
    )
    add(
        "Lambda (ingest, correlator, approvals, drift)",
        v.lambda_gb_seconds_per_day * days * p["lambda_gb_second"].usd,
        f"{v.lambda_gb_seconds_per_day:,.0f} GB-s per day",
        "lambda_gb_second",
    )
    add(
        "Firehose syslog ingest",
        v.syslog_gb_per_day * days * p["firehose_gb"].usd,
        f"{v.syslog_gb_per_day} GB/day from {v.devices:,} devices",
        "firehose_gb",
    )
    add(
        "S3 telemetry lake",
        v.syslog_gb_per_day * 0.15 * 400 * p["s3_gb_month"].usd,
        "400-day retention, compressed about 85%",
        "s3_gb_month",
    )
    add(
        "DynamoDB (signals, decision log)",
        (v.devices * 30 * days + inc * v.log_writes_per_incident) / 1e6 * p["dynamodb_1m_writes"].usd,
        "on-demand writes",
        "dynamodb_1m_writes",
    )
    add(
        "CloudWatch logs and metrics",
        2.0 * days * p["cloudwatch_logs_gb"].usd,
        "about 2 GB logs/day",
        "cloudwatch_logs_gb",
    )
    return est
