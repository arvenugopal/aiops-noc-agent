"""Drift monitoring and the retraining decision.

Networks change under the model: new links come up, traffic grows, a vendor upgrade changes how
counters behave. Three signals decide whether to retrain, and the decision records why:

1. feature drift: population stability index (PSI) of each feature against the training histogram;
2. alert quality: precision of the model's alerts as judged by operators closing incidents;
3. age: a model older than the maximum age is retrained even if nothing else moved.

Retraining runs the full pipeline, including the gate, so a retrain can never promote a worse model
on its own; it still waits for a named approver.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from aiops_noc.pipeline.model import AnomalyModel

EPS = 1e-4


def psi(expected_freq: list[float], actual_freq: np.ndarray) -> float:
    e = np.clip(np.asarray(expected_freq, dtype=float), EPS, None)
    a = np.clip(np.asarray(actual_freq, dtype=float), EPS, None)
    return float(np.sum((a - e) * np.log(a / e)))


@dataclass
class DriftReport:
    feature_psi: dict[str, float]
    score_psi: float
    alert_rate: float
    rows: int

    @property
    def max_feature(self) -> tuple[str, float]:
        name = max(self.feature_psi, key=lambda k: self.feature_psi[k])
        return name, self.feature_psi[name]

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_psi": {k: round(v, 4) for k, v in self.feature_psi.items()},
            "score_psi": round(self.score_psi, 4),
            "alert_rate": round(self.alert_rate, 5),
            "rows": self.rows,
        }


def measure_drift(model: AnomalyModel, X: np.ndarray) -> DriftReport:
    out: dict[str, float] = {}
    for j, name in enumerate(model.feature_names):
        edges = np.asarray(model.reference_bins[name])
        freq = np.histogram(np.clip(X[:, j], edges[0], edges[-1]), bins=edges)[0] / max(len(X), 1)
        out[name] = psi(model.reference_freq[name], freq)
    scores = model.score(X)
    score_freq = np.histogram(scores, bins=np.linspace(0, 1, 21))[0] / max(len(X), 1)
    return DriftReport(
        out,
        psi(model.reference_score_freq, score_freq),
        float((scores >= model.threshold).mean()),
        len(X),
    )


@dataclass
class FeedbackStats:
    """Operator verdicts on alerts, collected when incidents are closed."""

    true_positive: int = 0
    false_positive: int = 0

    @property
    def labelled(self) -> int:
        return self.true_positive + self.false_positive

    @property
    def precision(self) -> float | None:
        return self.true_positive / self.labelled if self.labelled else None


@dataclass(frozen=True)
class RetrainPolicy:
    psi_retrain: float = 0.25  # common industry cut-off for a significant shift
    psi_watch: float = 0.10
    min_feedback: int = 30
    min_alert_precision: float = 0.70
    max_age_days: int = 30


@dataclass
class RetrainDecision:
    retrain: bool
    severity: str  # "none" | "watch" | "retrain"
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"retrain": self.retrain, "severity": self.severity, "reasons": self.reasons}


def decide_retrain(
    drift: DriftReport,
    feedback: FeedbackStats | None = None,
    model_age_days: float = 0.0,
    policy: RetrainPolicy | None = None,
) -> RetrainDecision:
    policy = policy or RetrainPolicy()
    reasons: list[str] = []
    severity = "none"
    drifted = {k: v for k, v in drift.feature_psi.items() if v >= policy.psi_retrain}
    watched = {k: v for k, v in drift.feature_psi.items() if policy.psi_watch <= v < policy.psi_retrain}
    if drifted:
        severity = "retrain"
        top = ", ".join(f"{k} {v:.2f}" for k, v in sorted(drifted.items(), key=lambda kv: -kv[1])[:3])
        reasons.append(f"feature drift above PSI {policy.psi_retrain}: {top}")
    elif watched:
        severity = "watch"
        reasons.append("moderate drift on " + ", ".join(sorted(watched)))
    if (
        feedback
        and feedback.labelled >= policy.min_feedback
        and feedback.precision is not None
        and feedback.precision < policy.min_alert_precision
    ):
        severity = "retrain"
        reasons.append(
            f"operator-confirmed precision {feedback.precision:.2f} below {policy.min_alert_precision} "
            f"over {feedback.labelled} alerts"
        )
    if model_age_days > policy.max_age_days:
        severity = "retrain"
        reasons.append(f"model is {model_age_days:.0f} days old (limit {policy.max_age_days})")
    return RetrainDecision(severity == "retrain", severity, reasons or ["no drift, quality within limits"])
