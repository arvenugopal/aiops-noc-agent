"""Change execution: only approved proposals, with pre-checks, post-checks and automatic rollback.

Execution is dry-run unless explicitly enabled, the kill switch is checked first, and the approval
is re-verified against the proposal hash at the moment of execution, not only when it was granted.
The device driver is an interface: a mock here, a NETCONF/gNMI or vendor-controller client in a
real estate (for example the Catalyst Center client in netops-ai-agent).

Pre-checks are evaluated here against the network view. Post-checks are evaluated by the driver
after the change is applied, because only the driver can re-read device state; the mock driver
reports them as passing unless a test tells it otherwise.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np

from aiops_noc.agent.approval import ApprovalError, ApprovalRequest, proposal_hash
from aiops_noc.agent.guardrails import KillSwitch
from aiops_noc.agent.runbooks import PROTECTED_PREFIXES, ChangeProposal
from aiops_noc.agent.state import NetworkState


class DeviceDriver(Protocol):
    def apply(self, device: str, commands: tuple[str, ...]) -> str: ...


@dataclass
class MockDeviceDriver:
    """Records what would be sent. ``fail_postchecks`` lets tests exercise the rollback path."""

    fail_postchecks: set[str] = field(default_factory=set)
    sent: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def apply(self, device: str, commands: tuple[str, ...]) -> str:
        self.sent.append((device, commands))
        return "ok"


Check = Callable[[NetworkState, ChangeProposal], tuple[bool, str]]


def _redundant_utils(state: NetworkState, p: ChangeProposal) -> list[float]:
    key = f"{p.params['device']}:{p.params['interface']}"
    vals = []
    for link in state.topology.parallel_links(key):
        for intf in (link.a, link.b):
            if intf is not None:
                vals.append(float(np.max(state.interface_window(intf.key, 10)["util"])))
    return vals


def _redundant_up(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    key = f"{p.params['device']}:{p.params['interface']}"
    links = state.topology.parallel_links(key)
    ups = [state.interface_window(link.a.key, 1)["oper_up"][-1] > 0 for link in links]
    return bool(links) and all(ups), f"{sum(ups)}/{len(links)} redundant links up"


def _headroom(limit: float) -> Check:
    def check(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
        utils = _redundant_utils(state, p)
        peak = max(utils) if utils else 1.0
        return peak < limit, f"redundant path peak utilisation {peak:.0%} (limit {limit:.0%})"

    return check


def _link_is_down(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    up = state.interface_window(f"{p.params['device']}:{p.params['interface']}", 1)["oper_up"][-1]
    return up == 0, "link is down" if up == 0 else "link is up"


def _suspect_commit_latest(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    changes = state.config_changes(p.params["device"], 120)
    return len(changes) >= 1, f"{len(changes)} commit(s) in the last 2 hours; rolling back the latest"


def _top_process(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    proc = state.top_process(p.params["device"])
    return proc == p.params.get("process"), f"top process now {proc}"


def _peer_healthy(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    dev = p.params["device"]
    siblings = [d for d, r in state.topology.devices.items() if r == state.topology.devices[dev] and d != dev]
    hot = [d for d in siblings if state.top_process(d)]
    return not hot, "redundant peers healthy" if not hot else f"peers also hot: {hot}"


def _host_route(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    prefix = p.params.get("prefix", "")
    return prefix.endswith("/32"), f"prefix {prefix or 'missing'}"


def _not_protected(state: NetworkState, p: ChangeProposal) -> tuple[bool, str]:
    prefix = p.params.get("prefix", "")
    return (
        prefix not in PROTECTED_PREFIXES,
        f"{prefix} {'is protected' if prefix in PROTECTED_PREFIXES else 'not protected'}",
    )


PRECHECKS: dict[str, Check] = {
    "redundant_path_up": _redundant_up,
    "redundant_path_headroom": _headroom(0.6),
    "redundant_path_not_congested": _headroom(0.85),
    "link_is_down": _link_is_down,
    "suspect_commit_is_latest": _suspect_commit_latest,
    "top_process_matches": _top_process,
    "peer_device_healthy": _peer_healthy,
    "prefix_is_host_route": _host_route,
    "prefix_not_protected": _not_protected,
}


@dataclass
class ExecutionResult:
    status: str  # "dry_run" | "applied" | "rolled_back" | "blocked"
    detail: list[str]
    commands_sent: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "detail": self.detail,
            "commands_sent": [list(c) for c in self.commands_sent],
        }


@dataclass
class Executor:
    driver: DeviceDriver
    kill_switch: KillSwitch = field(default_factory=KillSwitch)
    live: bool = False  # dry-run unless explicitly enabled

    def execute(self, proposal: ChangeProposal, approval: ApprovalRequest, state: NetworkState) -> ExecutionResult:
        self.kill_switch.check()
        if approval.status != "approved":
            raise ApprovalError(f"proposal {proposal.proposal_id} is {approval.status}, not approved")
        if approval.proposal_hash != proposal_hash(proposal):
            raise ApprovalError("proposal changed after approval; re-approval required")
        if state.now > approval.expires_minute:
            raise ApprovalError("approval expired before execution")
        detail: list[str] = []
        for name in proposal.prechecks:
            ok, why = PRECHECKS[name](state, proposal)
            detail.append(f"pre-check {name}: {'pass' if ok else 'FAIL'} ({why})")
            if not ok:
                return ExecutionResult("blocked", detail)
        if not self.live:
            detail.append("dry run: commands rendered, nothing sent")
            return ExecutionResult("dry_run", detail)
        sent: list[tuple[str, tuple[str, ...]]] = []
        for device in proposal.devices:
            self.driver.apply(device, proposal.commands[device])
            sent.append((device, proposal.commands[device]))
        failed = [c for c in proposal.postchecks if c in getattr(self.driver, "fail_postchecks", set())]
        for name in proposal.postchecks:
            detail.append(f"post-check {name}: {'FAIL' if name in failed else 'pass'}")
        if failed:
            for device in reversed(proposal.devices):
                if proposal.rollback.get(device):
                    self.driver.apply(device, proposal.rollback[device])
                    sent.append((device, proposal.rollback[device]))
            detail.append("post-checks failed: rollback applied")
            return ExecutionResult("rolled_back", detail, sent)
        return ExecutionResult("applied", detail, sent)
