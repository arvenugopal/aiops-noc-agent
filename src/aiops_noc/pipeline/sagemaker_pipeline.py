"""Builds the SageMaker Pipeline definition as JSON, without the SageMaker SDK at deploy time.

Terraform deploys the pipeline with ``aws_sagemaker_pipeline`` and a ``templatefile`` of this JSON,
so infrastructure and pipeline change together in one plan. ``scripts/render_pipeline.py`` writes
the template into ``infra/terraform/pipeline/``; a test fails if the committed file drifts from
this generator.

Steps: BuildFeatures (processing) -> Train (training) -> Evaluate (processing, writes
``evaluation.json``) -> PromotionGate (condition on ``gate.passed``) -> RegisterCandidate
(model package, ``PendingManualApproval``) or GateFailed (fail step with the reasons).
"""

from __future__ import annotations

import json
from typing import Any

# Placeholders filled by Terraform's templatefile().
ROLE = "${role_arn}"
IMAGE = "${image_uri}"
BUCKET = "${bucket}"
GROUP = "${model_package_group}"
KMS = "${kms_key_arn}"


def _param(name: str) -> dict[str, str]:
    return {"Get": f"Parameters.{name}"}


def _processing(name: str, command: list[str], inputs: list[dict], outputs: list[dict]) -> dict[str, Any]:
    return {
        "Name": name,
        "Type": "Processing",
        "Arguments": {
            "ProcessingResources": {
                "ClusterConfig": {
                    "InstanceType": _param("ProcessingInstanceType"),
                    "InstanceCount": 1,
                    "VolumeSizeInGB": 30,
                    "VolumeKmsKeyId": KMS,
                }
            },
            "AppSpecification": {"ImageUri": IMAGE, "ContainerEntrypoint": command},
            "RoleArn": ROLE,
            "ProcessingInputs": inputs,
            "ProcessingOutputConfig": {"Outputs": outputs, "KmsKeyId": KMS},
            "StoppingCondition": {"MaxRuntimeInSeconds": 3600},
            "NetworkConfig": {"EnableNetworkIsolation": True},
        },
    }


def _s3_input(name: str, uri: Any, dest: str) -> dict[str, Any]:
    return {
        "InputName": name,
        "S3Input": {
            "S3Uri": uri,
            "LocalPath": dest,
            "S3DataType": "S3Prefix",
            "S3InputMode": "File",
            "S3DataDistributionType": "FullyReplicated",
        },
    }


def _s3_output(name: str, src: str, uri: str) -> dict[str, Any]:
    return {"OutputName": name, "S3Output": {"S3Uri": uri, "LocalPath": src, "S3UploadMode": "EndOfJob"}}


def build_definition() -> dict[str, Any]:
    features_uri = f"s3://{BUCKET}/pipeline/features"
    eval_uri = f"s3://{BUCKET}/pipeline/evaluation"
    features = _processing(
        "BuildFeatures",
        ["python3", "-m", "aiops_noc.pipeline.steps", "features"],
        [_s3_input("telemetry", _param("TelemetryUri"), "/opt/ml/processing/input")],
        [_s3_output("features", "/opt/ml/processing/features", features_uri)],
    )
    train = {
        "Name": "Train",
        "Type": "Training",
        "DependsOn": ["BuildFeatures"],
        "Arguments": {
            "AlgorithmSpecification": {
                "TrainingImage": IMAGE,
                "TrainingInputMode": "File",
                "ContainerEntrypoint": ["python3", "-m", "aiops_noc.pipeline.steps", "train"],
            },
            "RoleArn": ROLE,
            "OutputDataConfig": {"S3OutputPath": f"s3://{BUCKET}/pipeline/models", "KmsKeyId": KMS},
            "ResourceConfig": {
                "InstanceType": _param("TrainingInstanceType"),
                "InstanceCount": 1,
                "VolumeSizeInGB": 30,
                "VolumeKmsKeyId": KMS,
            },
            "StoppingCondition": {"MaxRuntimeInSeconds": 3600},
            "EnableNetworkIsolation": True,
            "InputDataConfig": [
                {
                    "ChannelName": ch,
                    "DataSource": {
                        "S3DataSource": {
                            "S3DataType": "S3Prefix",
                            "S3Uri": f"{features_uri}/{ch}",
                            "S3DataDistributionType": "FullyReplicated",
                        }
                    },
                }
                for ch in ("train", "validation")
            ],
        },
    }
    evaluate = _processing(
        "Evaluate",
        ["python3", "-m", "aiops_noc.pipeline.steps", "evaluate"],
        [
            _s3_input("model", {"Get": "Steps.Train.ModelArtifacts.S3ModelArtifacts"}, "/opt/ml/processing/model"),
            _s3_input(
                "test",
                {"Std:Join": {"On": "/", "Values": [_param("TelemetryUri"), "test"]}},
                "/opt/ml/processing/test",
            ),
        ],
        [_s3_output("evaluation", "/opt/ml/processing/evaluation", eval_uri)],
    )
    evaluate["DependsOn"] = ["Train"]
    evaluate["PropertyFiles"] = [
        {"PropertyFileName": "EvaluationReport", "OutputName": "evaluation", "FilePath": "evaluation.json"}
    ]
    register = {
        "Name": "RegisterCandidate",
        "Type": "RegisterModel",
        "Arguments": {
            "ModelPackageGroupName": GROUP,
            "ModelApprovalStatus": "PendingManualApproval",
            "InferenceSpecification": {
                "Containers": [
                    {"Image": IMAGE, "ModelDataUrl": {"Get": "Steps.Train.ModelArtifacts.S3ModelArtifacts"}}
                ],
                "SupportedContentTypes": ["application/json"],
                "SupportedResponseMIMETypes": ["application/json"],
            },
            "ModelMetrics": {
                "ModelQuality": {
                    "Statistics": {"ContentType": "application/json", "S3Uri": f"{eval_uri}/evaluation.json"}
                }
            },
        },
    }
    fail = {
        "Name": "GateFailed",
        "Type": "Fail",
        "Arguments": {"ErrorMessage": "Candidate failed the promotion gate; see evaluation.json for reasons."},
    }
    gate = {
        "Name": "PromotionGate",
        "Type": "Condition",
        "DependsOn": ["Evaluate"],
        "Arguments": {
            "Conditions": [
                {
                    "Type": "Equals",
                    "LeftValue": {
                        "Std:JsonGet": {
                            "PropertyFile": {"Get": "Steps.Evaluate.PropertyFiles.EvaluationReport"},
                            "Path": "gate.passed",
                        }
                    },
                    "RightValue": True,
                }
            ],
            "IfSteps": [register],
            "ElseSteps": [fail],
        },
    }
    return {
        "Version": "2020-12-01",
        "Metadata": {},
        "Parameters": [
            {"Name": "TelemetryUri", "Type": "String", "DefaultValue": f"s3://{BUCKET}/telemetry/curated"},
            {"Name": "ProcessingInstanceType", "Type": "String", "DefaultValue": "ml.m5.large"},
            {"Name": "TrainingInstanceType", "Type": "String", "DefaultValue": "ml.m5.large"},
        ],
        "Steps": [features, train, evaluate, gate],
    }


def render() -> str:
    return json.dumps(build_definition(), indent=2, sort_keys=True) + "\n"
