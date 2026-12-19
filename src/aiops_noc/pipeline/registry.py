"""Model registry with the same lifecycle as the SageMaker Model Registry.

Candidates are registered as ``PendingManualApproval`` when they pass the gate and ``Rejected`` when
they fail. A named person approves a candidate, which makes it the champion that serving loads.
Locally the registry is a directory; on AWS the same calls go to a SageMaker model package group,
and an EventBridge rule on the approval event updates the endpoint.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from aiops_noc.pipeline.model import AnomalyModel

PENDING, APPROVED, REJECTED = "PendingManualApproval", "Approved", "Rejected"


@dataclass
class ModelRecord:
    version: str
    status: str
    metrics: dict[str, Any]
    gate: dict[str, Any]
    metadata: dict[str, Any]
    created_at: str
    approved_by: str | None = None
    approved_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class Registry(Protocol):
    def register(self, model: AnomalyModel, metrics: dict[str, Any], gate: dict[str, Any]) -> ModelRecord: ...
    def approve(self, version: str, approver: str) -> ModelRecord: ...
    def champion(self) -> ModelRecord | None: ...


class LocalModelRegistry:
    def __init__(self, root: str | Path, group: str = "noc-anomaly") -> None:
        self.root = Path(root) / group
        self.root.mkdir(parents=True, exist_ok=True)
        self.group = group

    def _records(self) -> list[ModelRecord]:
        out = []
        for meta in sorted(self.root.glob("v*/record.json")):
            out.append(ModelRecord(**json.loads(meta.read_text())))
        return sorted(out, key=lambda r: int(r.version.rsplit("v", 1)[1]))

    def _save(self, rec: ModelRecord) -> None:
        (self.root / rec.version.rsplit("-", 1)[1] / "record.json").write_text(json.dumps(rec.to_dict(), indent=2))

    def register(self, model: AnomalyModel, metrics: dict[str, Any], gate: dict[str, Any]) -> ModelRecord:
        n = len(self._records()) + 1
        version = f"{self.group}-v{n}"
        model.version = version
        folder = self.root / f"v{n}"
        folder.mkdir(parents=True, exist_ok=False)
        (folder / "model.joblib").write_bytes(model.to_bytes())
        rec = ModelRecord(
            version=version,
            status=PENDING if gate.get("passed") else REJECTED,
            metrics=metrics,
            gate=gate,
            metadata=model.metadata(),
            created_at=datetime.now(UTC).isoformat(),
        )
        self._save(rec)
        return rec

    def get(self, version: str) -> ModelRecord:
        for rec in self._records():
            if rec.version == version:
                return rec
        raise KeyError(version)

    def approve(self, version: str, approver: str) -> ModelRecord:
        if not approver or approver.startswith("agent:") or approver.startswith("pipeline:"):
            raise PermissionError("model promotion needs a named human approver")
        rec = self.get(version)
        if rec.status != PENDING:
            raise ValueError(f"{version} is {rec.status}; only {PENDING} models can be approved")
        rec.status, rec.approved_by, rec.approved_at = APPROVED, approver, datetime.now(UTC).isoformat()
        self._save(rec)
        return rec

    def champion(self) -> ModelRecord | None:
        approved = [r for r in self._records() if r.status == APPROVED]
        return approved[-1] if approved else None

    def load(self, version: str | None = None) -> AnomalyModel:
        rec = self.get(version) if version else self.champion()
        if rec is None:
            raise LookupError("no approved model in the registry")
        folder = self.root / rec.version.rsplit("-", 1)[1]
        return AnomalyModel.from_bytes((folder / "model.joblib").read_bytes())


class SageMakerModelRegistry:
    """Same contract against a SageMaker model package group. The boto3 client is injected."""

    def __init__(self, client: Any, group: str, image_uri: str, artifact_s3_uri: str) -> None:
        self.client, self.group = client, group
        self.image_uri, self.artifact_s3_uri = image_uri, artifact_s3_uri

    def register(self, model: AnomalyModel, metrics: dict[str, Any], gate: dict[str, Any]) -> ModelRecord:
        resp = self.client.create_model_package(
            ModelPackageGroupName=self.group,
            ModelPackageDescription=f"Isolation Forest, threshold {model.threshold:.4f}",
            InferenceSpecification={
                "Containers": [{"Image": self.image_uri, "ModelDataUrl": self.artifact_s3_uri}],
                "SupportedContentTypes": ["application/json"],
                "SupportedResponseMIMETypes": ["application/json"],
            },
            ModelApprovalStatus=PENDING if gate.get("passed") else REJECTED,
            CustomerMetadataProperties={
                "threshold": f"{model.threshold:.6f}",
                "training_fingerprint": model.training_fingerprint,
                "precision": str(metrics.get("precision")),
                "recall": str(metrics.get("recall")),
                "gate": "passed" if gate.get("passed") else "failed",
            },
        )
        arn = resp["ModelPackageArn"]
        return ModelRecord(
            version=arn,
            status=PENDING if gate.get("passed") else REJECTED,
            metrics=metrics,
            gate=gate,
            metadata=model.metadata(),
            created_at=datetime.now(UTC).isoformat(),
        )

    def approve(self, version: str, approver: str) -> ModelRecord:
        if not approver or approver.startswith(("agent:", "pipeline:")):
            raise PermissionError("model promotion needs a named human approver")
        self.client.update_model_package(
            ModelPackageArn=version,
            ModelApprovalStatus=APPROVED,
            ApprovalDescription=f"Approved by {approver}",
        )
        return ModelRecord(version, APPROVED, {}, {}, {}, datetime.now(UTC).isoformat(), approver)

    def champion(self) -> ModelRecord | None:
        resp = self.client.list_model_packages(
            ModelPackageGroupName=self.group,
            ModelApprovalStatus=APPROVED,
            SortBy="CreationTime",
            SortOrder="Descending",
            MaxResults=1,
        )
        items = resp.get("ModelPackageSummaryList", [])
        if not items:
            return None
        return ModelRecord(items[0]["ModelPackageArn"], APPROVED, {}, {}, {}, str(items[0].get("CreationTime")))
