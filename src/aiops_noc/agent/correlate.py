"""Alarm and anomaly correlation: many signals in, few incidents out.

Signals join an open incident when they arrive within the correlation window of its last signal
and touch a device within one hop of a device already in it. That is the rule a senior NOC
engineer applies by eye ("all of this is the core1 to agg3 link going down"), written down so it
is consistent at 03:00 and auditable afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aiops_noc.models import SEVERITY_RANK, Alarm, Anomaly
from aiops_noc.telemetry.topology import Topology


@dataclass
class Incident:
    incident_id: str
    opened_minute: int
    last_minute: int
    alarms: list[Alarm] = field(default_factory=list)
    anomalies: list[Anomaly] = field(default_factory=list)
    devices: set[str] = field(default_factory=set)

    @property
    def signal_count(self) -> int:
        return len(self.alarms) + len(self.anomalies)

    @property
    def severity(self) -> str:
        ranks = [SEVERITY_RANK[a.severity] for a in self.alarms]
        if self.anomalies:
            ranks.append(
                SEVERITY_RANK["major"] if max(a.score for a in self.anomalies) > 0.7 else SEVERITY_RANK["minor"]
            )
        top = max(ranks) if ranks else 0
        return next(k for k, v in SEVERITY_RANK.items() if v == top)

    @property
    def entities(self) -> set[str]:
        return {a.entity for a in self.alarms} | {a.entity for a in self.anomalies}

    def until(self, now: int) -> Incident:
        """The incident as it looked at minute ``now``: no signal from the future."""
        alarms = [a for a in self.alarms if a.minute <= now]
        anomalies = [a for a in self.anomalies if a.minute <= now]
        minutes = [a.minute for a in alarms] + [a.minute for a in anomalies]
        return Incident(
            self.incident_id,
            self.opened_minute,
            max(minutes) if minutes else self.opened_minute,
            alarms,
            anomalies,
            {a.device for a in alarms} | {a.device for a in anomalies},
        )

    def summary(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "opened_minute": self.opened_minute,
            "last_minute": self.last_minute,
            "severity": self.severity,
            "devices": sorted(self.devices),
            "alarm_count": len(self.alarms),
            "anomaly_count": len(self.anomalies),
            "alarm_types": sorted({a.alarm_type for a in self.alarms}),
        }


@dataclass(frozen=True)
class CorrelationPolicy:
    window_min: int = 15
    max_hops: int = 1
    persistence_min: int = 6  # an anomaly must repeat on the same entity within this many minutes
    strong_score: float = 0.70  # ... unless its score is this high, or an alarm backs it up


def confirmed_anomalies(alarms: list[Alarm], anomalies: list[Anomaly], policy: CorrelationPolicy) -> list[Anomaly]:
    """Drop one-off anomaly windows, the main source of model noise.

    An anomaly is kept if the same entity was also anomalous in the previous few minutes, if its
    score is very high, or if an alarm on the same device arrived within the correlation window.
    Only past signals are used, so the rule works the same way live as in a replay.
    """
    by_entity: dict[str, list[int]] = {}
    for a in anomalies:
        by_entity.setdefault(a.entity, []).append(a.minute)
    alarm_minutes: dict[str, list[int]] = {}
    for al in alarms:
        alarm_minutes.setdefault(al.device, []).append(al.minute)
    kept = []
    for a in anomalies:
        repeated = any(0 < a.minute - m <= policy.persistence_min for m in by_entity[a.entity])
        backed = any(abs(a.minute - m) <= policy.window_min for m in alarm_minutes.get(a.device, []))
        if repeated or backed or a.score >= policy.strong_score:
            kept.append(a)
    return kept


def correlate(
    topology: Topology,
    alarms: list[Alarm],
    anomalies: list[Anomaly],
    policy: CorrelationPolicy | None = None,
) -> list[Incident]:
    policy = policy or CorrelationPolicy()
    anomalies = confirmed_anomalies(alarms, anomalies, policy)
    signals: list[tuple[int, str, Alarm | Anomaly]] = [(a.minute, a.device, a) for a in alarms]
    signals += [(a.minute, a.device, a) for a in anomalies]
    signals.sort(key=lambda s: (s[0], s[1]))
    incidents: list[Incident] = []
    for minute, device, sig in signals:
        target = None
        for inc in reversed(incidents):
            if minute - inc.last_minute > policy.window_min:
                continue
            if any(topology.related(device, d, policy.max_hops) for d in inc.devices):
                target = inc
                break
        if target is None:
            target = Incident(f"INC-{len(incidents) + 1:04d}", minute, minute)
            incidents.append(target)
        target.last_minute = max(target.last_minute, minute)
        target.devices.add(device)
        if isinstance(sig, Alarm):
            target.alarms.append(sig)
        else:
            target.anomalies.append(sig)
    return incidents


def escalation_minute(incident: Incident, investigated_at: int, min_new_entities: int = 2) -> int | None:
    """When an incident grows after it was investigated, return the minute to look again.

    A short burst can open an incident minutes before a real fault next door joins it. Looking once
    would leave the first, wrong diagnosis in place, so the correlator asks for a fresh investigation
    when signals on new entities arrive, or a more severe alarm does.
    """
    before = incident.until(investigated_at)
    seen = before.entities
    sev = before.severity
    new_entities: list[tuple[int, str]] = sorted(
        {(a.minute, a.entity) for a in incident.alarms + incident.anomalies if a.minute > investigated_at}
    )
    fresh: list[str] = []
    for minute, ent in new_entities:
        if ent not in seen and ent not in fresh:
            fresh.append(ent)
        if len(fresh) >= min_new_entities:
            return minute
    for a in incident.alarms:
        if a.minute > investigated_at and SEVERITY_RANK[a.severity] > SEVERITY_RANK[sev]:
            return a.minute
    return None


def noise_reduction(alarm_count: int, incidents: list[Incident]) -> float:
    """Share of raw alarms an engineer no longer has to look at one by one."""
    if alarm_count == 0:
        return 0.0
    return round(1 - len(incidents) / alarm_count, 4)
