"""A legacy threshold NMS: turns telemetry and syslog into the raw alarm stream a NOC receives today.

This is the baseline the case study improves on. Each rule fires independently, so a single fibre
cut produces link-down, OSPF and high-utilisation alarms on four or five devices at once.
"""

from __future__ import annotations

import numpy as np

from aiops_noc.models import Alarm
from aiops_noc.telemetry.simulator import IF_FEATURES, Telemetry

SYSLOG_RULES: dict[str, tuple[str, str]] = {
    # syslog code -> (alarm type, severity); "down" variants are filtered on message text below.
    "LINK-3-UPDOWN": ("LinkDown", "critical"),
    "OSPF-5-ADJCHG": ("OspfNeighborDown", "major"),
    "BGP-5-ADJCHANGE": ("BgpPeerDown", "major"),
    "BGP-4-PREFIX_DROP": ("BgpPrefixDrop", "major"),
    "PKT_INFRA-FM-4-FAULT_MINOR": ("OpticsRxLow", "minor"),
    "SYS-3-CPUHOG": ("CpuHog", "warning"),
}

THRESHOLD_RULES: tuple[tuple[str, str, float, str], ...] = (
    # (feature, alarm type, threshold, severity); must hold 3 consecutive minutes
    ("util", "HighUtilization", 0.90, "minor"),
    ("discards", "OutputDrops", 100.0, "minor"),
    ("crc", "CrcErrors", 50.0, "major"),
)


def _episodes(mask: np.ndarray, hold: int = 3) -> list[int]:
    """Minutes at which a condition has held for ``hold`` minutes after being false."""
    starts, run = [], 0
    for m, v in enumerate(mask):
        run = run + 1 if v else 0
        if run == hold:
            starts.append(m)
    return starts


def raise_alarms(tel: Telemetry) -> list[Alarm]:
    alarms: list[Alarm] = []

    def add(minute: int, device: str, kind: str, sev: str, source: str, msg: str, intf: str | None) -> None:
        alarms.append(Alarm(f"A{len(alarms) + 1:05d}", minute, device, kind, sev, source, msg, intf))

    for ev in tel.events:
        rule = SYSLOG_RULES.get(ev.code)
        if rule is None:
            continue
        if ev.code in ("LINK-3-UPDOWN", "OSPF-5-ADJCHG", "BGP-5-ADJCHANGE") and "down" not in ev.message.lower():
            continue
        add(ev.minute, ev.device, rule[0], rule[1], "syslog", ev.to_line(), ev.interface)

    for intf in tel.topology.interfaces:
        for feature, kind, threshold, sev in THRESHOLD_RULES:
            series = tel.interface_series(intf.key, feature)
            for m in _episodes(series > threshold):
                add(
                    m,
                    intf.device,
                    kind,
                    sev,
                    "snmp-threshold",
                    f"{kind} on {intf.key}: {feature}={series[m]:.2f} above {threshold} for 3 min",
                    intf.name,
                )
    for device in tel.topology.device_list:
        cpu = tel.device_series(device, "cpu")
        for m in _episodes(cpu > 90):
            add(m, device, "HighCpu", "major", "snmp-threshold", f"HighCpu on {device}: {cpu[m]:.0f}%", None)

    alarms.sort(key=lambda a: (a.minute, a.device, a.alarm_type))
    return alarms


__all__ = ["raise_alarms", "IF_FEATURES"]
