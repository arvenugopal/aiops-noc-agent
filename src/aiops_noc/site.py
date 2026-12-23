"""Data for the NOC console demo in ``docs/demo``: recorded agent runs over simulated days.

The console is a static page, so it can be opened from disk or served by GitHub Pages with no
server, model endpoint or cloud account behind it. This module runs the real pipeline (NMS rules,
anomaly model, correlation, agent, decision log) over chosen days and writes everything the page
needs into ``data.js``: the signals as they arrived, each incident's investigation, the proposed
change with its hash, and the full hash-chained decision log.

Approval is deliberately left out of the recording. The person using the console approves or
rejects each proposal in the browser, and the page appends those records to the chain itself. What
the executor would do once approved (pre-checks, then a dry run) is computed here, by the same
``Executor`` that runs on AWS, against the network as it was three minutes after the proposal.

All network data is simulated; the page says so on every screen.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from aiops_noc import __version__
from aiops_noc.agent.approval import ApprovalGate, proposal_hash
from aiops_noc.agent.correlate import Incident, correlate
from aiops_noc.agent.decision_log import DecisionLog, canonical, verify
from aiops_noc.agent.executor import Executor, MockDeviceDriver
from aiops_noc.agent.runbooks import build_proposal
from aiops_noc.agent.state import NetworkState
from aiops_noc.benchmark import DEMO_APPROVERS, INVESTIGATE_AFTER_MIN, run_day
from aiops_noc.models import Alarm, Anomaly
from aiops_noc.pipeline.model import AnomalyModel
from aiops_noc.pipeline.run import simulate_day
from aiops_noc.pipeline.serve import score_telemetry
from aiops_noc.telemetry.nms import raise_alarms
from aiops_noc.telemetry.simulator import EPOCH, Simulator, Telemetry, ts
from aiops_noc.telemetry.topology import Topology

SITE_DIR = Path("docs/demo")
SCHEMA = 1
BUCKET_MIN = 15
# Day 1 is the reference scenario (one fault of each kind); the others are hold-out days the model
# and the rules never saw while being built.
DEFAULT_DAYS: tuple[tuple[int, str], ...] = (
    (7, "Day 1: one fault of each kind"),
    (401, "Day 2: unseen hold-out day"),
    (402, "Day 3: unseen hold-out day"),
)


def _clock(day_offset: int) -> Callable[[], str]:
    """A deterministic clock for the recording, so regenerating the data gives the same hashes."""
    tick = {"n": 0}

    def now() -> str:
        tick["n"] += 1
        return (EPOCH + timedelta(days=day_offset, seconds=tick["n"])).isoformat()

    return now


def _hhmm(minute: int) -> str:
    return ts(minute)[11:16]


def _alarm(a: Alarm) -> dict[str, Any]:
    return {
        "id": a.alarm_id,
        "minute": a.minute,
        "device": a.device,
        "entity": a.entity,
        "type": a.alarm_type,
        "severity": a.severity,
        "source": a.source,
        "message": a.message,
    }


def _anomaly(a: Anomaly) -> dict[str, Any]:
    return {
        "id": a.anomaly_id,
        "minute": a.minute,
        "device": a.device,
        "entity": a.entity,
        "score": a.score,
        "top_features": [[name, round(float(v), 2)] for name, v in a.top_features],
    }


def _topology(topo: Topology) -> dict[str, Any]:
    links = []
    for link in topo.links:
        if link.b is None:
            links.append(
                {"a": link.a.device, "a_if": link.a.name, "b": link.a.peer_device, "b_if": "", "external": True}
            )
        else:
            links.append(
                {"a": link.a.device, "a_if": link.a.name, "b": link.b.device, "b_if": link.b.name, "external": False}
            )
    return {"devices": [{"name": d, "role": r, "tier": topo.tier(d)} for d, r in topo.devices.items()], "links": links}


def _timeline(tel: Telemetry, alarms: list[Alarm], anomalies: list[Anomaly]) -> list[dict[str, int]]:
    buckets = [{"minute": m, "alarms": 0, "anomalies": 0} for m in range(0, tel.minutes, BUCKET_MIN)]
    for a in alarms:
        buckets[min(a.minute // BUCKET_MIN, len(buckets) - 1)]["alarms"] += 1
    for n in anomalies:
        buckets[min(n.minute // BUCKET_MIN, len(buckets) - 1)]["anomalies"] += 1
    return buckets


def _after_approval(report: dict[str, Any], state: NetworkState) -> dict[str, Any]:
    """Rebuild the proposal, check it is byte-for-byte what the agent logged, then dry-run it."""
    p = report["proposal"]
    proposal = build_proposal(
        p["proposal_id"], p["incident_id"], report["root_cause"], p["params"], tuple(report["evidence"])
    )
    if proposal is None or proposal_hash(proposal) != report["proposal_hash"]:
        raise ValueError(f"proposal for {report['incident_id']} could not be rebuilt identically")
    gate = ApprovalGate()
    minute = report["minute"]
    req = gate.request(proposal, minute)
    for user, groups in DEMO_APPROVERS[: proposal.approvers_required]:
        gate.approve(req.request_id, user, groups, minute + 2, req.proposal_hash, "console preview")
    result = Executor(MockDeviceDriver(), live=False).execute(proposal, req, state.at(minute + 3))
    return {
        "title": proposal.title,
        "risk": proposal.risk,
        "approvers_required": proposal.approvers_required,
        "follow_up": proposal.follow_up,
        "blast_radius": proposal.blast_radius,
        "canonical": canonical(proposal.canonical()),
        "hash": req.proposal_hash,
        "request_id": req.request_id,
        "expires_minute": req.expires_minute,
        "execution": result.to_dict(),
    }


def build_day(model: AnomalyModel, seed: int, label: str, day_offset: int = 0) -> dict[str, Any]:
    tel = Simulator(seed=7).run() if seed == 7 else simulate_day(seed)
    log = DecisionLog(clock=_clock(day_offset))
    result = run_day(tel, model, approve_in_demo=False, log=log)
    alarms = raise_alarms(tel)
    anomalies = score_telemetry(model, tel)
    incidents: dict[str, Incident] = {i.incident_id: i for i in correlate(tel.topology, alarms, anomalies)}
    state = NetworkState(tel, alarms, anomalies, now=0)
    records = log.records()
    ok, chain = verify(records)
    if not ok:  # pragma: no cover - the log is written in this function
        raise ValueError(chain)

    out_incidents = []
    for o in result.outcomes:
        r = o.report
        inc = incidents[r["incident_id"]].until(r["minute"])
        ids = {r["incident_id"], f"{r['incident_id']}-R2"}
        entry: dict[str, Any] = {
            **o.incident,
            "opened": _hhmm(o.incident["opened_minute"]),
            "investigated_minute": r["minute"],
            "investigated": _hhmm(r["minute"]),
            "investigations": o.investigations,
            "root_cause": r["root_cause"],
            "root_entity": r["root_entity"],
            "confidence": r["confidence"],
            "summary": r["summary"],
            "evidence": r["evidence"],
            "hypotheses": r["hypotheses"],
            "notes": r["notes"],
            "usage": r["usage"],
            "reasoner": r["reasoner"],
            "alarms": [_alarm(a) for a in inc.alarms],
            "anomalies": [_anomaly(a) for a in inc.anomalies],
            "log_seqs": [rec.seq for rec in records if rec.incident_id in ids],
            "truth": o.fault,
            "correct": o.correct,
            "replay_identical": o.replay_identical,
            "warning_before_failure_min": o.warning_before_failure_min,
            "proposal": _after_approval(r, state) if r["proposal"] else None,
        }
        out_incidents.append(entry)

    headline = result.headline()
    return {
        "seed": seed,
        "label": label,
        "date": (EPOCH + timedelta(days=day_offset)).date().isoformat(),
        "minutes": tel.minutes,
        "model_version": model.version,
        "headline": headline,
        "topology": _topology(tel.topology),
        "timeline": _timeline(tel, alarms, anomalies),
        "signals": {
            "alarms": [
                {"minute": a.minute, "device": a.device, "type": a.alarm_type, "severity": a.severity} for a in alarms
            ],
            "anomalies": [
                {"minute": n.minute, "device": n.device, "entity": n.entity, "score": n.score} for n in anomalies
            ],
        },
        "incidents": out_incidents,
        "log": [
            {
                "seq": rec.seq,
                "incident_id": rec.incident_id,
                "kind": rec.kind,
                "at": rec.at,
                "prev_hash": rec.prev_hash,
                "hash": rec.hash,
                # Exactly the text the hash covers (after prev_hash), so the browser can re-verify it.
                "body": canonical(
                    {
                        "seq": rec.seq,
                        "incident_id": rec.incident_id,
                        "kind": rec.kind,
                        "payload": rec.payload,
                        "at": rec.at,
                    }
                ),
            }
            for rec in records
        ],
        "chain": chain,
        "investigate_after_min": INVESTIGATE_AFTER_MIN,
    }


def build_pack(model: AnomalyModel, days: tuple[tuple[int, str], ...] = DEFAULT_DAYS) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "app_version": __version__,
        "simulated": True,
        "notice": "All network data on this page is simulated. No real devices or customer data are involved.",
        "approvers": [user for user, _ in DEMO_APPROVERS],
        "agent_identity": "agent:noc-agent",
        "days": [build_day(model, seed, label, offset) for offset, (seed, label) in enumerate(days)],
    }


def to_js(pack: dict[str, Any]) -> str:
    body = json.dumps(pack, separators=(",", ":"), sort_keys=True)
    return "// Generated by `noc site`. Do not edit by hand.\nwindow.NOC_DATA = " + body + ";\n"


def read_js(path: str | Path) -> dict[str, Any]:
    text = Path(path).read_text()
    start, end = text.index("window.NOC_DATA = ") + len("window.NOC_DATA = "), text.rindex(";")
    data: dict[str, Any] = json.loads(text[start:end])
    return data


def write_site_data(pack: dict[str, Any], site_dir: str | Path = SITE_DIR) -> Path:
    path = Path(site_dir) / "data.js"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(to_js(pack))
    return path


def copy_site(dest: str | Path, site_dir: str | Path = SITE_DIR) -> Path:
    """Copy the static console (without its data) to ``dest``."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("index.html", "app.js", "noc.js", "style.css"):
        shutil.copy2(Path(site_dir) / name, dest / name)
    return dest
