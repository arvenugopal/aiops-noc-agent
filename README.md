# AIOps NOC on AWS: anomaly detection pipeline and a human-approved NOC agent

## Description

An end-to-end AIOps reference build for a network operations centre (NOC). A machine-learning
pipeline learns what normal looks like for every interface in a data centre fabric and flags what
does not. An AI agent on Amazon Bedrock AgentCore takes those anomalies together with the alarms
the NOC already receives, groups them into incidents, investigates with read-only tools, names the
most likely root cause with its evidence, and proposes a fix from an approved runbook. Nothing
touches a device until named engineers approve that exact change, and every step the agent takes
is written to a tamper-evident log that can be replayed.

This is a production-grade reference build: it is designed, tested and packaged the way a
production service would be, with AWS infrastructure as code for Singapore (ap-southeast-1). It
has not been deployed, and nothing here claims to run in production. Network data is simulated,
because real NOC telemetry cannot be published; see [Limits](#limits-and-what-changes-with-real-data).

## Try the NOC console

[**Open the console**](https://arvenugopal.github.io/aiops-noc-agent/demo/): a browser replay of the
agent working through three simulated days. Watch alarms and model anomalies arrive, open an
incident to see what the agent checked and why it named that root cause, then approve or reject the
proposed change yourself. The approval is bound to the proposal's SHA-256, high-risk changes need
two different engineers, and the decision log is re-verified with SHA-256 in your browser, including
a button that tampers with a record so you can watch verification fail. Nothing to install, no cloud
account, no model endpoint: the page is static and every number in it comes from this code
(`noc site` records it; `noc web` serves it locally for any day you choose).

## Objective

Show, with working code and measured results, how to take a NOC from alarm-driven firefighting to
evidence-driven operations without handing the network to an unsupervised AI:

- **See faults earlier.** Catch degradation that static thresholds miss, such as an optic losing
  receive power, early enough to drain the link before it fails.
- **Cut the noise.** Turn an alarm storm into one incident per fault, with a root cause and the
  evidence behind it.
- **Keep people in charge.** The agent diagnoses and proposes; engineers approve; code executes
  only the approved change, with pre-checks, post-checks and automatic rollback.
- **Prove every decision.** A hash-chained decision log records each tool call, model reply and
  approval, and any incident can be replayed to the same decision for audit or review.
- **Keep the model honest over time.** Drift monitoring, a promotion gate and a named approver for
  every new model version.

## Use cases

| Scenario | Who uses it | What changes for them | What it relies on |
| --- | --- | --- | --- |
| Telco or ISP NOC, regional backbone and data centres | NOC L1 and L2 engineers | One incident card with root cause and fix instead of 30 alarms | Correlation, RCA, runbook proposals |
| Enterprise data centre fabric (bank, insurer, government) | Network operations and change board | Failing optics drained before they cause an outage, inside change control | Early anomaly detection, approval workflow |
| Managed service provider running many customer networks | Service delivery leads | Consistent triage at 03:00, with an audit trail per customer | Decision log, replay, tenant field |
| Internet edge and peering | Peering and security engineers | DDoS and BGP policy errors identified with the evidence and the rollback ready | Edge-specific rules, RTBH and rollback runbooks |
| Post-incident review and audit | Problem managers, auditors, regulators | "Why did the system restart that process?" answered from the record | Hash-chained log, deterministic replay |

## Results on simulated telemetry

Measured by the code in this repo (`make benchmark`, `noc demo`). Hold-out days use simulation
seeds that were not used for training or for tuning the rules. Full output:
[reports/benchmark-summary.json](reports/benchmark-summary.json) and
[reports/model-evaluation.json](reports/model-evaluation.json).

| Measure | Threshold NMS (today) | This build |
| --- | --- | --- |
| Faults detected (3 hold-out days, 18 faults) | 100% | 100% |
| Mean time from fault start to first alert | 9.4 min | 4.1 min |
| Warning before a degrading optic fails | 17.7 min | 49.3 min (model alert); fix proposed a median 35 min before failure |
| Interface-window precision / recall | 0.79 / 0.11 | 0.87 / 0.53 |
| What the NOC looks at per day (40 hold-out days) | 50 raw alarms | 14.8 incidents: about 6 faults with a fix proposed, 9 short bursts closed as no action |
| Root cause correct (240 faults, 40 hold-out days) | n/a | 240 / 240 |
| Benign bursts correctly left alone | n/a | 351 / 351 |
| Incidents that replay to the identical decision | n/a | 591 / 591 |

The 100% root-cause figure is on synthetic data whose fault signatures the rules were written for.
Expect lower on a real network; that is why the rollout starts in shadow mode (see the
[case study](docs/case-study.md#rollout-plan)).

## Architecture

```mermaid
flowchart LR
    subgraph Network[Network estate]
        D[Routers and switches]
    end
    D -->|syslog| FH[Kinesis Firehose<br/>Lambda: parse, redact]
    D -->|streaming counters| CW[CloudWatch metrics<br/>threshold alarms]
    FH --> S3[(S3 telemetry lake<br/>KMS, versioned)]
    CW -->|alarm state change| EB[EventBridge] --> ING[Lambda ingest] --> SIG[(DynamoDB signals)]
    FH --> SIG

    subgraph ML[AIOps ML pipeline]
        S3 --> SMP[SageMaker Pipeline<br/>features, train, evaluate]
        SMP --> GATE{Promotion gate}
        GATE -->|pass| REG[Model registry<br/>PendingManualApproval]
        REG -->|named approver| EP[Scoring endpoint]
        DRIFT[Lambda drift monitor<br/>PSI, feedback, age] -->|retrain| SMP
    end
    EP -->|anomalies with reasons| SIG

    subgraph Agent[NOC agent]
        COR[Lambda correlator<br/>topology-aware] --> SFN[Step Functions<br/>incident workflow]
        SFN --> AC[AgentCore Runtime<br/>agent loop]
        AC <--> BR[Bedrock model<br/>+ Guardrail]
        AC --> TOOLS[Read-only tools]
        AC --> LOG[(Decision log<br/>hash-chained, append-only)]
    end
    SIG --> COR
    SFN -->|waitForTaskToken| APR[Approval API<br/>API Gateway + Cognito MFA]
    APR -->|SendTaskSuccess| SFN
    SFN --> EX[Lambda executor<br/>pre-checks, apply, post-checks, rollback]
    EX -.->|only after approval, live flag off by default| D
    KS[SSM kill switch] -.-> AC
    KS -.-> EX
```

How one incident flows, and why each piece is where it is, is in
[docs/architecture.md](docs/architecture.md). The design decisions are recorded as ADRs in
[docs/adr](docs/adr).

## What it shows

| Area | How it is done here |
| --- | --- |
| Realistic data | A 16-device, 60-interface fabric with diurnal traffic, syslog in network OS format, benign micro-bursts, and five labelled fault types: fibre cut, degrading optic, BGP policy error, control-plane CPU runaway, DDoS. |
| Feature engineering | Eleven readable features per interface window (utilisation shift against its own last hour, receive power against its own six-hour level, rx slope, CRC and drop rates, syslog volume, device CPU), shared by training and serving. |
| Model | Robust scaling and an Isolation Forest, threshold calibrated on validation data to a precision target, per-alert explanation by feature. Trains in seconds on CPU. |
| Evaluation and gate | Window, incident and early-warning metrics against ground truth, side by side with the legacy threshold NMS; promotion blocked below floors or on regression against the champion. |
| Registry | SageMaker Model Registry lifecycle (PendingManualApproval, Approved, Rejected); the pipeline itself can never approve. |
| Drift and retraining | PSI per feature against the training histogram, operator-confirmed alert precision, model age; a retrain re-runs the full gate. |
| Correlation | Topology-aware grouping (one hop, plus redundant siblings such as edge1 and edge2), one-off anomaly suppression, re-investigation when an incident grows. |
| Agent | Bedrock Converse with a guardrail; strict JSON step protocol; eight read-only tools with argument validation; tools cannot read past the incident's time. |
| Trust boundary | Rule-based hypotheses decide what is supported; a model conclusion that the evidence does not support is replaced, and citations to evidence that does not exist are removed. |
| Change control | Runbook catalogue only (no free-form commands), approval bound to the proposal's SHA-256, named approvers in a Cognito group with MFA, two approvers for high-risk changes, expiry, freeze windows. |
| Execution | Dry run by default, kill switch, approval re-verified at execution, pre-checks (for example, the redundant path has headroom), post-checks, automatic rollback. |
| Audit and replay | Append-only, hash-chained log in DynamoDB (conditional writes, no update or delete permission); replay from recorded tool results and model replies, divergence reported. |
| Guardrails in code | Per-incident budgets for tool calls, model calls, tokens and USD; secret redaction; device text treated as untrusted and screened for instruction-like content. |
| Infrastructure | Terraform: KMS, S3, Firehose, DynamoDB, SageMaker pipeline and model package group, AgentCore Runtime, Bedrock Guardrail, Step Functions, API Gateway with Cognito, least-privilege IAM per function, alarms, budget. |
| Cost | A run-cost model with every unit price marked as read from an AWS page or as an assumption to confirm. |

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,aws]"

noc demo                                   # train, approve as a named demo approver, run the agent over 3 days
noc train --registry registry              # training pipeline only; candidate left pending
noc train --registry registry --approve-as you@example.com
noc benchmark --registry registry --days 20 --first-seed 700
noc drift --registry registry --traffic-growth 0.4   # see drift trigger a retrain
noc cost --devices 2000 --incidents-per-day 60
noc web                                    # the NOC console on http://127.0.0.1:8000 (add --seed 405 for another day)
noc site                                   # re-record the days the console in docs/demo replays

make lint test test-js                     # ruff, mypy, 100+ tests, coverage, browser-side hash checks
```

No AWS account, model access or network is needed for any of the above: the agent runs with a
deterministic offline reasoner that speaks the same protocol as the Bedrock backend.

## Repository layout

```
src/aiops_noc/
  telemetry/   topology.py, simulator.py (faults with ground truth), nms.py (legacy threshold alarms)
  pipeline/    features.py, model.py, evaluate.py (gate), registry.py, drift.py, run.py,
               serve.py (SageMaker inference contract), steps.py (container steps), sagemaker_pipeline.py
  agent/       correlate.py, state.py, tools.py, rca.py, llm.py, agent.py, runbooks.py,
               approval.py, executor.py, guardrails.py, decision_log.py, replay.py
  aws/         lambdas.py, ingest_handler.py, approval_api.py, runtime_app.py, stores.py, signals.py, lake.py
  benchmark.py, cost.py, cli.py, site.py (records simulated days for the console)
infra/terraform/   AWS stack for ap-southeast-1; pipeline/ holds the rendered SageMaker pipeline template
docs/              case-study.md, architecture.md, operations.md, adr/
docs/demo/         the NOC console: static page, data.js recorded by `noc site`, noc.js (SHA-256, chain checks)
reports/           benchmark and model evaluation output
tests/             unit, integration and end-to-end tests (no AWS account needed); tests/js for the console
```

## Deploying to AWS

1. Build and push the image (`make image`, then push to the ECR repo the stack creates or an
   existing one), and build the Lambda package (`make lambda-zip`).
2. Copy `infra/terraform/envs/sin1.tfvars.example` to `sin1.tfvars`, set the Bedrock inference
   profile ARN for the model you have access to, the image URIs and private subnets.
3. `terraform init` with your state backend, then `terraform plan -var-file=envs/sin1.tfvars`.
4. Add approvers to the `noc-approvers` Cognito group. `executor_live` stays `false` until the
   pilot is signed off; see [docs/operations.md](docs/operations.md).

## Limits and what changes with real data

- **Simulated telemetry.** Fault signatures are modelled on how these failures look in practice, but
  real networks have more fault types, noisier counters and overlapping incidents. The rule-based
  hypotheses cover five categories; anything else is reported as "unknown, needs an engineer".
- **Labels.** The model trains without labels; labels set the threshold and judge the model. On a
  real estate those come from closed incident tickets, which is why operator feedback feeds drift.
- **Device access.** The executor's driver is a mock. A real deployment plugs in NETCONF, gNMI or
  a controller API (for example Catalyst Center, as in the author's netops-ai-agent project).
- **Not deployed.** The Terraform passes `terraform validate` in CI; it has not been applied.

## Related work

Builds on the author's [netops-ai-agent](https://github.com/arvenugopal/netops-ai-agent) (read-only
Catalyst Center troubleshooting agent) and agent-control-plane (identity, approvals and audit for
agents). The replayable decision ledger idea is also explored by the open-source AiSOC project
(AGPL-3.0); none of its code is used here.

## License

MIT. Copyright (c) 2026 Venugopal A.R.
