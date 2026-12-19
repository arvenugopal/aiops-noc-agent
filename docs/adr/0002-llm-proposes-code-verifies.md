# ADR 0002: The model investigates and explains; rules decide what the evidence supports

Status: accepted, 2026-12-19

## Context
A language model is good at choosing what to look at next and at writing a clear summary for the
on-call engineer. It can also produce a fluent, wrong root cause. In a NOC a confident wrong answer
sends people down the wrong path and, with automation, can trigger the wrong change.

## Decision
- The model proposes one step at a time in a strict JSON protocol; code validates and runs tools.
- After each tool result, deterministic rules turn the evidence into scored hypotheses.
- The final answer must match a hypothesis the evidence supports; otherwise it is replaced by the
  top rule-based hypothesis, and the replacement is recorded.
- Citations to evidence IDs that do not exist are removed.
- Remediation parameters come from the chosen hypothesis, never from the model's free text.

## Consequences
- Accuracy is bounded by the rule set; new fault categories need a rule, a runbook and tests.
- The system says "unknown, needs an engineer" rather than guessing, which engineers trust more.
- The same protocol runs with an offline reasoner, so CI tests the whole loop without model access.
