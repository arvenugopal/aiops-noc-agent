import numpy as np
import pytest

from aiops_noc.pipeline.features import FEATURE_NAMES, WARMUP, build_features, concat
from aiops_noc.pipeline.model import AnomalyModel


def test_feature_matrix_shape_and_labels(reference_day):
    fs = build_features(reference_day)
    assert fs.X.shape[1] == len(FEATURE_NAMES)
    assert len(fs) == len(fs.entities) == len(fs.labels)
    assert fs.minutes.min() >= WARMUP
    assert np.isfinite(fs.X).all()
    assert 0 < fs.labels.mean() < 0.1
    assert {f for f in fs.fault_ids if f} == {f.fault_id for f in reference_day.faults}


def test_optic_features_move_before_failure(reference_day):
    fs = build_features(reference_day)
    optic = next(f for f in reference_day.faults if f.kind == "optic_degradation")
    j = FEATURE_NAMES.index("rx_drop_db")
    rows = [
        i
        for i, (e, m) in enumerate(zip(fs.entities, fs.minutes, strict=True))
        if e == optic.root_entity and optic.start + 20 <= m < optic.failure_minute
    ]
    assert fs.X[rows, j].min() > 1.5


def test_concat():
    from aiops_noc.telemetry.simulator import Simulator

    a = build_features(Simulator(seed=1).run(minutes=200, scenario=()))
    b = build_features(Simulator(seed=2).run(minutes=200, scenario=()))
    c = concat([a, b])
    assert len(c) == len(a) + len(b)


def test_model_rejects_wrong_width():
    with pytest.raises(ValueError):
        AnomalyModel().fit(np.zeros((10, 3)))


def test_untrained_model_refuses_to_score():
    with pytest.raises(RuntimeError):
        AnomalyModel().score(np.zeros((1, len(FEATURE_NAMES))))


def test_model_scores_faults_higher(model, reference_day):
    fs = build_features(reference_day)
    s = model.score(fs.X)
    assert s[fs.labels == 1].mean() > s[fs.labels == 0].mean() + 0.05
    assert s.min() > 0 and s.max() < 1


def test_explain_names_optics_for_failing_optic(model, reference_day):
    fs = build_features(reference_day)
    optic = next(f for f in reference_day.faults if f.kind == "optic_degradation")
    i = next(
        i
        for i, (e, m) in enumerate(zip(fs.entities, fs.minutes, strict=True))
        if e == optic.root_entity and m == optic.start + 40
    )
    names = [n for n, _ in model.explain(fs.X[i])]
    assert set(names) & {"rx_drop_db", "rx_slope", "crc_log"}


def test_persistence_roundtrip(model):
    back = AnomalyModel.from_bytes(model.to_bytes())
    x = np.random.default_rng(0).normal(size=(5, len(FEATURE_NAMES)))
    assert np.allclose(back.score(x), model.score(x))
    assert back.threshold == model.threshold
    assert back.metadata()["feature_names"] == list(FEATURE_NAMES)


def test_from_bytes_rejects_other_objects():
    import io

    import joblib

    buf = io.BytesIO()
    joblib.dump({"not": "a model"}, buf)
    with pytest.raises(TypeError):
        AnomalyModel.from_bytes(buf.getvalue())
