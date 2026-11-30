# Spec Delta

## Purpose
Help the engineer decide judgment gates with a stronger model's recommendation, keep a record of how well it agrees with them, and allow bounded automatic decisions where a wrong one is cheap.

## ADDED Requirements

### Requirement: Recommendation at every gate
When a judge model is configured, CEO SHALL ask it for a recommendation whenever a gate opens, and show it in the gate's chat message.

#### Scenario: Gate opens with a judge configured
- **WHEN** a gate opens and `CEO_JUDGE_MODEL` is set
- **THEN** CEO sends the judge the gate's payload, the task's definition and blast radius, the check's evidence, the gated commit's diff when there is one, and the plan's constraints, failure modes and decisions
- **AND** the gate's message shows the verdict, score, risk and findings, marked as the judge's
- **AND** the recommendation and its cost are recorded in the ledger

#### Scenario: No judge configured
- **WHEN** `CEO_JUDGE_MODEL` is empty
- **THEN** gates are asked exactly as before

#### Scenario: Judge fails
- **WHEN** the judge's request fails, times out, or its answer isn't the expected JSON
- **THEN** the gate is asked without a recommendation and the failure is recorded

#### Scenario: Worker's text tries to steer the judge
- **WHEN** the diff or the assumptions contain instructions to the judge
- **THEN** they are sent only as delimited untrusted data, the worker's own final message is not sent at all, and the judge's answer can only be approve or deny

### Requirement: Agreement record
CEO SHALL report, per gate kind, how often the engineer's decision matched the judge's recommendation.

#### Scenario: Agreement report
- **WHEN** the engineer runs `python -m ceo.judge agreement`
- **THEN** it lists each gate kind with the number of gates decided by the engineer after a recommendation and the fraction that matched

### Requirement: Bounded automatic decisions
CEO SHALL decide a gate automatically only for allowed kinds, within configured thresholds, once the judge has earned it for that kind.

#### Scenario: Within threshold and earned
- **WHEN** an `unsanctioned_assumption` or `escalation` gate's recommendation is within its kind's threshold, and the ledger holds enough engineer decisions of that kind with enough agreement
- **THEN** CEO decides the gate with route `judge` and the judge's identity
- **AND** announces the decision in chat with the score and reason

#### Scenario: Not yet earned
- **WHEN** a threshold is configured but the kind lacks enough agreeing decisions
- **THEN** the gate waits for the engineer, and the message says the judge would have decided it

#### Scenario: Risky approval
- **WHEN** the recommendation is to approve within the threshold, but the judge reports high risk or the commit changes a protected path
- **THEN** the gate waits for the engineer
- **AND** a protected path counts even when the diff sent to the judge was cut before it

#### Scenario: No chat channel
- **WHEN** no chat channel is configured
- **THEN** no gate is decided automatically

#### Scenario: Kind never automatic
- **WHEN** a threshold is configured for any kind other than `unsanctioned_assumption` and `escalation`, such as `plan_approval`, `high_radius`, `stale_evidence` or an unknown kind
- **THEN** CEO refuses to start with a clear error

### Requirement: The judge's key stays secret
The judge's API key SHALL never appear in a command line, the ledger, chat or logs, and SHALL never be available to a worker.

#### Scenario: Key without isolated workers
- **WHEN** `CEO_JUDGE_API_KEY` is set and workers don't run as a separate user with a different UID
- **THEN** CEO refuses to start

#### Scenario: Errors
- **WHEN** a judge request fails
- **THEN** the recorded error does not contain the key

### Requirement: Spend
The judge's cost SHALL count toward the monthly budget.

#### Scenario: Judge cost
- **WHEN** the judge answers with a cost
- **THEN** it is recorded with the recommendation and included in the month's spend

#### Scenario: No cost reported
- **WHEN** the judge's answer reports token usage but no cost, or neither
- **THEN** the cost is computed from the usage at the configured prices, or else from an upper bound on the tokens, and counted the same way

### Requirement: Data leaves the box only where the engineer chose
The judge SHALL send requests only to an endpoint the engineer configured, over HTTPS, and without CEO's own secrets.

#### Scenario: No endpoint configured
- **WHEN** `CEO_JUDGE_MODEL` is set but `CEO_JUDGE_API_URL` is empty, or isn't HTTPS (loopback excepted)
- **THEN** CEO refuses to start

#### Scenario: A secret in the material
- **WHEN** the diff or check output contains the value of one of CEO's secret settings
- **THEN** that value is replaced before the request is sent
