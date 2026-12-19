import dataclasses

import pytest

from aiops_noc.agent.agent import NocAgent
from aiops_noc.agent.decision_log import DecisionLog, JsonlStore, verify
from aiops_noc.agent.llm import OfflineReasoner
from aiops_noc.agent.replay import ReplayError, replay_incident
from tests.conftest import incident_for

TOOLS = [
    "incident_signals",
    "interface_metrics",
    "device_health",
    "recent_changes",
    "syslog",
    "neighbors",
    "top_talkers",
    "runbook",
]


def test_chain_detects_tampering():
    log = DecisionLog()
    for i in range(4):
        log.append("INC-0001", "step", {"i": i})
    recs = log.records()
    assert verify(recs) == (True, "chain intact")
    edited = recs.copy()
    edited[2] = dataclasses.replace(recs[2], payload={"i": 99})
    assert verify(edited)[0] is False
    assert "modified" in verify(edited)[1]
    dropped = recs[:1] + recs[2:]
    assert "broken" in verify(dropped)[1]


def test_jsonl_store_survives_restart(tmp_path):
    path = tmp_path / "log.jsonl"
    log = DecisionLog(JsonlStore(path))
    log.append("INC-1", "a", {"x": 1})
    again = DecisionLog(JsonlStore(path))
    again.append("INC-1", "b", {"x": 2})
    recs = JsonlStore(path).read("INC-1")
    assert [r.seq for r in recs] == [1, 2]
    assert verify(recs)[0]


def _run(day_signals, reference_day, state, kind):
    _, _, incidents = day_signals
    fault = next(f for f in reference_day.faults if f.kind == kind)
    inc = incident_for(incidents, fault)
    log = DecisionLog()
    report = NocAgent(OfflineReasoner(), log).investigate(inc, state.at(inc.opened_minute + 10))
    return inc, log, report


@pytest.mark.parametrize("kind", ["fiber_cut", "cpu_runaway"])
def test_replay_reaches_the_same_decision(day_signals, reference_day, state, kind):
    inc, log, report = _run(day_signals, reference_day, state, kind)
    result, replayed = replay_incident(log.records(), inc, state, TOOLS)
    assert result.identical, result.differences
    assert replayed.proposal_hash == report.proposal_hash


def test_replay_refuses_a_tampered_log(day_signals, reference_day, state):
    inc, log, _ = _run(day_signals, reference_day, state, "fiber_cut")
    recs = log.records()
    recs[3] = dataclasses.replace(recs[3], payload={**recs[3].payload, "result": {"forged": True}})
    with pytest.raises(ReplayError, match="verification"):
        replay_incident(recs, inc, state, TOOLS)


def test_every_step_is_logged(day_signals, reference_day, state):
    _, log, report = _run(day_signals, reference_day, state, "bgp_policy_change")
    kinds = [r.kind for r in log.records()]
    assert kinds[0] == "incident_opened"
    assert {"model_reply", "tool_result", "hypotheses", "conclusion", "proposal"} <= set(kinds)
    proposal = next(r for r in log.records() if r.kind == "proposal")
    assert proposal.payload["hash"] == report.proposal_hash
