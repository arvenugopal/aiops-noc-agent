"""Model evaluation and the promotion gate.

Three views, because a NOC cares about more than a row-level F1:

* window metrics: precision, recall and F1 on labelled interface windows;
* incident metrics: share of injected faults detected at all, and minutes from fault start to the
  first alert (time to detect);
* early warning: for degrading optics, minutes of warning before the link actually failed.

The same numbers are computed for the legacy threshold NMS on the same data, so the case study
compares the model against what the NOC runs today rather than against nothing.

The gate blocks promotion unless the candidate clears absolute floors and does not fall more than a
set margin below the current champion.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from aiops_noc.models import Alarm
from aiops_noc.pipeline.features import WINDOW, FeatureSet
from aiops_noc.pipeline.model import AnomalyModel
from aiops_noc.telemetry.simulator import Telemetry


@dataclass
class EvalReport:
    precision: float
    recall: float
    f1: float
    alert_rows: int
    incident_detection_rate: float
    mean_time_to_detect_min: float
    optic_lead_time_min: float | None
    per_fault: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _prf(pred: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    return round(p, 4), round(r, 4), round(f1, 4)


def _incident_view(fs: FeatureSet, pred: np.ndarray, tel: Telemetry) -> tuple[float, float, float | None, dict]:
    per: dict[str, dict[str, Any]] = {}
    ttd, leads = [], []
    for fault in tel.faults:
        hits = [int(fs.minutes[i]) for i in np.flatnonzero(pred) if fs.fault_ids[i] == fault.fault_id]
        first = min(hits) if hits else None
        detected = first is not None
        row: dict[str, Any] = {"kind": fault.kind, "detected": detected, "first_alert_minute": first}
        if detected:
            assert first is not None
            delay = max(0, first - fault.start)
            ttd.append(delay)
            row["time_to_detect_min"] = delay
            if fault.failure_minute is not None:
                lead = fault.failure_minute - first
                leads.append(lead)
                row["warning_before_failure_min"] = lead
        per[fault.fault_id] = row
    rate = sum(r["detected"] for r in per.values()) / max(len(per), 1)
    return (
        round(rate, 4),
        round(float(np.mean(ttd)), 1) if ttd else float("nan"),
        round(float(np.mean(leads)), 1) if leads else None,
        per,
    )


def evaluate_model(model: AnomalyModel, fs: FeatureSet, tel: Telemetry) -> EvalReport:
    pred = model.score(fs.X) >= model.threshold
    p, r, f1 = _prf(pred, fs.labels)
    rate, ttd, lead, per = _incident_view(fs, pred, tel)
    return EvalReport(p, r, f1, int(pred.sum()), rate, ttd, lead, per)


def evaluate_threshold_nms(alarms: list[Alarm], fs: FeatureSet, tel: Telemetry) -> EvalReport:
    """Score the legacy NMS on the same windows: a window is 'flagged' if any alarm hit that interface."""
    hit_index: dict[str, list[int]] = {}
    for a in alarms:
        if a.interface:
            hit_index.setdefault(f"{a.device}:{a.interface}", []).append(a.minute)
        else:
            for intf in tel.topology.interfaces_of(a.device):
                hit_index.setdefault(intf.key, []).append(a.minute)
    pred = np.array(
        [
            any(end - WINDOW <= m < end for m in hit_index.get(ent, []))
            for ent, end in zip(fs.entities, fs.minutes, strict=True)
        ]
    )
    p, r, f1 = _prf(pred, fs.labels)
    rate, ttd, lead, per = _incident_view(fs, pred, tel)
    return EvalReport(p, r, f1, int(pred.sum()), rate, ttd, lead, per)


@dataclass(frozen=True)
class GatePolicy:
    min_precision: float = 0.80
    min_recall: float = 0.45
    min_incident_detection: float = 0.8
    max_regression: float = 0.05  # allowed F1 drop against the champion


@dataclass
class GateResult:
    passed: bool
    reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "reasons": self.reasons}


def promotion_gate(
    candidate: EvalReport, champion: EvalReport | None = None, policy: GatePolicy | None = None
) -> GateResult:
    policy = policy or GatePolicy()
    reasons: list[str] = []
    if candidate.precision < policy.min_precision:
        reasons.append(f"precision {candidate.precision:.3f} below floor {policy.min_precision}")
    if candidate.recall < policy.min_recall:
        reasons.append(f"recall {candidate.recall:.3f} below floor {policy.min_recall}")
    if candidate.incident_detection_rate < policy.min_incident_detection:
        reasons.append(
            f"incident detection {candidate.incident_detection_rate:.2f} below floor {policy.min_incident_detection}"
        )
    if champion is not None and candidate.f1 < champion.f1 - policy.max_regression:
        reasons.append(
            f"F1 {candidate.f1:.3f} regresses more than {policy.max_regression} on champion {champion.f1:.3f}"
        )
    return GateResult(passed=not reasons, reasons=reasons or ["all gate checks passed"])
