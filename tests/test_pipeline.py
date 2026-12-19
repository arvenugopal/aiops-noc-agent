import json
from pathlib import Path

import pytest

from aiops_noc.pipeline.evaluate import EvalReport, GatePolicy, promotion_gate
from aiops_noc.pipeline.registry import (
    APPROVED,
    PENDING,
    REJECTED,
    LocalModelRegistry,
    SageMakerModelRegistry,
)
from aiops_noc.pipeline.run import PipelineConfig, run_training, simulate_day
from aiops_noc.pipeline.sagemaker_pipeline import build_definition, render
from aiops_noc.pipeline.steps import main as steps_main

ROOT = Path(__file__).resolve().parents[1]


def test_training_beats_threshold_nms(trained):
    _, result = trained
    assert result.gate.passed
    assert result.holdout.incident_detection_rate == 1.0
    assert result.holdout.f1 > result.nms_baseline.f1 * 2
    assert result.holdout.mean_time_to_detect_min < result.nms_baseline.mean_time_to_detect_min
    assert result.holdout.optic_lead_time_min > result.nms_baseline.optic_lead_time_min


def test_registry_lifecycle(tmp_path, trained):
    _, result = trained
    reg = LocalModelRegistry(tmp_path)
    rec = reg.register(result.model, {"model": result.holdout.to_dict()}, {"passed": True})
    assert rec.status == PENDING and reg.champion() is None
    with pytest.raises(PermissionError):
        reg.approve(rec.version, "agent:noc-agent")
    with pytest.raises(PermissionError):
        reg.approve(rec.version, "")
    reg.approve(rec.version, "ml.lead@example.com")
    assert reg.champion().status == APPROVED
    with pytest.raises(ValueError):
        reg.approve(rec.version, "ml.lead@example.com")
    bad = reg.register(result.model, {"model": result.holdout.to_dict()}, {"passed": False})
    assert bad.status == REJECTED
    with pytest.raises(ValueError):
        reg.approve(bad.version, "ml.lead@example.com")
    assert reg.load().version == rec.version


def test_load_without_champion_fails(tmp_path):
    with pytest.raises(LookupError):
        LocalModelRegistry(tmp_path).load()


def _report(**kw):
    base = dict(
        precision=0.9,
        recall=0.6,
        f1=0.72,
        alert_rows=10,
        incident_detection_rate=1.0,
        mean_time_to_detect_min=4.0,
        optic_lead_time_min=40.0,
    )
    base.update(kw)
    return EvalReport(**base)


def test_gate_floors_and_regression():
    assert promotion_gate(_report()).passed
    assert not promotion_gate(_report(precision=0.5)).passed
    assert not promotion_gate(_report(incident_detection_rate=0.5)).passed
    res = promotion_gate(_report(f1=0.60), champion=_report(f1=0.72))
    assert not res.passed and "regresses" in res.reasons[0]
    assert promotion_gate(_report(recall=0.3), policy=GatePolicy(min_recall=0.2)).passed


def test_second_run_is_gated_against_champion(trained, tmp_path):
    reg, _ = trained
    worse = PipelineConfig(gate=GatePolicy(max_regression=-1.0))  # demand a big improvement
    result = run_training(reg, worse, output_dir=tmp_path)
    assert not result.gate.passed
    assert result.record.status == REJECTED
    summary = json.loads((tmp_path / "evaluation.json").read_text())
    assert summary["gate"]["passed"] is False


class FakeSageMaker:
    def __init__(self):
        self.calls = []

    def create_model_package(self, **kw):
        self.calls.append(("create", kw))
        return {"ModelPackageArn": "arn:aws:sagemaker:ap-southeast-1:111122223333:model-package/noc/1"}

    def update_model_package(self, **kw):
        self.calls.append(("update", kw))

    def list_model_packages(self, **kw):
        return {"ModelPackageSummaryList": [{"ModelPackageArn": "arn:x", "CreationTime": "t"}]}


def test_sagemaker_registry_adapter(model):
    sm = FakeSageMaker()
    reg = SageMakerModelRegistry(sm, "noc-anomaly", "image:1", "s3://b/model.tar.gz")
    rec = reg.register(model, {"precision": 0.9, "recall": 0.5}, {"passed": True})
    kind, kw = sm.calls[0]
    assert kw["ModelApprovalStatus"] == PENDING and kw["ModelPackageGroupName"] == "noc-anomaly"
    with pytest.raises(PermissionError):
        reg.approve(rec.version, "pipeline:auto")
    reg.approve(rec.version, "ml.lead@example.com")
    assert sm.calls[1][1]["ModelApprovalStatus"] == APPROVED
    assert reg.champion().version == "arn:x"


def test_container_steps_end_to_end(tmp_path):
    raw = tmp_path / "raw"
    for split, seeds in (("train", (101, 102)), ("validation", (201,)), ("test", (301,))):
        (raw / split).mkdir(parents=True)
        for s in seeds:
            simulate_day(s).save(raw / split / f"day{s}.npz")
    feats, model_dir, ev = tmp_path / "features", tmp_path / "model", tmp_path / "eval"
    assert steps_main(["features", "--input", str(raw), "--output", str(feats)]) == 0
    assert (
        steps_main(
            [
                "train",
                "--train",
                str(feats / "train"),
                "--validation",
                str(feats / "validation"),
                "--model-dir",
                str(model_dir),
            ]
        )
        == 0
    )
    assert (
        steps_main(["evaluate", "--model-dir", str(model_dir), "--test", str(raw / "test"), "--output", str(ev)]) == 0
    )
    summary = json.loads((ev / "evaluation.json").read_text())
    assert summary["gate"]["passed"] is True


def test_pipeline_definition_structure():
    d = build_definition()
    names = [s["Name"] for s in d["Steps"]]
    assert names == ["BuildFeatures", "Train", "Evaluate", "PromotionGate"]
    gate = d["Steps"][3]["Arguments"]
    assert gate["IfSteps"][0]["Type"] == "RegisterModel"
    assert gate["IfSteps"][0]["Arguments"]["ModelApprovalStatus"] == "PendingManualApproval"
    assert gate["ElseSteps"][0]["Type"] == "Fail"
    assert d["Steps"][2]["PropertyFiles"][0]["FilePath"] == "evaluation.json"
    assert all(
        s["Arguments"].get("NetworkConfig", {"EnableNetworkIsolation": True})["EnableNetworkIsolation"]
        for s in d["Steps"]
        if s["Type"] == "Processing"
    )


def test_committed_pipeline_template_is_current():
    committed = (ROOT / "infra/terraform/pipeline/noc-anomaly-pipeline.json.tftpl").read_text()
    assert committed == render(), "run `noc render-pipeline` and commit the result"
