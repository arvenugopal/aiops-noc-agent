# ADR 0003: Remediation from an approved runbook catalogue, never free-form commands

Status: accepted, 2026-12-19

## Decision
Each diagnosable category maps to one runbook with command templates, parameters, pre-checks,
post-checks, rollback, follow-up and a risk level. Parameters are checked against the topology.
Risk decides approvers: one for low and medium, two for high.

## Why
- The change advisory board already approves standard changes; a runbook is a standard change.
- Blast radius and rollback are known before anyone is woken up.
- A model cannot be talked into "reload core1" because there is no runbook that does it.

## Consequences
New remediations go through review like any other change template. Templates follow IOS XR syntax
and need adapting per platform.
