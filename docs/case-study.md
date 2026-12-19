# Case study: an AI NOC that diagnoses, proposes and waits for approval

*Reference build on AWS (ap-southeast-1). Scenario, figures and data are simulated; see "Evidence"
for what was measured and how.*

## Context

A regional operator runs its data centre fabrics and internet edge from a 24x7 NOC in Singapore.
The estate in this case is about 2,000 devices. The monitoring stack is the usual one: SNMP and
streaming counters with static thresholds, syslog to a collector, and an NMS that raises an alarm
per rule per device.

Three things hurt:

1. **Alarm storms.** One fibre cut raises link-down, OSPF and congestion alarms on four or five
   devices within a minute. L1 engineers spend the first ten minutes working out that it is one
   problem.
2. **Late detection of slow failures.** A degrading optic loses receive power for an hour before the
   link drops. Thresholds catch it only when CRC errors are already high or the link is gone.
3. **Slow, inconsistent triage at night.** Root cause depends on who is on shift. Post-incident
   reviews cannot reconstruct why a decision was made.

Management wants AI in the loop. The network and security teams will not accept an agent that
changes production on its own judgement.

## Goals and constraints

| Goal | Measure |
| --- | --- |
| Detect faults earlier than thresholds | Time to first alert; warning before an optic fails |
| One incident per fault | Incidents per day against raw alarms |
| Correct root cause with evidence | Root-cause accuracy against ground truth |
| Every change approved by people | No execution path without an approval bound to the exact change |
| Explainable and auditable | Every decision replayable from the record |

Constraints: data stays in Singapore; the model is a managed service, swappable by configuration;
no free-form commands from a model to a device; a single switch stops everything; predictable cost.

## Solution in one paragraph

Telemetry lands in an S3 lake. A SageMaker pipeline builds eleven readable features per interface
window, trains an Isolation Forest, evaluates it against the legacy NMS on hold-out data, and
registers it only if it passes a gate; a person approves promotion. The scoring endpoint emits
anomalies with the features that drove each score. A correlator groups alarms and anomalies by
topology into incidents and starts a Step Functions workflow. The agent, hosted on Bedrock
AgentCore Runtime, investigates with read-only tools, and rule-based hypotheses decide which root
causes the evidence supports. It picks a runbook, fills its parameters, and the workflow waits on a
task token until named approvers sign off on the hash of that exact proposal. The executor
re-checks the approval, runs pre-checks, applies, verifies and rolls back on failure. Every step is
written to a hash-chained, append-only log.

## Key decisions

| Decision | Chosen | Rejected | Why |
| --- | --- | --- | --- |
| Anomaly model | Isolation Forest on engineered features ([ADR 0001](adr/0001-anomaly-model.md)) | LSTM autoencoder, vendor AIOps black box | Few labels, need per-alert reasons, retrain in minutes on CPU, cheap to serve |
| Who decides root cause | Rules decide what is supported; the model investigates and explains ([ADR 0002](adr/0002-llm-proposes-code-verifies.md)) | Model decides alone | A wrong, confident root cause is worse than "unknown"; rules are reviewable by network engineers |
| Remediation | Runbook catalogue with parameters ([ADR 0003](adr/0003-runbooks-not-commands.md)) | Model writes commands | Maps onto the change board's standard changes; blast radius and rollback known in advance |
| Approval | Step Functions `waitForTaskToken`, approval bound to proposal hash, Cognito MFA, two approvers for high risk ([ADR 0004](adr/0004-approval-workflow.md)) | Chat-ops "approve" button, ticket status | Cannot be bypassed by the agent, survives restarts, expires, auditable |
| Audit | Hash-chained log with deterministic replay ([ADR 0005](adr/0005-decision-log-and-replay.md)) | CloudWatch logs only | Tamper evidence and the ability to reproduce a decision months later |
| Agent hosting | AgentCore Runtime (session isolation, managed scaling, consumption billing) | Lambda, EKS | Investigations run 30 to 120 s with bursty demand; AgentCore bills active CPU, not idle wait |

## Evidence

All figures come from running this repo. Training used three simulated days; the threshold was
calibrated on a fourth; model metrics are on three further hold-out days; agent metrics are on 40
hold-out days (seeds 700 to 739) that were not used for training or for tuning the rules.

**Detection, model against the threshold NMS on the same windows**

| | Threshold NMS | Anomaly model |
| --- | --- | --- |
| Faults detected | 18 / 18 | 18 / 18 |
| Mean time to first alert | 9.4 min | 4.1 min |
| Warning before optic failure | 17.7 min | 49.3 min |
| Window precision / recall | 0.79 / 0.11 | 0.87 / 0.53 |

Window recall looks modest because labels cover every minute a fault touches, including the start
of a slow degradation and traffic shifting onto redundant links. What matters operationally is
that every fault raised an alert, earlier than the thresholds did.

