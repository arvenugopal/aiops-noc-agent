"""The training pipeline end to end: data, features, train, calibrate, evaluate, gate, register.

Locally this runs in one process against simulated telemetry. On AWS the same functions run as the
steps of a SageMaker Pipeline (see ``sagemaker_pipeline.py``): a processing step for features, a
training step, an evaluation step that writes ``evaluation.json``, a condition step for the gate,
and a register step. Keeping one code path for both is the point: what CI tests is what runs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from aiops_noc.pipeline.evaluate import (
    EvalReport,
    GatePolicy,
    GateResult,
    evaluate_model,
    evaluate_threshold_nms,
    promotion_gate,
)
from aiops_noc.pipeline.features import build_features, concat
from aiops_noc.pipeline.model import AnomalyModel
from aiops_noc.pipeline.registry import LocalModelRegistry, ModelRecord
from aiops_noc.telemetry.nms import raise_alarms
from aiops_noc.telemetry.simulator import Simulator, Telemetry, random_scenario


@dataclass(frozen=True)
class PipelineConfig:
    train_seeds: tuple[int, ...] = (101, 102, 103)
    validation_seed: int = 201
    test_seeds: tuple[int, ...] = (301, 302, 303)
    calibration_min_precision: float = 0.85
    gate: GatePolicy = field(default_factory=GatePolicy)
    random_state: int = 42


@dataclass
class PipelineResult:
    record: ModelRecord
    model: AnomalyModel
    holdout: EvalReport
    nms_baseline: EvalReport
    gate: GateResult
    calibration: dict[str, float]

    def summary(self) -> dict[str, Any]:
        return {
            "version": self.record.version,
            "status": self.record.status,
            "threshold": round(self.model.threshold, 4),
            "model": {k: v for k, v in self.holdout.to_dict().items() if k != "per_fault"},
            "nms_baseline": {k: v for k, v in self.nms_baseline.to_dict().items() if k != "per_fault"},
            "gate": self.gate.to_dict(),
        }


def simulate_day(seed: int) -> Telemetry:
    return Simulator(seed=seed).run(scenario=random_scenario(seed))


def _average(reports: list[tuple[int, EvalReport]]) -> EvalReport:
    def mean(attr: str) -> float:
        vals = [getattr(r, attr) for _, r in reports if getattr(r, attr) is not None]
        vals = [v for v in vals if not (isinstance(v, float) and np.isnan(v))]
        return round(float(np.mean(vals)), 4) if vals else float("nan")

    per = {f"day{seed}:{fid}": row for seed, r in reports for fid, row in r.per_fault.items()}
    leads = [r.optic_lead_time_min for _, r in reports if r.optic_lead_time_min is not None]
    return EvalReport(
        precision=mean("precision"),
        recall=mean("recall"),
        f1=mean("f1"),
        alert_rows=int(sum(r.alert_rows for _, r in reports)),
        incident_detection_rate=mean("incident_detection_rate"),
        mean_time_to_detect_min=mean("mean_time_to_detect_min"),
        optic_lead_time_min=round(float(np.mean(leads)), 1) if leads else None,
        per_fault=per,
    )


def run_training(
    registry: LocalModelRegistry,
    config: PipelineConfig | None = None,
    output_dir: str | Path | None = None,
) -> PipelineResult:
    cfg = config or PipelineConfig()
    train_fs = concat([build_features(simulate_day(s)) for s in cfg.train_seeds])
    model = AnomalyModel(random_state=cfg.random_state).fit(train_fs.X)

    val_tel = simulate_day(cfg.validation_seed)
    val_fs = build_features(val_tel)
    calibration = model.calibrate(val_fs.X, val_fs.labels, cfg.calibration_min_precision)

    model_reports, nms_reports = [], []
    for seed in cfg.test_seeds:
        tel = simulate_day(seed)
        fs = build_features(tel)
        model_reports.append((seed, evaluate_model(model, fs, tel)))
        nms_reports.append((seed, evaluate_threshold_nms(raise_alarms(tel), fs, tel)))
    holdout, baseline = _average(model_reports), _average(nms_reports)

    champion_rec = registry.champion()
    champion = EvalReport(**champion_rec.metrics["model"]) if champion_rec else None
    gate = promotion_gate(holdout, champion, cfg.gate)
    record = registry.register(
        model,
        metrics={"model": holdout.to_dict(), "nms_baseline": baseline.to_dict(), "calibration": calibration},
        gate=gate.to_dict(),
    )
    result = PipelineResult(record, model, holdout, baseline, gate, calibration)
    if output_dir:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        # Same layout the SageMaker evaluation step writes as its property file.
        (out / "evaluation.json").write_text(json.dumps(result.summary(), indent=2, default=str))
    return result
