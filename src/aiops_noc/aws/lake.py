"""Readers for the telemetry lake and the incident table, used by the AgentCore runtime.

The curated telemetry for the current day sits in S3 as the same ``.npz`` archive the pipeline
trains on (written by the curation job every five minutes); incidents are JSON items written by
the correlator. Both are read-only to the agent's role.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from aiops_noc.agent.correlate import Incident
from aiops_noc.agent.state import NetworkState
from aiops_noc.models import Alarm, Anomaly
from aiops_noc.telemetry.simulator import Telemetry


def _incident_from_item(item: dict[str, Any]) -> Incident:
    body = json.loads(item["body"])
    alarms = [Alarm(**a) for a in body["alarms"]]
    anomalies = [
        Anomaly(**{**a, "top_features": tuple(tuple(t) for t in a["top_features"])}) for a in body["anomalies"]
    ]
    return Incident(
        body["incident_id"],
        int(body["opened_minute"]),
        int(body["last_minute"]),
        alarms,
        anomalies,
        set(body["devices"]),
    )


def load_incident(incident_id: str, table: Any = None) -> Incident:  # pragma: no cover - needs AWS
    if table is None:
        import boto3

        table = boto3.resource("dynamodb").Table(os.environ["INCIDENTS_TABLE"])
    item = table.get_item(Key={"incident_id": incident_id})["Item"]
    return _incident_from_item(item)


def load_state(minute: int, s3: Any = None) -> NetworkState:  # pragma: no cover - needs AWS
    if s3 is None:
        import boto3

        s3 = boto3.client("s3")
    bucket, key = os.environ["LAKE_BUCKET"], os.environ.get("CURATED_KEY", "telemetry/curated/today.npz")
    with tempfile.NamedTemporaryFile(suffix=".npz") as fh:
        s3.download_fileobj(bucket, key, fh)
        fh.flush()
        tel = Telemetry.load(fh.name)
    return NetworkState(tel, [], [], now=minute)
