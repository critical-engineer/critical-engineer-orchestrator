# Proposal

## Why

At every judgment gate the engineer gets the raw evidence and nothing else: an assumption
list, a commit hash, a check result. On the first dogfood plan (publish-results) each gate
needed a separate review against the plan's constraints before it could be decided, and that
review is what caught real defects (a push lease that breaks after a branch is deleted, a token
that a credential helper could store). A stronger model can do a first pass of that review at
every gate, so the engineer decides from a recommendation with findings rather than a payload.

Some gates are narrow enough that, once the judge has a measured track record, its clear calls
could be applied without waiting for the engineer. That changes the project's principle that
the engineer decides every gate, so it is limited, off by default and earned per gate kind.

## What Changes

- A **judge**: when a gate opens, CEO asks a configured, stronger model for a recommendation
  (approve or deny, a 0-10 score, the risk, findings and a reason), checked against the plan's
  constraints, failure modes and the task's blast radius. The recommendation appears in the
  gate's chat message and is recorded in the ledger with its cost.
- **Shadow record**: every recommendation is kept next to the engineer's decision, and CEO can
  report how often they agreed, per gate kind.
- **Automatic decisions**, off by default: for `unsanctioned_assumption` and `escalation` gates
  only, the engineer can set thresholds (for example approve at 9 or above, deny at 3 or
  below). They take effect for a kind only after enough agreeing decisions by the engineer.
  `plan_approval`, `high_radius` and `stale_evidence` gates are never decided automatically.
  Approvals are never automatic when the judge reports high risk or the commit changes a
  protected path (by default CEO's code, deploy files, scripts and CI); denials stay automatic.
  Every automatic decision is recorded as the judge's, and announced in chat.
- The README's principles 4 and 5 are updated to say what the judge may and may not do.

## Capabilities

### New Capabilities
- `gate-judge`: model recommendations at judgment gates, their record against the engineer's decisions, and bounded automatic decisions.

### Modified Capabilities

## Impact

- New module for the judge; the executor and the loop ask it when a gate opens.
- A ledger migration: a `judge` decision route.
- New settings in `/etc/ceo/env`: the judge's endpoint (no default: the engineer chooses where
  the plan and diffs go), model, key and prices, and the automatic decision thresholds. Without
  a model configured, nothing changes.
- A paid model: its cost counts toward the monthly budget.
