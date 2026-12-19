# ADR 0001: Isolation Forest on engineered features for anomaly detection

Status: accepted, 2026-12-19

## Context
The NOC has years of telemetry but very few faults labelled with a confirmed root cause. Engineers
must understand why something was flagged before they act on it. The model retrains weekly and
whenever drift is detected, and scores every interface every five minutes.

## Options
1. Static thresholds (status quo): no training, but late and noisy.
2. Deep sequence models (LSTM or transformer autoencoders): strong on raw series, but need GPUs or
   long CPU training, more data, and give no per-alert reason an engineer will accept.
3. Isolation Forest on readable features: unsupervised, trains in seconds, scores in microseconds,
   and with robust z-scores each alert names its top features.

## Decision
Option 3. Labels are used only to calibrate the alert threshold to a precision target and to judge
candidates at the promotion gate.

## Consequences
- Features carry the domain knowledge (baselines against each interface's own history, rx slope),
  so they must be versioned with the model (`FEATURE_SCHEMA_VERSION`).
- One model for all interfaces; per-role models are a later option if precision differs by role.
- Window recall is moderate by design; incident-level detection and lead time are the operating
  metrics.
