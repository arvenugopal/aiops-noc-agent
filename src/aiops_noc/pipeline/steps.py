"""Container entry points for the SageMaker Pipeline steps.

Each step reads and writes the standard SageMaker paths, so the same image runs as a processing
job or a training job::

    python -m aiops_noc.pipeline.steps features  --input /opt/ml/processing/input --output /opt/ml/processing/features
    python -m aiops_noc.pipeline.steps train     --train /opt/ml/input/data/train --validation /opt/ml/input/data/validation --model-dir /opt/ml/model
    python -m aiops_noc.pipeline.steps evaluate  --model-dir /opt/ml/processing/model --test /opt/ml/processing/test --output /opt/ml/processing/evaluation

Telemetry arrives as ``.npz`` archives (see ``Telemetry.save``), written to S3 by the ingestion path.
"""

from __future__ import annotations

import argparse
import json
import tarfile
from pathlib import Path

import numpy as np

from aiops_noc.pipeline.evaluate import EvalReport, evaluate_model, promotion_gate
from aiops_noc.pipeline.features import FeatureSet, build_features, concat
from aiops_noc.pipeline.model import AnomalyModel
from aiops_noc.telemetry.simulator import Telemetry


def _save_features(fs: FeatureSet, path: Path) -> None:
    np.savez_compressed(
        path,
        X=fs.X,
        labels=fs.labels,
        minutes=fs.minutes,
        entities=np.array(fs.entities),
        devices=np.array(fs.devices),
        fault_ids=np.array([f or "" for f in fs.fault_ids]),
    )


def _load_features(path: Path) -> FeatureSet:
    with np.load(path, allow_pickle=False) as z:
        return FeatureSet(
            X=z["X"],
            entities=[str(e) for e in z["entities"]],
            devices=[str(d) for d in z["devices"]],
            minutes=z["minutes"],
            labels=z["labels"],
            fault_ids=[str(f) or None for f in z["fault_ids"]],
        )


def step_features(input_dir: Path, output_dir: Path) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for archive in sorted(input_dir.rglob("*.npz")):
        split = archive.parent.name
        (output_dir / split).mkdir(exist_ok=True)
        dest = output_dir / split / archive.name
        _save_features(build_features(Telemetry.load(archive)), dest)
        written.append(dest)
    return written


def step_train(train_dir: Path, validation_dir: Path, model_dir: Path, min_precision: float = 0.85) -> dict:
    train = concat([_load_features(p) for p in sorted(train_dir.glob("*.npz"))])
    val = concat([_load_features(p) for p in sorted(validation_dir.glob("*.npz"))])
    model = AnomalyModel().fit(train.X)
    calibration = model.calibrate(val.X, val.labels, min_precision)
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "model.joblib").write_bytes(model.to_bytes())
    return calibration


def step_evaluate(model_dir: Path, test_dir: Path, output_dir: Path) -> dict:
    tarball = model_dir / "model.tar.gz"
    if tarball.exists():  # SageMaker hands the training output over as a tarball
        with tarfile.open(tarball) as tar:
            tar.extractall(model_dir, filter="data")
    model = AnomalyModel.from_bytes((model_dir / "model.joblib").read_bytes())
    reports: list[EvalReport] = []
    for archive in sorted(test_dir.glob("*.npz")):
        tel = Telemetry.load(archive)
        reports.append(evaluate_model(model, build_features(tel), tel))
    if not reports:
        raise FileNotFoundError(f"no test telemetry in {test_dir}")
    holdout = EvalReport(
        precision=float(np.mean([r.precision for r in reports])),
        recall=float(np.mean([r.recall for r in reports])),
        f1=float(np.mean([r.f1 for r in reports])),
        alert_rows=sum(r.alert_rows for r in reports),
        incident_detection_rate=float(np.mean([r.incident_detection_rate for r in reports])),
        mean_time_to_detect_min=float(np.nanmean([r.mean_time_to_detect_min for r in reports])),
        optic_lead_time_min=None,
    )
    gate = promotion_gate(holdout)
    summary = {"model": holdout.to_dict(), "gate": gate.to_dict(), "threshold": model.threshold}
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "evaluation.json").write_text(json.dumps(summary, indent=2))
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aiops_noc.pipeline.steps")
    sub = ap.add_subparsers(dest="step", required=True)
    f = sub.add_parser("features")
    f.add_argument("--input", type=Path, default=Path("/opt/ml/processing/input"))
    f.add_argument("--output", type=Path, default=Path("/opt/ml/processing/features"))
    t = sub.add_parser("train")
    t.add_argument("--train", type=Path, default=Path("/opt/ml/input/data/train"))
    t.add_argument("--validation", type=Path, default=Path("/opt/ml/input/data/validation"))
    t.add_argument("--model-dir", type=Path, default=Path("/opt/ml/model"))
    t.add_argument("--min-precision", type=float, default=0.85)
    e = sub.add_parser("evaluate")
    e.add_argument("--model-dir", type=Path, default=Path("/opt/ml/processing/model"))
    e.add_argument("--test", type=Path, default=Path("/opt/ml/processing/test"))
    e.add_argument("--output", type=Path, default=Path("/opt/ml/processing/evaluation"))
    args = ap.parse_args(argv)
    if args.step == "features":
        print(json.dumps({"written": [str(p) for p in step_features(args.input, args.output)]}))
    elif args.step == "train":
        print(json.dumps(step_train(args.train, args.validation, args.model_dir, args.min_precision)))
    else:
        print(json.dumps(step_evaluate(args.model_dir, args.test, args.output)["gate"]))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