**Agent, 40 hold-out days**

| | Result |
| --- | --- |
| Raw alarms per day | 50.1 |
| Incidents per day after correlation | 14.8 (about 6 real faults, 9 short bursts) |
| Root cause correct | 240 / 240 faults (fibre cut 49, optic 47, BGP policy 46, CPU 50, DDoS 48) |
| Short bursts correctly closed with no action | 351 / 351 |
| Median minutes from fault start to diagnosis | 12 (the agent waits 10 minutes after an incident opens for the storm to settle) |
| Optic drain proposed before the link failed | median 35 min, range -5 to 51 min (47 cases; one came 5 minutes late) |
| Incidents re-investigated because they grew | 97 |
| Incidents that replay to the identical decision | 591 / 591 |

Read the root-cause figure with care: the simulator and the rules describe the same five fault
types. On a real network I would expect a meaningful "unknown" share and some wrong calls, which is
exactly what shadow mode is there to measure.

**What the benchmark caught during development.** Two design faults showed up only because the
benchmark scored the agent against ground truth: an incident opened by a harmless burst could
absorb a real fault next door after the agent had already looked, and a repaired link could hide
the optics decay that caused it. The fixes were re-investigation when an incident grows, and a
receive-power measure that compares the worst level against the healthy level rather than first
against last.

## Cost

Monthly run cost for 2,000 devices and 60 investigated incidents a day, from `noc cost`:

| Item | USD / month | Price source |
| --- | ---: | --- |
| Bedrock model tokens (7 calls x 3,500 in / 300 out per incident) | 189 | assumption, set from chosen model |
| Bedrock Guardrail | 57 | assumption |
| AgentCore Runtime (45 active hours at 1 vCPU, 2 GB) | 7 | AWS pricing page, read 19 Dec 2026 |
| AgentCore Gateway | under 1 | AWS pricing page, read 19 Dec 2026 |
| SageMaker scoring endpoint (one small instance) | 86 | assumption |
| SageMaker training (6 runs) | 9 | assumption |
| Lambda, Firehose, S3, DynamoDB, CloudWatch | 75 | assumption |
| **Total** | **about 423** | |

That is about USD 0.24 per investigated incident. The model call is the largest line, so the
levers are fewer turns (the evidence budget), shorter context, and a smaller model for routine
categories. Confirm every "assumption" price in the AWS Pricing Calculator for ap-southeast-1 and
for the model you choose before quoting this to anyone.

## Risks and mitigations

| Risk | Mitigation in this build |
| --- | --- |
| Model invents a root cause | Conclusion must match a rule-supported hypothesis; unsupported claims replaced; fake citations removed |
| Prompt injection through syslog or config text | Device text marked untrusted, screened and flagged; Bedrock Guardrail prompt-attack filter; tools are read-only, so injected text cannot change anything |
| Agent loops or runs up cost | Per-incident caps on tool calls, model calls, tokens and USD; monthly AWS budget alarm |
| Wrong change approved under pressure | Two approvers for high risk; pre-checks block unsafe changes (for example draining a link whose backup is down); automatic rollback on failed post-checks |
| Approval reused for a different change | Approval bound to the SHA-256 of the proposal; re-verified at execution; expires after 30 minutes |
| Silent model decay | Daily PSI drift check, operator-confirmed precision, maximum model age; retrain re-runs the gate and needs a named approver |
| Two faults close together merged into one incident | Known limit of time-and-topology correlation; re-investigation helps; shadow mode measures it |
| Record tampering | Hash chain; DynamoDB conditional writes; no update or delete permission for any writer |
| Something goes badly wrong | One SSM parameter stops investigation and execution immediately |

## Rollout plan

1. **Shadow (4 to 6 weeks).** Agent runs on live signals; nothing is shown to L1. Compare its root
   cause with the engineer's ticket closure every day. Exit when accuracy and "unknown" share meet
   the agreed bar per category.
2. **Advisory.** Incident cards with root cause and evidence appear in the NOC console. No
   proposals yet. Measure time to acknowledge and engineer agreement.
3. **Approved low-risk changes.** Enable proposals for low-risk runbooks (draining a link with a
   healthy backup, holding a cut link out of service); `executor_live` on; one approver.
4. **Medium and high risk.** BGP rollback, process restart, RTBH, with two approvers and change
   windows, category by category.

## What I would do next

- Feed closed tickets back as labels to tune the threshold per device role.
- Add categories with real ticket evidence behind them (power supply, fan, MTU mismatch,
  route-reflector issues) and contribute a network toolset upstream to an open-source AIOps agent.
- Replace the mock driver with the Catalyst Center and NETCONF clients from netops-ai-agent.
- Put the decision log behind an auditor-facing replay view.
