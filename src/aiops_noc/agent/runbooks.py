"""The approved remediation catalogue.

The agent cannot write commands. It can only pick a runbook for a diagnosed category and fill in
the parameters the runbook asks for (device, interface, prefix), which are checked against the
topology. Every runbook carries pre-checks, post-checks, a rollback and a risk level that decides
how many approvers it needs. This is how the change board's standard changes map onto an agent.

Command syntax follows IOS XR conventions; adapt the templates to the platforms in your estate.
"""

from __future__ import annotations

from dataclasses import dataclass, field

PROTECTED_PREFIXES = ("203.0.113.53/32",)  # e.g. resolvers that must never be blackholed


@dataclass(frozen=True)
class Runbook:
    category: str
    title: str
    action_name: str
    risk: str  # "low" | "medium" | "high"
    params: tuple[str, ...]
    commands: tuple[str, ...]
    rollback: tuple[str, ...]
    prechecks: tuple[str, ...]
    postchecks: tuple[str, ...]
    follow_up: str
    blast_radius: str
    automated: bool = True  # False: advise only, a human does the work

    @property
    def approvers_required(self) -> int:
        return 2 if self.risk == "high" else 1


@dataclass(frozen=True)
class ChangeProposal:
    proposal_id: str
    incident_id: str
    category: str
    title: str
    risk: str
    devices: tuple[str, ...]
    commands: dict[str, tuple[str, ...]]
    rollback: dict[str, tuple[str, ...]]
    prechecks: tuple[str, ...]
    postchecks: tuple[str, ...]
    params: dict[str, str]
    approvers_required: int
    follow_up: str
    blast_radius: str
    evidence: tuple[str, ...] = field(default_factory=tuple)

    def canonical(self) -> dict:
        """Everything an approver signs off on. The approval is bound to the hash of this."""
        return {
            "proposal_id": self.proposal_id,
            "incident_id": self.incident_id,
            "category": self.category,
            "risk": self.risk,
            "devices": list(self.devices),
            "commands": {k: list(v) for k, v in sorted(self.commands.items())},
            "rollback": {k: list(v) for k, v in sorted(self.rollback.items())},
            "prechecks": list(self.prechecks),
            "postchecks": list(self.postchecks),
            "params": dict(sorted(self.params.items())),
        }


