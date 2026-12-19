# ADR 0004: Step Functions task-token approval bound to the proposal hash

Status: accepted, 2026-12-19

## Decision
The incident workflow pauses on `lambda:invoke.waitForTaskToken`. The approval API (API Gateway
HTTP API, Cognito JWT authorizer, MFA) takes identity and groups only from the verified token.
Approvals are bound to the SHA-256 of the proposal's canonical form, must come from members of
`noc-approvers`, cannot come from the agent's identity, expire after 30 minutes, and are blocked in
freeze windows. High-risk runbooks need two different approvers. The executor re-verifies the
approval and hash at execution time.

## Rejected
- Chat-ops approve buttons: identity and replay protection depend on the chat platform.
- Ticket status as approval: slow to poll, easy to change after the fact, not bound to the change.

## Consequences
Approvers see exactly what will run, on which devices, with which rollback. Any edit means a new
approval.
