"""Read-only investigation tools.

Every tool validates its arguments, reads only up to ``now``, returns plain facts, and has no write
path to any device. The same specs are published to the AgentCore Gateway as MCP tools, so the
in-process and hosted agents see an identical tool surface.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from aiops_noc.agent.correlate import Incident
from aiops_noc.agent.guardrails import GuardrailViolation, screen_device_text
from aiops_noc.agent.runbooks import RUNBOOKS
from aiops_noc.agent.state import NetworkState


class ToolError(GuardrailViolation):
    pass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: dict[str, type]
    required: tuple[str, ...]
    fn: Callable[..., dict[str, Any]]

    def schema(self) -> dict[str, Any]:
        types = {str: "string", int: "integer"}
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": {k: {"type": types[v]} for k, v in self.params.items()},
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        }


class Toolbox:
    def __init__(self, state: NetworkState, incident: Incident) -> None:
        self.state, self.incident = state, incident
        self.flagged_text = 0
        self.specs: dict[str, ToolSpec] = {
            s.name: s
            for s in (
                ToolSpec(
                    "incident_signals",
                    "Alarms and model anomalies grouped into this incident.",
                    {},
                    (),
                    self._incident_signals,
                ),
                ToolSpec(
                    "interface_metrics",
                    "Utilisation, errors, drops, optics and state for one interface.",
                    {"interface": str, "minutes": int},
                    ("interface",),
                    self._interface_metrics,
                ),
                ToolSpec(
                    "device_health",
                    "Control-plane CPU and top process for a device.",
                    {"device": str},
                    ("device",),
                    self._device_health,
                ),
                ToolSpec(
                    "recent_changes",
                    "Configuration commits on a device in the lookback window.",
                    {"device": str, "lookback": int},
                    ("device",),
                    self._recent_changes,
                ),
                ToolSpec(
                    "syslog",
                    "Recent syslog lines from a device (redacted, screened).",
                    {"device": str, "minutes": int},
                    ("device",),
                    self._syslog,
                ),
                ToolSpec(
                    "neighbors",
                    "Directly connected managed devices.",
                    {"device": str},
                    ("device",),
                    self._neighbors,
                ),
                ToolSpec(
                    "top_talkers",
                    "Dominant destination prefix on a saturated interface.",
                    {"interface": str},
                    ("interface",),
                    self._top_talkers,
                ),
                ToolSpec(
                    "runbook",
                    "Approved remediation runbook for a root cause category.",
                    {"category": str},
                    ("category",),
                    self._runbook,
                ),
            )
        }

    # ------------------------------------------------------------------ dispatch
    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        spec = self.specs.get(name)
        if spec is None:
            raise ToolError(f"unknown tool '{name}'")
        unknown = set(args) - set(spec.params)
        if unknown:
            raise ToolError(f"unexpected arguments for {name}: {sorted(unknown)}")
        for req in spec.required:
            if req not in args:
                raise ToolError(f"{name} needs '{req}'")
        for k, v in args.items():
            if not isinstance(v, spec.params[k]) or isinstance(v, bool):
                raise ToolError(f"{name}.{k} must be {spec.params[k].__name__}")
        return spec.fn(**args)

    def _device(self, device: str) -> str:
        if device not in self.state.topology.devices:
            raise ToolError(f"unknown device '{device}'")
        return device

    def _interface(self, key: str) -> str:
        if key not in self.state.topology.interface_index:
            raise ToolError(f"unknown interface '{key}' (use device:interface)")
        return key

    # ------------------------------------------------------------------ tools
    def _incident_signals(self) -> dict[str, Any]:
        inc = self.incident
        return {
            **inc.summary(),
            "alarms": [
                {
                    "id": a.alarm_id,
                    "minute": a.minute,
                    "entity": a.entity,
                    "type": a.alarm_type,
                    "severity": a.severity,
                }
                for a in inc.alarms
                if a.minute <= self.state.now
            ][:40],
            "anomalies": [
                {
                    "id": a.anomaly_id,
                    "minute": a.minute,
                    "entity": a.entity,
                    "score": a.score,
                    "top_features": [f for f, _ in a.top_features],
                }
                for a in inc.anomalies
                if a.minute <= self.state.now
            ][:40],
        }

    def _interface_metrics(self, interface: str, minutes: int = 30) -> dict[str, Any]:
        key = self._interface(interface)
        minutes = max(5, min(minutes, 180))
        w = self.state.interface_window(key, minutes)
        rx = np.array(w["rx_dbm"])
        up = np.array(w["oper_up"])
        rx_up = rx[up > 0] if (up > 0).any() else rx
        return {
            "interface": key,
            "external": self.state.topology.interface(key).external,
            "peer": f"{self.state.topology.interface(key).peer_device}",
            "util_last": w["util"][-1],
            "util_max": max(w["util"]),
            "crc_per_min_max": max(w["crc"]),
            "discards_per_min_max": max(w["discards"]),
            "rx_dbm_first": round(float(rx_up[0]), 2),
            "rx_dbm_last_up": round(float(rx_up[-1]), 2),
            "rx_trend_db": round(float(rx_up[-1] - rx_up[0]), 2),
            # Healthy level (90th percentile while up) minus the worst level while up: robust to the
            # link failing, being repaired, or the window starting mid-decay.
            "rx_drop_db": round(float(np.percentile(rx_up, 90) - rx_up.min()), 2),
            "down_minutes": int((up == 0).sum()),
            "currently_up": bool(up[-1] > 0),
        }

    def _device_health(self, device: str) -> dict[str, Any]:
        dev = self._device(device)
        cpu = self.state.device_cpu(dev, 15)
        return {
            "device": dev,
            "role": self.state.topology.devices[dev],
            "cpu_avg_5m": round(float(np.mean(cpu[-5:])), 1),
            "cpu_avg_15m": round(float(np.mean(cpu)), 1),
            "cpu_max_15m": max(cpu),
            "top_process": self.state.top_process(dev),
        }

    def _recent_changes(self, device: str, lookback: int = 60) -> dict[str, Any]:
        dev = self._device(device)
        changes = self.state.config_changes(dev, max(5, min(lookback, 720)))
        return {
            "device": dev,
            "changes": [{"minute": e.minute, "text": screen_device_text(e.message)[0]} for e in changes],
        }

    def _syslog(self, device: str, minutes: int = 30) -> dict[str, Any]:
        dev = self._device(device)
        lines = []
        for e in self.state.syslog(dev, self.state.now - max(5, min(minutes, 240)))[-25:]:
            text, flagged = screen_device_text(e.to_line())
            self.flagged_text += int(flagged)
            lines.append(text)
        return {"device": dev, "lines": lines, "untrusted": True}

    def _neighbors(self, device: str) -> dict[str, Any]:
        dev = self._device(device)
        return {"device": dev, "neighbors": sorted(self.state.topology.neighbors(dev))}

    def _top_talkers(self, interface: str) -> dict[str, Any]:
        key = self._interface(interface)
        return {"interface": key, "dominant_destination": self.state.top_talker(key)}

    def _runbook(self, category: str) -> dict[str, Any]:
        rb = RUNBOOKS.get(category)
        if rb is None:
            raise ToolError(f"no runbook for '{category}'")
        return {"category": category, "title": rb.title, "risk": rb.risk, "action": rb.action_name}
