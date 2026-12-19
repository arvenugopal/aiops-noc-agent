# Operations

## Stop everything

```bash
aws ssm put-parameter --name /noc-aiops-sin1/agent/kill-switch --value on --overwrite
```

Investigations stop at the next step and the executor refuses to run. Set it back to `off` to
resume. Terraform ignores changes to this parameter's value, so a deploy does not undo a stop.

## Approving a change

The incident card shows the root cause, the evidence, the runbook, the commands per device, the
rollback and the proposal hash. Approving means sending that hash:

```
POST /approvals/{request_id}/approve
Authorization: Bearer <Cognito ID token>
{"proposal_hash": "<hash shown on the card>", "comment": "checked backup path"}
```

High-risk runbooks (process restart, RTBH) need a second, different approver. Requests expire after
30 minutes; after that the workflow ends and nothing changes.

## Promoting a model

The pipeline registers candidates as `PendingManualApproval` only when they pass the gate. Review
`evaluation.json` (precision, recall, incident detection, comparison with the champion), then
approve the model package in SageMaker. Approval triggers deployment. Rejected and failed
candidates never deploy.

## Responding to a drift alarm

`MaxFeaturePSI` above 0.25 means the network's behaviour has moved away from the training data
(new links, traffic growth, a software upgrade that changed counters). The drift monitor has
already started a retrain; check the new candidate's evaluation before approving it.

## Auditing a decision

Read the incident's records from the decision log table and replay them:

```python
from aiops_noc.agent.replay import replay_incident
result, report = replay_incident(records, incident, state, tool_names)
assert result.identical, result.differences
```

A broken chain or a divergence is reported with the first record that does not match.

## Enabling live execution

`executor_live = false` is the default. Turn it on only after shadow and advisory phases meet their
exit criteria (see the case study's rollout plan), starting with low-risk runbooks.
