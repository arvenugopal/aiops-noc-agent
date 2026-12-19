"""Human approval for network changes.

No proposal reaches a device without people approving that exact proposal:

* the approval is bound to the SHA-256 of the proposal's canonical form, so a changed command, a
  different device or a new parameter invalidates it;
* approvers must be named people in the approver group (identity comes from the Cognito token on
  AWS); the agent's own identity can never approve;
* high-risk runbooks need two different approvers;
* requests expire (30 minutes by default), because network state moves on;
* change-freeze windows block approval entirely.

On AWS the request is a Step Functions task token: the workflow waits on ``waitForTaskToken`` until
the approval API calls ``SendTaskSuccess`` or ``SendTaskFailure``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aiops_noc.agent.decision_log import canonical, sha256
from aiops_noc.agent.runbooks import ChangeProposal

APPROVER_GROUP = "noc-approvers"


def proposal_hash(proposal: ChangeProposal) -> str:
    return sha256(canonical(proposal.canonical()))


class ApprovalError(PermissionError):
    pass


@dataclass
class ApprovalRequest:
    request_id: str
    proposal_hash: str
    incident_id: str
    risk: str
    approvers_required: int
    requested_minute: int
    expires_minute: int
    approvals: list[dict[str, Any]] = field(default_factory=list)
    rejected_by: str | None = None
    rejection_reason: str | None = None

    @property
    def status(self) -> str:
        if self.rejected_by:
            return "rejected"
        if len({a["approver"] for a in self.approvals}) >= self.approvers_required:
            return "approved"
        return "pending"

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "status": self.status}


@dataclass
class ApprovalGate:
    expiry_minutes: int = 30
    freeze_windows: list[tuple[int, int]] = field(default_factory=list)  # (start, end) minutes
    agent_identity: str = "agent:noc-agent"
    _requests: dict[str, ApprovalRequest] = field(default_factory=dict)

    def request(self, proposal: ChangeProposal, now: int) -> ApprovalRequest:
        req = ApprovalRequest(
            request_id=f"APR-{proposal.proposal_id}",
            proposal_hash=proposal_hash(proposal),
            incident_id=proposal.incident_id,
            risk=proposal.risk,
            approvers_required=proposal.approvers_required,
            requested_minute=now,
            expires_minute=now + self.expiry_minutes,
        )
        self._requests[req.request_id] = req
        return req

    def get(self, request_id: str) -> ApprovalRequest:
        if request_id not in self._requests:
            raise ApprovalError(f"unknown approval request {request_id}")
        return self._requests[request_id]

    def _check_actor(self, req: ApprovalRequest, user: str, groups: set[str], now: int, seen_hash: str) -> None:
        if not user or user == self.agent_identity or user.startswith("agent:"):
            raise ApprovalError("the agent cannot approve its own proposals")
        if APPROVER_GROUP not in groups:
            raise ApprovalError(f"{user} is not in {APPROVER_GROUP}")
        if seen_hash != req.proposal_hash:
            raise ApprovalError("approval does not match the current proposal (hash mismatch)")
        if now > req.expires_minute:
            raise ApprovalError(f"approval request {req.request_id} expired at minute {req.expires_minute}")
        if req.status != "pending":
            raise ApprovalError(f"request is already {req.status}")

    def approve(
        self, request_id: str, user: str, groups: set[str], now: int, seen_hash: str, comment: str = ""
    ) -> ApprovalRequest:
        req = self.get(request_id)
        self._check_actor(req, user, groups, now, seen_hash)
        if any(start <= now < end for start, end in self.freeze_windows):
            raise ApprovalError("change freeze in effect; approvals are blocked")
        if any(a["approver"] == user for a in req.approvals):
            raise ApprovalError(f"{user} already approved; a second, different approver is required")
        req.approvals.append({"approver": user, "minute": now, "comment": comment})
        return req

    def reject(
        self, request_id: str, user: str, groups: set[str], now: int, seen_hash: str, reason: str
    ) -> ApprovalRequest:
        req = self.get(request_id)
        self._check_actor(req, user, groups, now, seen_hash)
        req.rejected_by, req.rejection_reason = user, reason
        return req
