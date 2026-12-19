"""Signal ingestion Lambda.

Accepts three shapes and normalises each to an ``Alarm``:

* Kinesis Data Firehose transformation records carrying syslog lines from the collectors;
* EventBridge events for CloudWatch alarm state changes (threshold alarms on streamed counters);
* EventBridge custom events ``source = noc.anomaly`` published by the scoring function.

Normalised signals go to the signals table, where the correlator picks them up. Device-originated
text is redacted on the way in, so secrets never land in storage.
"""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import UTC, datetime
from typing import Any

from aiops_noc.agent.guardrails import redact
from aiops_noc.telemetry.nms import SYSLOG_RULES

SYSLOG_RE = re.compile(r"^(?P<ts>\S+)\s+(?P<device>[A-Za-z0-9_.-]+)\s+%(?P<code>[A-Z0-9_-]+):\s+(?P<msg>.*)$")
INTF_RE = re.compile(r"(?:Interface|on|Optics)\s*(?P<intf>(?:Hu|Te|Gi|Eth|Fo)[0-9/]+)")


def parse_syslog(line: str) -> dict[str, Any] | None:
    m = SYSLOG_RE.match(line.strip())
    if not m:
        return None
    code, msg = m["code"], redact(m["msg"])
    rule = SYSLOG_RULES.get(code)
    if rule is None:
        return {"kind": "event", "device": m["device"], "code": code, "message": msg, "at": m["ts"]}
    if code in ("LINK-3-UPDOWN", "OSPF-5-ADJCHG", "BGP-5-ADJCHANGE") and "down" not in msg.lower():
        return {"kind": "event", "device": m["device"], "code": code, "message": msg, "at": m["ts"]}
    intf = INTF_RE.search(msg)
    return {
        "kind": "alarm",
        "device": m["device"],
        "interface": intf["intf"] if intf else None,
        "alarm_type": rule[0],
        "severity": rule[1],
        "source": "syslog",
        "message": msg,
        "at": m["ts"],
    }


def from_cloudwatch(event: dict[str, Any]) -> dict[str, Any] | None:
    detail = event.get("detail", {})
    if detail.get("state", {}).get("value") != "ALARM":
        return None
    dims = {}
    for metric in detail.get("configuration", {}).get("metrics", []):
        for k, v in metric.get("metricStat", {}).get("metric", {}).get("dimensions", {}).items():
            dims[k] = v
    return {
        "kind": "alarm",
        "device": dims.get("Device", "unknown"),
        "interface": dims.get("Interface"),
        "alarm_type": detail.get("alarmName", "CloudWatchAlarm"),
        "severity": "minor",
        "source": "snmp-threshold",
        "message": detail.get("state", {}).get("reason", "")[:500],
        "at": event.get("time", datetime.now(UTC).isoformat()),
    }


def handler(event: dict[str, Any], context: Any = None, table: Any = None) -> dict[str, Any]:
    signals: list[dict[str, Any]] = []
    if "records" in event:  # Firehose transformation
        out = []
        for rec in event["records"]:
            line = base64.b64decode(rec["data"]).decode("utf-8", "replace")
            parsed = parse_syslog(line)
            if parsed:
                signals.append(parsed)
            data = base64.b64encode(json.dumps(parsed or {"raw": redact(line)}).encode() + b"\n").decode()
            out.append({"recordId": rec["recordId"], "result": "Ok", "data": data})
        _store(signals, table)
        return {"records": out}
    if event.get("source") == "aws.cloudwatch":
        sig = from_cloudwatch(event)
        if sig:
            signals.append(sig)
    elif event.get("source") == "noc.anomaly":
        signals.append({"kind": "anomaly", **event.get("detail", {})})
    _store(signals, table)
    return {"stored": len(signals)}


def _store(signals: list[dict[str, Any]], table: Any) -> None:
    if not signals:
        return
    if table is None:  # pragma: no cover - real AWS path
        import boto3

        table = boto3.resource("dynamodb").Table(os.environ["SIGNALS_TABLE"])
    with table.batch_writer() as batch:
        for s in signals:
            batch.put_item(Item={"pk": s["device"], "sk": f"{s['at']}#{s['kind']}", **json.loads(json.dumps(s))})
