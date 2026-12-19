"""The anomaly model: robust scaling plus an Isolation Forest, with a calibrated alert threshold.

Why this model and not a deep one: NOC telemetry has few labelled faults, operators need to know
why a window was flagged, and the model has to retrain in minutes on CPU. An Isolation Forest
trains without labels, scores in microseconds, and with robust per-feature z-scores it can say
"rx_drop_db and crc_log" in plain terms. Labels are used only to pick the alert threshold and to
judge the model, which is how a NOC would use the few incidents it has confirmed.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import RobustScaler

from aiops_noc.pipeline.features import FEATURE_NAMES, FEATURE_SCHEMA_VERSION

DRIFT_BINS = 10


def data_fingerprint(X: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(X.round(6)).tobytes()).hexdigest()[:16]


@dataclass
class AnomalyModel:
    n_estimators: int = 200
    max_samples: int = 512
    random_state: int = 42
    threshold: float = 0.6
    version: str = "unregistered"
    feature_names: tuple[str, ...] = FEATURE_NAMES
    schema_version: str = FEATURE_SCHEMA_VERSION
    training_fingerprint: str = ""
    reference_bins: dict[str, list[float]] = field(default_factory=dict)
    reference_freq: dict[str, list[float]] = field(default_factory=dict)
    reference_score_freq: list[float] = field(default_factory=list)
    _scaler: RobustScaler | None = None
    _forest: IsolationForest | None = None

    # ------------------------------------------------------------------ train
    def fit(self, X: np.ndarray) -> AnomalyModel:
        if X.shape[1] != len(self.feature_names):
            raise ValueError(f"expected {len(self.feature_names)} features, got {X.shape[1]}")
        self._scaler = RobustScaler(quantile_range=(10.0, 90.0)).fit(X)
        self._scaler.scale_ = np.where(self._scaler.scale_ < 1e-3, 1e-3, self._scaler.scale_)
        self._forest = IsolationForest(
            n_estimators=self.n_estimators,
            max_samples=min(self.max_samples, len(X)),
            contamination="auto",
            random_state=self.random_state,
        ).fit(self._scaler.transform(X))
        self.training_fingerprint = data_fingerprint(X)
        self._capture_reference(X)
        return self

    def _capture_reference(self, X: np.ndarray) -> None:
        """Store per-feature histograms of the training data; drift is measured against them."""
        for j, name in enumerate(self.feature_names):
            edges = np.unique(np.quantile(X[:, j], np.linspace(0, 1, DRIFT_BINS + 1)))
            if len(edges) < 3:
                edges = np.array([X[:, j].min() - 1e-6, X[:, j].min() + 1e-6, X[:, j].max() + 1e-6])
            freq = np.histogram(np.clip(X[:, j], edges[0], edges[-1]), bins=edges)[0] / len(X)
            self.reference_bins[name] = edges.tolist()
            self.reference_freq[name] = freq.tolist()
        scores = self.score(X)
        self.reference_score_freq = (np.histogram(scores, bins=np.linspace(0, 1, 21))[0] / len(X)).tolist()

    # ------------------------------------------------------------------ score
    def _check(self) -> tuple[RobustScaler, IsolationForest]:
        if self._scaler is None or self._forest is None:
            raise RuntimeError("model is not trained")
        return self._scaler, self._forest

    def score(self, X: np.ndarray) -> np.ndarray:
        """Isolation Forest anomaly score in (0, 1); about 0.5 is ordinary, near 1 is isolated fast."""
        scaler, forest = self._check()
        return -forest.score_samples(scaler.transform(X))

    def predict(self, X: np.ndarray) -> np.ndarray:
        return (self.score(X) >= self.threshold).astype(int)

    def explain(self, x: np.ndarray, top: int = 3) -> tuple[tuple[str, float], ...]:
        """Top features by robust z-score: the plain-language reason a window was flagged."""
        scaler, _ = self._check()
        z = scaler.transform(x.reshape(1, -1))[0]
        order = np.argsort(-np.abs(z))[:top]
        return tuple((self.feature_names[i], round(float(z[i]), 2)) for i in order)

    # ------------------------------------------------------------------ calibrate
    def calibrate(self, X: np.ndarray, y: np.ndarray, min_precision: float = 0.9) -> dict[str, float]:
        """Pick the lowest threshold that keeps precision at or above the target on validation data."""
        scores = self.score(X)
        best = {"threshold": float(np.quantile(scores, 0.995)), "precision": 0.0, "recall": 0.0}
        for thr in np.unique(np.quantile(scores, np.linspace(0.80, 0.9995, 400))):
            pred = scores >= thr
            tp = int((pred & (y == 1)).sum())
            fp = int((pred & (y == 0)).sum())
            if tp == 0:
                continue
            precision = tp / (tp + fp)
            recall = tp / max(int((y == 1).sum()), 1)
            if precision >= min_precision and recall > best["recall"]:
                best = {"threshold": float(thr), "precision": precision, "recall": recall}
        self.threshold = best["threshold"]
        return best

    # ------------------------------------------------------------------ persistence
    def to_bytes(self) -> bytes:
        buf = io.BytesIO()
        joblib.dump(self, buf)
        return buf.getvalue()

    @staticmethod
    def from_bytes(blob: bytes) -> AnomalyModel:
        model = joblib.load(io.BytesIO(blob))
        if not isinstance(model, AnomalyModel):
            raise TypeError("artifact is not an AnomalyModel")
        return model

    def metadata(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "algorithm": "IsolationForest+RobustScaler",
            "n_estimators": self.n_estimators,
            "threshold": self.threshold,
            "feature_names": list(self.feature_names),
            "feature_schema_version": self.schema_version,
            "training_fingerprint": self.training_fingerprint,
        }
