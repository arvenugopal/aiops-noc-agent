import json

import numpy as np
import pytest

from aiops_noc.pipeline.drift import FeedbackStats, RetrainPolicy, decide_retrain, measure_drift, psi
from aiops_noc.pipeline.features import FEATURE_NAMES, build_features
from aiops_noc.pipeline.serve import input_fn, model_fn, output_fn, predict_fn, score_telemetry
from aiops_noc.telemetry.simulator import Simulator


def test_psi_basics():
    assert psi([0.5, 0.5], np.array([0.5, 0.5])) == pytest.approx(0.0)
    assert psi([0.5, 0.5], np.array([0.9, 0.1])) > 0.25


@pytest.fixture(scope="module")
def quiet_day():
    return Simulator(seed=900).run(scenario=())


def test_no_drift_on_a_normal_day(model, quiet_day):
    report = measure_drift(model, build_features(quiet_day).X)
    assert report.max_feature[1] < 0.1
    assert decide_retrain(report).severity == "none"


def test_traffic_growth_triggers_retrain(model, quiet_day):
    grown = Simulator(seed=900).run(scenario=())
    grown.interfaces[:, :, 0] = (grown.interfaces[:, :, 0] * 1.4).clip(0, 0.99)
    decision = decide_retrain(measure_drift(model, build_features(grown).X))
    assert decision.retrain and "util" in decision.reasons[0]


def test_feedback_and_age_trigger_retrain(model, quiet_day):
    report = measure_drift(model, build_features(quiet_day).X)
    poor = FeedbackStats(true_positive=15, false_positive=25)
    assert decide_retrain(report, poor).retrain
    assert not decide_retrain(report, FeedbackStats(true_positive=5, false_positive=5)).retrain  # too few labels
    assert decide_retrain(report, model_age_days=45).retrain
    assert decide_retrain(report, policy=RetrainPolicy(psi_watch=0.0)).severity == "watch"


def test_score_telemetry_emits_explained_anomalies(model, reference_day):
    anomalies = score_telemetry(model, reference_day)
    assert anomalies and all(a.score >= model.threshold for a in anomalies)
    assert all(len(a.top_features) == 3 for a in anomalies)
    assert anomalies[0].model_version == model.version


def test_sagemaker_handler_contract(tmp_path, model, reference_day):
    (tmp_path / "model.joblib").write_bytes(model.to_bytes())
    loaded = model_fn(str(tmp_path))
    fs = build_features(reference_day)
    body = json.dumps({"instances": fs.X[:3].tolist(), "entities": fs.entities[:3]})
    out = json.loads(output_fn(predict_fn(input_fn(body), loaded)))
    assert len(out["predictions"]) == 3 and set(out["predictions"][0]) >= {"entity", "score", "anomalous"}


@pytest.mark.parametrize(
    "body,ctype",
    [
        ("{}", "application/json"),
        (json.dumps({"instances": [[1, 2]]}), "application/json"),
        ("x", "text/csv"),
    ],
)
def test_sagemaker_input_validation(body, ctype):
    with pytest.raises(ValueError):
        input_fn(body, ctype)


def test_feature_order_is_documented():
    assert FEATURE_NAMES[0] == "util_mean" and FEATURE_NAMES[-1] == "cpu"
