"""End-to-end benchmark: one simulated day through the NMS, the model, correlation and the agent.

Produces the numbers the case study quotes: raw alarms against incidents, detection, root-cause
accuracy against ground truth, how early the agent proposed a fix for a degrading optic, and
whether every incident replays to the same decision from its log.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from aiops_noc.agent.agent import IncidentReport, NocAgent
from aiops_noc.agent.approval import ApprovalGate
from aiops_noc.agent.correlate import Incident, correlate, escalation_minute, noise_reduction
from aiops_noc.agent.decision_log import DecisionLog, verify
from aiops_noc.agent.executor import Executor, MockDeviceDriver
from aiops_noc.agent.llm import OfflineReasoner, Reasoner
from aiops_noc.agent.replay import replay_incident
from aiops_noc.agent.state import NetworkState
from aiops_noc.pipeline.model import AnomalyModel
from aiops_noc.pipeline.serve import score_telemetry
from aiops_noc.telemetry.nms import raise_alarms
from aiops_noc.telemetry.simulator import Fault, Telemetry

INVESTIGATE_AFTER_MIN = 10  # the agent runs once an incident has been open this long


def match_fault(incident: Incident, faults: list[Fault]) -> Fault | None:
    for f in faults:
        if incident.opened_minute <= f.end + 5 and incident.last_minute >= f.start:
            ents = incident.entities | incident.devices
            if ents & f.affected or f.root_device in incident.devices:
                return f
    return None


def rca_correct(report: IncidentReport, fault: Fault | None) -> bool:
    if fault is None:
        return report.root_cause in ("transient_congestion", "unknown") and report.proposal is None
    if report.root_cause != fault.kind:
        return False
    return report.root_entity == fault.root_entity


@dataclass
class IncidentOutcome:
    incident: dict[str, Any]
    report: dict[str, Any]
    fault: dict[str, Any] | None
    correct: bool
    approval: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    replay_identical: bool | None = None
    warning_before_failure_min: int | None = None
    investigations: int = 1


@dataclass
class BenchmarkResult:
    raw_alarms: int
    anomalies: int
    incidents: int
    noise_reduction: float
    faults: int
    faults_with_incident: int
    rca_accuracy: float
    proposals: int
    replay_identical: int
    reinvestigated: int
    log_chain: str
    outcomes: list[IncidentOutcome] = field(default_factory=list)

    def headline(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k != "outcomes"}


DEMO_APPROVERS = (
    ("ops.lead@example.com", {"noc-approvers"}),
    ("shift.engineer@example.com", {"noc-approvers"}),
)


def run_day(
    tel: Telemetry,
    model: AnomalyModel,
    reasoner: Reasoner | None = None,
    approve_in_demo: bool = True,
    log: DecisionLog | None = None,
) -> BenchmarkResult:
    alarms = raise_alarms(tel)
    anomalies = score_telemetry(model, tel)
    incidents = correlate(tel.topology, alarms, anomalies)
    log = log or DecisionLog()
    agent = NocAgent(reasoner or OfflineReasoner(), log)
    gate = ApprovalGate()
    executor = Executor(MockDeviceDriver(), live=False)
    state = NetworkState(tel, alarms, anomalies, now=0)
    outcomes: list[IncidentOutcome] = []
    investigations: list[tuple[Incident, Incident]] = []  # (investigated view, full incident)
    for inc in incidents:
        now = min(inc.opened_minute + INVESTIGATE_AFTER_MIN, tel.minutes - 1)
        view, report = inc, agent.investigate(inc, state.at(now))
        investigations.append((view, inc))
        again = escalation_minute(inc, now)
        if again is not None and again + 5 < tel.minutes:
            # The incident grew after the first look: investigate again with the new evidence.
            now = again + 5
            view = Incident(
                f"{inc.incident_id}-R2", inc.opened_minute, inc.last_minute, inc.alarms, inc.anomalies, inc.devices
            )
            second = agent.investigate(view, state.at(now))
            investigations.append((view, inc))
            # A later look that finds weaker evidence (the fault may have cleared) does not replace a
            # more confident first diagnosis.
            same = (second.root_cause, second.root_entity) == (report.root_cause, report.root_entity)
            if second.confidence > report.confidence and not same:
                report = second
            else:
                now = min(inc.opened_minute + INVESTIGATE_AFTER_MIN, tel.minutes - 1)
        at = state.at(now)
        fault = match_fault(inc, tel.faults)
        outcome = IncidentOutcome(
            inc.until(now).summary(),
            report.to_dict(),
            {"fault_id": fault.fault_id, "kind": fault.kind, "root_entity": fault.root_entity} if fault else None,
            rca_correct(report, fault),
        )
        outcome.investigations = 2 if view is not inc else 1
        if report.proposal and approve_in_demo:
            # Demo only: named example approvers stand in for people pressing Approve in the console.
            req = gate.request(report.proposal, now)
            for user, groups in DEMO_APPROVERS[: report.proposal.approvers_required]:
                gate.approve(req.request_id, user, groups, now + 2, req.proposal_hash, "demo approval")
            log.append(inc.incident_id, "approval", req.to_dict())
            result = executor.execute(report.proposal, req, at.at(now + 3))
            log.append(inc.incident_id, "execution", result.to_dict())
            outcome.approval, outcome.execution = req.to_dict(), result.to_dict()
        if fault and fault.failure_minute is not None and report.proposal:
            outcome.warning_before_failure_min = fault.failure_minute - now
        outcomes.append(outcome)

    records = log.records()
    ok, chain = verify(records)
    tool_names = [
        "incident_signals",
        "interface_metrics",
        "device_health",
        "recent_changes",
        "syslog",
        "neighbors",
        "top_talkers",
        "runbook",
    ]
    identical: dict[str, bool] = {}
    for view, inc in investigations:
        rr, _ = replay_incident(records, view, state, tool_names)
        identical[inc.incident_id] = identical.get(inc.incident_id, True) and rr.identical
    for inc, outcome in zip(incidents, outcomes, strict=True):
        outcome.replay_identical = identical[inc.incident_id]

    matched = {o.fault["fault_id"] for o in outcomes if o.fault}
    return BenchmarkResult(
        raw_alarms=len(alarms),
        anomalies=len(anomalies),
        incidents=len(incidents),
        noise_reduction=noise_reduction(len(alarms) + len(anomalies), incidents),
        faults=len(tel.faults),
        faults_with_incident=len(matched),
        rca_accuracy=round(sum(o.correct for o in outcomes) / max(len(outcomes), 1), 4),
        proposals=sum(1 for o in outcomes if o.report["proposal"]),
        replay_identical=sum(1 for o in outcomes if o.replay_identical),
        reinvestigated=sum(1 for o in outcomes if o.investigations > 1),
        log_chain=chain if ok else f"BROKEN: {chain}",
        outcomes=outcomes,
    )
