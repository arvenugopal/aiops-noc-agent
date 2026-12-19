"""Shared records that flow between the NMS, the ML pipeline and the NOC agent."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

SEVERITY_RANK = {"critical": 4, "major": 3, "minor": 2, "warning": 1, "info": 0}


@dataclass(frozen=True)
class Alarm:
    """A raw alarm as a legacy NMS raises it: one rule, one device, no context."""

    alarm_id: str
    minute: int
    device: str
    alarm_type: str
    severity: str
    source: str  # "syslog" | "snmp-threshold"
    message: str
    interface: str | None = None

    @property
    def entity(self) -> str:
        return f"{self.device}:{self.interface}" if self.interface else self.device

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Anomaly:
    """A window the ML model scored as anomalous, with the features that drove the score."""

    anomaly_id: str
    minute: int  # end of the scoring window
    entity: str  # interface key or device
    device: str
    score: float  # 0..1, higher is more anomalous
    model_version: str
    top_features: tuple[tuple[str, float], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["top_features"] = [list(t) for t in self.top_features]
        return d