RUNBOOKS: dict[str, Runbook] = {
    "optic_degradation": Runbook(
        category="optic_degradation",
        title="Drain the degrading link before it fails, then replace the optic",
        action_name="ospf_cost_out",
        risk="low",
        params=("device", "interface", "peer_device", "peer_interface"),
        commands=("router ospf 1", "area 0", "interface {interface}", "cost 65535", "commit"),
        rollback=("router ospf 1", "area 0", "interface {interface}", "no cost", "commit"),
        prechecks=("redundant_path_up", "redundant_path_headroom"),
        postchecks=("drained_link_quiet", "redundant_path_not_congested"),
        follow_up="Raise a field ticket to replace the optic on {device} {interface}; restore cost after the swap.",
        blast_radius="Traffic moves to the redundant uplink; no customer impact while it has headroom.",
    ),
    "fiber_cut": Runbook(
        category="fiber_cut",
        title="Hold the cut link out of service so it cannot flap back in before the fibre is verified",
        action_name="ospf_cost_out",
        risk="low",
        params=("device", "interface", "peer_device", "peer_interface"),
        commands=("router ospf 1", "area 0", "interface {interface}", "cost 65535", "commit"),
        rollback=("router ospf 1", "area 0", "interface {interface}", "no cost", "commit"),
        prechecks=("link_is_down",),
        postchecks=(),
        follow_up="Open a carrier or field ticket for the span {device} {interface} to {peer_device} {peer_interface}, "
        "and check the redundant path's headroom: it now carries this link's traffic.",
        blast_radius="None while the link is down; it stays drained after repair until someone restores the cost.",
    ),
    "bgp_policy_change": Runbook(
        category="bgp_policy_change",
        title="Roll back the configuration commit that broke the eBGP inbound policy",
        action_name="config_rollback_last",
        risk="medium",
        params=("device",),
        commands=("rollback configuration last 1",),
        rollback=("rollback configuration last 1",),
        prechecks=("suspect_commit_is_latest",),
        postchecks=("external_traffic_restored",),
        follow_up="Review the rolled-back commit with its author before it is re-applied through change control.",
        blast_radius="One eBGP session re-converges on {device}; transit briefly shifts to the other edge.",
    ),
    "cpu_runaway": Runbook(
        category="cpu_runaway",
        title="Restart the runaway control-plane process",
        action_name="process_restart",
        risk="high",
        params=("device", "process"),
        commands=("process restart {process} location 0/RP0/CPU0",),
        rollback=(),
        prechecks=("top_process_matches", "peer_device_healthy"),
        postchecks=("cpu_recovered",),
        follow_up="Find why {process} spiked (often a polling storm); collect show tech before the evidence ages out.",
        blast_radius="Process restart on {device}; SNMP polling gaps for about a minute, forwarding unaffected.",
    ),
    "ddos_surge": Runbook(
        category="ddos_surge",
        title="Remote-triggered blackhole for the attacked destination",
        action_name="rtbh_announce",
        risk="high",
        params=("device", "prefix"),
        commands=(
            "router bgp 64512",
            "address-family ipv4 unicast",
            "network {prefix} route-policy RTBH-SIGNAL",
            "commit",
        ),
        rollback=("router bgp 64512", "address-family ipv4 unicast", "no network {prefix}", "commit"),
        prechecks=("prefix_is_host_route", "prefix_not_protected"),
        postchecks=("external_link_not_saturated",),
        follow_up="Hand to the security team; consider a scrubbing divert instead of blackhole if the target is critical.",
        blast_radius="All traffic to {prefix} is dropped upstream: the attacked host goes dark, everyone else recovers.",
    ),
    "transient_congestion": Runbook(
        category="transient_congestion",
        title="No action: short micro-burst, watch for recurrence",
        action_name="none",
        risk="low",
        params=(),
        commands=(),
        rollback=(),
        prechecks=(),
        postchecks=(),
        follow_up="If bursts on this link recur daily, review capacity.",
        blast_radius="None.",
        automated=False,
    ),
}


def build_proposal(
    proposal_id: str, incident_id: str, category: str, params: dict[str, str], evidence: tuple[str, ...]
) -> ChangeProposal | None:
    rb = RUNBOOKS.get(category)
    if rb is None or not rb.automated:
        return None
    missing = [p for p in rb.params if p not in params]
    if missing:
        raise ValueError(f"runbook {category} needs parameters {missing}")
    devices = [params["device"]]
    commands = {params["device"]: tuple(c.format(**params) for c in rb.commands)}
    rollback = {params["device"]: tuple(c.format(**params) for c in rb.rollback)}
    if rb.action_name == "ospf_cost_out" and "peer_device" in params:
        peer = {**params, "interface": params["peer_interface"]}
        devices.append(params["peer_device"])
        commands[params["peer_device"]] = tuple(c.format(**peer) for c in rb.commands)
        rollback[params["peer_device"]] = tuple(c.format(**peer) for c in rb.rollback)
    return ChangeProposal(
        proposal_id=proposal_id,
        incident_id=incident_id,
        category=category,
        title=rb.title,
        risk=rb.risk,
        devices=tuple(devices),
        commands=commands,
        rollback=rollback,
        prechecks=rb.prechecks,
        postchecks=rb.postchecks,
        params=dict(params),
        approvers_required=rb.approvers_required,
        follow_up=rb.follow_up.format(**params),
        blast_radius=rb.blast_radius.format(**params),
        evidence=evidence,
    )
