"""Replay an incident from its decision log.

Replay feeds the agent the recorded model replies and the recorded tool results, in order, with no
live model and no network access, and checks that it reaches the same conclusion and the same
proposal hash. Use it to answer an auditor, to reproduce a bad decision for a post-incident review,
and in CI to prove that a code change does not alter past decisions without anyone noticing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from aiops_noc.agent.agent import IncidentReport, NocAgent
from aiops_noc.agent.correlate import Incident
from aiops_noc.agent.decision_log import DecisionLog, LogRecord, verify
from aiops_noc.agent.llm import ModelReply
from aiops_noc.agent.state import NetworkState


class ReplayError(RuntimeError):
    pass


@dataclass
class RecordedReasoner:
    replies: list[dict[str, Any]]
    name: str = "replay"

    def next_step(self, context: dict[str, Any]) -> ModelReply:
        if not self.replies:
            raise ReplayError("replay ran past the recorded model replies")
        r = self.replies.pop(0)
        return ModelReply(r["step"], json.dumps(r["step"]), r.get("input_tokens", 0), r.get("output_tokens", 0))


class RecordedTools:
    def __init__(self, results: list[dict[str, Any]], tool_names: list[str]) -> None:
        self._results = results
        self.specs = {n: None for n in tool_names}

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not self._results:
            raise ReplayError("replay ran past the recorded tool results")
        rec = self._results.pop(0)
        if rec["tool"] != name or rec["args"] != args:
            raise ReplayError(f"divergence: recorded {rec['tool']} {rec['args']}, replay asked {name} {args}")
        return rec["result"]


@dataclass
class ReplayResult:
    incident_id: str
    identical: bool
    differences: list[str]
    chain: str


def replay_incident(
    records: list[LogRecord], incident: Incident, state: NetworkState, tool_names: list[str]
) -> tuple[ReplayResult, IncidentReport]:
    ok, chain = verify(records)
    if not ok:
        raise ReplayError(f"decision log failed verification: {chain}")
    mine = [r for r in records if r.incident_id == incident.incident_id]
    replies = [r.payload for r in mine if r.kind == "model_reply"]
    results = [r.payload for r in mine if r.kind == "tool_result"]
    recorded = next(r.payload for r in mine if r.kind == "conclusion")
    recorded_prop = next((r.payload for r in mine if r.kind == "proposal"), None)
    opened = next(r.payload for r in mine if r.kind == "incident_opened")

    agent = NocAgent(RecordedReasoner(list(replies)), DecisionLog())
    report = agent.investigate(incident, state.at(int(opened["minute"])), RecordedTools(list(results), tool_names))
    diffs = []
    for k in ("root_cause", "root_entity", "confidence"):
        if recorded[k] != getattr(report, k):
            diffs.append(f"{k}: recorded {recorded[k]!r}, replay {getattr(report, k)!r}")
    if (recorded_prop or {}).get("hash") != report.proposal_hash:
        diffs.append("proposal hash differs")
    return ReplayResult(incident.incident_id, not diffs, diffs, chain), report
