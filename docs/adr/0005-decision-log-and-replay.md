# ADR 0005: Hash-chained decision log with deterministic replay

Status: accepted, 2026-12-19

## Decision
Every step is appended to a decision log before it takes effect: incident snapshot, model replies
with token counts, tool calls and results, hypotheses, conclusion, proposal hash, approvals and
execution results. Each record includes the hash of the previous one. In DynamoDB, writers use a
conditional put and have no update or delete permission; point-in-time recovery and deletion
protection are on.

Replay feeds the agent the recorded model replies and tool results and checks it reaches the same
conclusion and proposal hash. It fails loudly on a broken chain or on divergence.

## Consequences
- Auditors and post-incident reviews get "why" from the record, not from memory.
- CI can prove that a code change does not silently alter past decisions.
- The log holds redacted device text; secrets are masked before they are written.
