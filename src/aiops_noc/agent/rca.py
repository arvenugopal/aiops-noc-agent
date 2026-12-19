"""Deterministic root-cause analysis over the evidence the agent collected.

The language model is good at deciding what to look at next and at explaining a finding to a
person. It is not trusted to decide the root cause alone. This module turns evidence into ranked,
scored hypotheses with explicit rules a network engineer can review; the agent's final answer must
match one of them or it is overridden.

Rules, in plain terms:

* optic degradation: receive power on an interface fell by 2 dB or more while it was still up
  (CRC errors and model anomalies on optics features raise confidence);
* fibre cut: the interface went hard down with stable optics before the drop;
* BGP policy error: an eBGP reset or prefix drop on an edge within 15 minutes after a config commit
  on the same device;
* CPU runaway: device CPU above 85% with OSPF adjacencies flapping around that device;
* DDoS: an external interface saturated with heavy drops and no config change behind it;
* transient congestion: only short utilisation or drop alarms on internal links, nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aiops_noc.agent.correlate import Incident
from aiops_noc.telemetry.topology import Topology

OPTICS_FEATURES = {"rx_drop_db", "rx_slope", "crc_log"}


@dataclass
class Evidence:
    eid: str
    tool: str
    args: dict[str, Any]
    result: dict[str, Any]


@dataclass
class Hypothesis:
    category: str
    root_entity: str
    confidence: float
    evidence: list[str] = field(default_factory=list)
    params: dict[str, str] = field(default_factory=dict)
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "root_entity": self.root_entity,
            "confidence": round(self.confidence, 2),
            "evidence": self.evidence,
            "rationale": self.rationale,
        }


def _by_tool(ledger: list[Evidence], tool: str, key: str) -> dict[str, Evidence]:
    return {e.result[key]: e for e in ledger if e.tool == tool and key in e.result}


def _link_params(topology: Topology, key: str) -> dict[str, str]:
    intf = topology.interface(key)
    return {
        "device": intf.device,
        "interface": intf.name,
        "peer_device": intf.peer_device,
        "peer_interface": intf.peer_interface,
    }


def diagnose(incident: Incident, ledger: list[Evidence], topology: Topology) -> list[Hypothesis]:
    metrics = _by_tool(ledger, "interface_metrics", "interface")
    health = _by_tool(ledger, "device_health", "device")
    changes = _by_tool(ledger, "recent_changes", "device")
    talkers = _by_tool(ledger, "top_talkers", "interface")
    signals_eid = next((e.eid for e in ledger if e.tool == "incident_signals"), None)
    sig = [signals_eid] if signals_eid else []
    out: list[Hypothesis] = []
    seen_links: set[str] = set()

    anomaly_features: dict[str, set[str]] = {}
    for a in incident.anomalies:
        anomaly_features.setdefault(a.entity, set()).update(f for f, _ in a.top_features)
    link_down = {a.entity for a in incident.alarms if a.alarm_type == "LinkDown"}

    # Optics first: a link that failed after its receive power decayed is a failing optic, not a cut,
    # whichever end the agent happened to look at first.
    ordered = sorted(metrics.items(), key=lambda kv: kv[1].result["rx_drop_db"] < 2.0)
    for key, ev in ordered:
        m = ev.result
        if m["external"]:
            continue
        link_id = topology.link_of(key).link_id
        if m["rx_drop_db"] >= 2.0:
            conf = (
                0.75
                + (0.1 if m["crc_per_min_max"] > 20 else 0)
                + (0.05 if anomaly_features.get(key, set()) & OPTICS_FEATURES else 0)
            )
            state = "and has since failed" if not m["currently_up"] else "while still up"
            out.append(
                Hypothesis(
                    "optic_degradation",
                    key,
                    min(conf, 0.95),
                    sig + [ev.eid],
                    _link_params(topology, key),
                    f"Receive power on {key} fell {m['rx_drop_db']} dB {state}; "
                    f"CRC peaked at {m['crc_per_min_max']:.0f}/min.",
                )
            )
            seen_links.add(link_id)
        elif m["down_minutes"] > 0 and link_id not in seen_links:
            peer = topology.peer_interface(key)
            both = peer is not None and peer.key in link_down and key in link_down
            out.append(
                Hypothesis(
                    "fiber_cut",
                    link_id,
                    0.9 if both else 0.8,
                    sig + [ev.eid],
                    _link_params(topology, key),
                    f"{link_id} went hard down with stable optics before the drop"
                    + ("; both ends reported link down." if both else "."),
                )
            )
            seen_links.add(link_id)

    bgp_alarms = [a for a in incident.alarms if a.alarm_type in ("BgpPeerDown", "BgpPrefixDrop")]
    for device in sorted({a.device for a in bgp_alarms}):
        first = min(a.minute for a in bgp_alarms if a.device == device)
        ch = changes.get(device)
        commits = [c for c in (ch.result["changes"] if ch else []) if 0 <= first - c["minute"] <= 15]
        if commits:
            out.append(
                Hypothesis(
                    "bgp_policy_change",
                    device,
                    0.9,
                    sig + [ch.eid] if ch else sig,
                    {"device": device},
                    f"A config commit on {device} at minute {commits[-1]['minute']} was followed "
                    f"{first - commits[-1]['minute']} min later by an eBGP reset and prefix drop.",
                )
            )
        else:
            out.append(
                Hypothesis(
                    "bgp_peer_issue",
                    device,
                    0.5,
                    sig,
                    {"device": device},
                    f"eBGP instability on {device} with no local change found.",
                )
            )

    ospf_by_device: dict[str, int] = {}
    for alarm in incident.alarms:
        if alarm.alarm_type == "OspfNeighborDown":
            ospf_by_device[alarm.device] = ospf_by_device.get(alarm.device, 0) + 1
            nbr = topology.interface(alarm.entity).peer_device if alarm.interface else None
            if nbr:
                ospf_by_device[nbr] = ospf_by_device.get(nbr, 0) + 1
    for device, ev in health.items():
        h = ev.result
        if h["cpu_avg_5m"] > 85 and h["cpu_max_15m"] > 90:
            flaps = ospf_by_device.get(device, 0)
            out.append(
                Hypothesis(
                    "cpu_runaway",
                    device,
                    min(0.7 + (0.15 if flaps >= 2 else 0) + (0.05 if h["top_process"] else 0), 0.95),
                    sig + [ev.eid],
                    {"device": device, "process": h["top_process"] or "unknown"},
                    f"{device} CPU averaged {h['cpu_avg_5m']}% over 5 min (top process {h['top_process']}); "
                    f"{flaps} OSPF adjacency drops touch this device.",
                )
            )

    for key, ev in metrics.items():
        m = ev.result
        device = key.split(":")[0]
        recent = changes.get(device)
        if m["external"] and m["util_max"] >= 0.95 and m["discards_per_min_max"] > 500:
            if recent and recent.result["changes"]:
                continue
            t = talkers.get(key)
            prefix = t.result["dominant_destination"] if t else None
            ids = sig + [ev.eid] + ([t.eid] if t else [])
            out.append(
                Hypothesis(
                    "ddos_surge",
                    key,
                    0.85 if prefix else 0.75,
                    ids,
                    {"device": device, "prefix": prefix or ""},
                    f"{key} saturated at {m['util_max']:.0%} with {m['discards_per_min_max']:.0f} drops/min; "
                    f"dominant destination {prefix or 'unknown'}.",
                )
            )

    if not out:
        kinds = {a.alarm_type for a in incident.alarms}
        if kinds and kinds <= {"HighUtilization", "OutputDrops"} and incident.last_minute - incident.opened_minute < 10:
            out.append(
                Hypothesis(
                    "transient_congestion",
                    sorted(incident.entities)[0],
                    0.6,
                    sig,
                    {},
                    "Short utilisation alarm on an internal link with no errors, state change or anomaly.",
                )
            )
        else:
            out.append(
                Hypothesis(
                    "unknown",
                    sorted(incident.entities)[0] if incident.entities else "",
                    0.3,
                    sig,
                    {},
                    "Evidence does not match a known pattern; needs an engineer.",
                )
            )
    out.sort(key=lambda h: -h.confidence)
    return out
