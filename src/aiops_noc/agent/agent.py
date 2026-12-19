"""The NOC agent loop: investigate, diagnose, propose. Never change the network on its own.

    signals ──> reasoner proposes a step ──> code validates ──> read-only tool ──> evidence E1..En
                       ^                                                              |
                       └──────────────── hypotheses recomputed by rules <─────────────┘
    final answer ──> checked against rule-based hypotheses ──> runbook proposal ──> human approval

Stop conditions: the reasoner concludes, a budget is exhausted, malformed replies exceed the limit,
or the kill switch is engaged. Every turn is written to the decision log before it takes effect.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from aiops_noc.agent.approval import proposal_hash
from aiops_noc.agent.correlate import Incident
from aiops_noc.agent.decision_log import DecisionLog
from aiops_noc.agent.guardrails import Budget, BudgetExceeded, KillSwitch
from aiops_noc.agent.llm import ModelReply, Reasoner
from aiops_noc.agent.rca import Evidence, Hypothesis, diagnose
from aiops_noc.agent.runbooks import ChangeProposal, build_proposal
from aiops_noc.agent.state import NetworkState
from aiops_noc.agent.tools import Toolbox, ToolError

PROPOSAL_MIN_CONFIDENCE = 0.7
ALLOWED_ROOT_CAUSES = {
    "optic_degradation",
    "fiber_cut",
    "bgp_policy_change",
    "cpu_runaway",
    "ddos_surge",
    "transient_congestion",
    "bgp_peer_issue",
    "unknown",
}


class ToolRunner(Protocol):
    specs: dict[str, Any]

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]: ...


@dataclass
class IncidentReport:
    incident_id: str
    minute: int
    root_cause: str
    root_entity: str
    confidence: float
    summary: str
    evidence: list[str]
    hypotheses: list[dict[str, Any]]
    proposal: ChangeProposal | None
    proposal_hash: str | None
    notes: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    reasoner: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "minute": self.minute,
            "root_cause": self.root_cause,
            "root_entity": self.root_entity,
            "confidence": self.confidence,
            "summary": self.summary,
            "evidence": self.evidence,
            "hypotheses": self.hypotheses,
            "proposal": self.proposal.canonical() if self.proposal else None,
            "proposal_title": self.proposal.title if self.proposal else None,
            "proposal_hash": self.proposal_hash,
            "notes": self.notes,
            "usage": self.usage,
            "reasoner": self.reasoner,
        }


@dataclass
class NocAgent:
    reasoner: Reasoner
    log: DecisionLog
    kill_switch: KillSwitch = field(default_factory=KillSwitch)
    budget_factory: Callable[[], Budget] = Budget
    max_turns: int = 14
    max_malformed: int = 2

    def investigate(self, incident: Incident, state: NetworkState, tools: ToolRunner | None = None) -> IncidentReport:
        self.kill_switch.check()
        inc = incident.until(state.now)
        toolbox: ToolRunner = tools or Toolbox(state, inc)
        budget = self.budget_factory()
        ledger: list[Evidence] = []
        notes: list[str] = []
        final: dict[str, Any] | None = None
        malformed = 0
        self.log.append(inc.incident_id, "incident_opened", {"minute": state.now, **inc.summary()})

        hypotheses: list[Hypothesis] = []
        for _turn in range(self.max_turns):
            self.kill_switch.check()
            hypotheses = diagnose(inc, ledger, state.topology)
            context = {
                "incident": inc.summary(),
                "tools": sorted(toolbox.specs),
                "evidence": [{"id": e.eid, "tool": e.tool, "args": e.args, "result": e.result} for e in ledger],
                "hypotheses": [h.to_dict() for h in hypotheses] if ledger else [],
            }
            try:
                reply: ModelReply = self.reasoner.next_step(context)
            except ValueError as exc:  # unparseable or guardrail-blocked reply
                malformed += 1
                self.log.append(inc.incident_id, "model_error", {"error": str(exc)})
                if malformed > self.max_malformed:
                    notes.append("reasoner replies were malformed; code-ranked hypothesis used")
                    break
                continue
            # Log first: the call happened and was paid for, whether or not the budget allows acting on it.
            self.log.append(
                inc.incident_id,
                "model_reply",
                {
                    "step": reply.step,
                    "input_tokens": reply.input_tokens,
                    "output_tokens": reply.output_tokens,
                },
            )
            try:
                budget.charge_model(reply.input_tokens, reply.output_tokens)
            except BudgetExceeded as exc:
                notes.append(f"stopped: {exc}")
                self.log.append(inc.incident_id, "budget_stop", {"reason": str(exc)})
                break
            step = reply.step
            if step["action"] == "final":
                final = step
                break
            tool, args = step.get("tool", ""), step.get("args") or {}
            if any(e.tool == tool and e.args == args for e in ledger):
                notes.append(f"refused duplicate call {tool} {json.dumps(args, sort_keys=True)}")
                malformed += 1
                if malformed > self.max_malformed:
                    break
                continue
            try:
                budget.charge_tool()
                result = toolbox.call(tool, args)
            except BudgetExceeded as exc:
                notes.append(f"stopped: {exc}")
                self.log.append(inc.incident_id, "budget_stop", {"reason": str(exc)})
                break
            except ToolError as exc:
                self.log.append(inc.incident_id, "tool_refused", {"tool": tool, "args": args, "error": str(exc)})
                malformed += 1
                if malformed > self.max_malformed:
                    notes.append("too many refused tool calls")
                    break
                continue
            eid = f"E{len(ledger) + 1}"
            ledger.append(Evidence(eid, tool, args, result))
            self.log.append(inc.incident_id, "tool_result", {"eid": eid, "tool": tool, "args": args, "result": result})

        hypotheses = diagnose(inc, ledger, state.topology)
        self.log.append(inc.incident_id, "hypotheses", {"ranked": [h.to_dict() for h in hypotheses]})
        top = hypotheses[0]
        root_cause, root_entity, summary = top.category, top.root_entity, top.rationale
        cited = list(top.evidence)
        if final is None:
            notes.append("reasoner did not conclude; code-ranked hypothesis used")
        else:
            supported = {(h.category, h.root_entity) for h in hypotheses if h.confidence >= 0.5}
            supported.add((top.category, top.root_entity))
            claim = (final.get("root_cause"), final.get("root_entity"))
            if final.get("root_cause") not in ALLOWED_ROOT_CAUSES or claim not in supported:
                notes.append(f"reasoner concluded {claim}, not supported by evidence; replaced with {top.category}")
            else:
                root_cause, root_entity = claim[0], claim[1]
                summary = str(final.get("summary") or top.rationale)
                known = {e.eid for e in ledger}
                cited = [c for c in final.get("evidence", []) if c in known] or cited
                dropped = [c for c in final.get("evidence", []) if c not in known]
                if dropped:
                    notes.append(f"removed citations to evidence that does not exist: {dropped}")
        chosen = next(h for h in hypotheses if (h.category, h.root_entity) == (root_cause, root_entity))

        proposal = None
        if chosen.confidence >= PROPOSAL_MIN_CONFIDENCE and all(chosen.params.values()):
            proposal = build_proposal(
                f"P-{inc.incident_id}", inc.incident_id, chosen.category, chosen.params, tuple(cited)
            )
        elif chosen.confidence >= PROPOSAL_MIN_CONFIDENCE:
            notes.append("runbook parameters incomplete; no change proposed")
        p_hash = proposal_hash(proposal) if proposal else None
        self.log.append(
            inc.incident_id,
            "conclusion",
            {
                "root_cause": root_cause,
                "root_entity": root_entity,
                "confidence": round(chosen.confidence, 2),
                "evidence": cited,
                "notes": notes,
            },
        )
        if proposal:
            self.log.append(inc.incident_id, "proposal", {"hash": p_hash, **proposal.canonical()})
        return IncidentReport(
            incident_id=inc.incident_id,
            minute=state.now,
            root_cause=root_cause,
            root_entity=root_entity,
            confidence=round(chosen.confidence, 2),
            summary=summary,
            evidence=cited,
            hypotheses=[h.to_dict() for h in hypotheses],
            proposal=proposal,
            proposal_hash=p_hash,
            notes=notes,
            usage={
                "tool_calls": budget.tool_calls,
                "model_calls": budget.model_calls,
                "tokens": budget.tokens,
                "usd": round(budget.usd, 5),
            },
            reasoner=self.reasoner.name,
        )
