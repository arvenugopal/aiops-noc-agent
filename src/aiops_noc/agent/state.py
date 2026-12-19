"""The agent's read-only view of the network at a point in time.

Locally this wraps the simulator's telemetry; on AWS the same interface is backed by the telemetry
lake (S3 and Athena), the alarm table and the config archive. The ``now`` cut-off matters: the
agent can never read a counter or a syslog line from after the moment it is reasoning about, which
keeps replays and evaluations honest.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from aiops_noc.models import Alarm, Anomaly
from aiops_noc.telemetry.simulator import SyslogEvent, Telemetry

# Synthetic device facts the simulator does not model as time series. Values are illustrative.
TOP_PROCESS_WHEN_HOT = "snmpd"
DOC_PREFIX_UNDER_ATTACK = "203.0.113.10/32"  # RFC 5737 documentation range


@dataclass
class NetworkState:
    telemetry: Telemetry
    alarms: list[Alarm]
    anomalies: list[Anomaly]
    now: int
    running_config: dict[str, str] = field(default_factory=dict)

    @property
    def topology(self):  # noqa: ANN201 - convenience passthrough
        return self.telemetry.topology

    def at(self, minute: int) -> NetworkState:
        return NetworkState(self.telemetry, self.alarms, self.anomalies, minute, self.running_config)

    def interface_window(self, key: str, minutes: int) -> dict[str, list[float]]:
        start = max(0, self.now - minutes)
        out = {}
        for feature in ("util", "crc", "discards", "rx_dbm", "oper_up"):
            series = self.telemetry.interface_series(key, feature)[start : self.now + 1]
            out[feature] = [round(float(v), 3) for v in series]
        return out

    def device_cpu(self, device: str, minutes: int) -> list[float]:
        start = max(0, self.now - minutes)
        return [round(float(v), 1) for v in self.telemetry.device_series(device, "cpu")[start : self.now + 1]]

    def syslog(self, device: str, start: int, end: int | None = None) -> list[SyslogEvent]:
        end = min(self.now + 1, end if end is not None else self.now + 1)
        return [e for e in self.telemetry.events if e.device == device and start <= e.minute < end]

    def config_changes(self, device: str, lookback: int) -> list[SyslogEvent]:
        return [e for e in self.syslog(device, self.now - lookback) if "CONFIG" in e.code]

    def top_process(self, device: str) -> str | None:
        cpu = self.device_cpu(device, 5)
        return TOP_PROCESS_WHEN_HOT if cpu and float(np.mean(cpu)) > 85 else None

    def top_talker(self, key: str) -> str | None:
        window = self.interface_window(key, 5)
        return DOC_PREFIX_UNDER_ATTACK if window["util"] and min(window["util"]) > 0.95 else None
