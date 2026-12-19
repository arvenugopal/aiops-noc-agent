"""Reads normalised signals back from the signals table for the correlator."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from aiops_noc.models import Alarm, Anomaly


def _minute(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() // 60)


def to_signals(items: list[dict[str, Any]], since_minute: int) -> tuple[list[Alarm], list[Anomaly]]:
    alarms: list[Alarm] = []
    anomalies: list[Anomaly] = []
    for n, it in enumerate(items):
        minute = _minute(str(it["at"]))
        if minute < since_minute:
            continue
        if it.get("kind") == "alarm":
            alarms.append(
                Alarm(
                    f"A{n:06d}",
                    minute,
                    it["device"],
                    it["alarm_type"],
                    it["severity"],
                    it["source"],
                    it.get("message", ""),
                    it.get("interface"),
                )
            )
        elif it.get("kind") == "anomaly":
            anomalies.append(
                Anomaly(
                    f"N{n:06d}",
                    minute,
                    it["entity"],
                    it["device"],
                    float(it["score"]),
                    str(it.get("model_version", "")),
                    tuple((str(f), float(z)) for f, z in it.get("top_features", [])),
                )
            )
    return alarms, anomalies


def recent_signals(table: Any, since_minute: int) -> tuple[list[Alarm], list[Anomaly]]:  # pragma: no cover - AWS
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return to_signals(items, since_minute)
