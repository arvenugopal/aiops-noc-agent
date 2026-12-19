"""Real-time scoring.

``score_telemetry`` turns a telemetry buffer into ``Anomaly`` events for the NOC agent. The module
also implements the SageMaker inference handler contract (``model_fn``, ``input_fn``,
``predict_fn``, ``output_fn``) so the same model artifact runs behind a SageMaker serverless
endpoint without a second implementation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from aiops_noc.models import Anomaly
from aiops_noc.pipeline.features import FEATURE_NAMES, WINDOW, build_features
from aiops_noc.pipeline.model import AnomalyModel
from aiops_noc.telemetry.simulator import Telemetry


def score_telemetry(model: AnomalyModel, tel: Telemetry, stride: int = WINDOW) -> list[Anomaly]:
    fs = build_features(tel, stride=stride)
    if not len(fs):
        return []
    scores = model.score(fs.X)
    out: list[Anomaly] = []
    for i in np.flatnonzero(scores >= model.threshold):
        out.append(
            Anomaly(
                anomaly_id=f"N{len(out) + 1:05d}",
                minute=int(fs.minutes[i]),
                entity=fs.entities[i],
                device=fs.devices[i],
                score=round(float(scores[i]), 4),
                model_version=model.version,
                top_features=model.explain(fs.X[i]),
            )
        )
    return out


# ---------------------------------------------------------------- SageMaker inference contract
def model_fn(model_dir: str) -> AnomalyModel:
    return AnomalyModel.from_bytes((Path(model_dir) / "model.joblib").read_bytes())


def input_fn(body: str | bytes, content_type: str = "application/json") -> dict[str, Any]:
    if content_type != "application/json":
        raise ValueError(f"unsupported content type {content_type}")
    payload = json.loads(body)
    rows = payload.get("instances")
    if not isinstance(rows, list) or not rows:
        raise ValueError("payload needs a non-empty 'instances' list")
    X = np.asarray(rows, dtype=float)
    if X.ndim != 2 or int(np.shape(X)[-1]) != len(FEATURE_NAMES):
        raise ValueError(f"each instance needs {len(FEATURE_NAMES)} features in order {list(FEATURE_NAMES)}")
    entities = payload.get("entities") or [f"row{i}" for i in range(len(X))]
    return {"X": X, "entities": entities}


def predict_fn(data: dict[str, Any], model: AnomalyModel) -> list[dict[str, Any]]:
    scores = model.score(data["X"])
    return [
        {
            "entity": ent,
            "score": round(float(s), 4),
            "anomalous": bool(s >= model.threshold),
            "top_features": [list(t) for t in model.explain(x)] if s >= model.threshold else [],
            "model_version": model.version,
        }
        for ent, s, x in zip(data["entities"], scores, data["X"], strict=True)
    ]


def output_fn(prediction: list[dict[str, Any]], accept: str = "application/json") -> str:
    return json.dumps({"predictions": prediction})
