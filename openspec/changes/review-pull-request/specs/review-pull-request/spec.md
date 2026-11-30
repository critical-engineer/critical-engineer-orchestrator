# Spec Delta

## Purpose
Let the engineer review every gated commit in the plan's one pull request, reached from the gate's chat message.

## ADDED Requirements

### Requirement: Review gates link to the plan's draft pull request
When a gate that covers a commit opens (`high_radius`, or `unsanctioned_assumption` with a commit), CEO SHALL link the gate's chat message to the plan's pull request, and SHALL show the gate's commit there while it is the oldest open review gate whose commit descends from the current integration tip.

#### Scenario: First review gate of a plan
- **WHEN** the first review gate of a plan opens and a real publisher is configured
- **THEN** CEO pushes the gated commit to `ceo/<change>/integration` and opens one draft pull request from it to `main`
- **AND** the gate's chat message contains the pull request's URL and the gated commit

#### Scenario: Later review gate
- **WHEN** a later review gate of the same plan opens
- **THEN** CEO updates the same pull request instead of opening another
- **AND** if another review gate's commit is already shown, the branch keeps showing it, and the new gate's message says its commit follows once that gate is decided

#### Scenario: Publishing for review fails
- **WHEN** the push or the pull request call fails while a gate opens
- **THEN** the gate is still asked, the message says the pull request couldn't be updated, and the failure is recorded without the token
- **AND** a later cycle retries and sends a follow-up message with the link once it succeeds

#### Scenario: No publisher configured
- **WHEN** the publisher is `none`
- **THEN** gates are asked as before, with no link, and nothing is pushed

### Requirement: The pull request shows exactly what is being decided
The branch on GitHub SHALL hold only approved work plus, at most, the exact commit of one open review gate.

#### Scenario: Gate approved
- **WHEN** a review gate is approved and the commit is integrated
- **THEN** the branch keeps that commit, and the description no longer lists it as under review

#### Scenario: Gate denied
- **WHEN** a review gate is denied
- **THEN** the branch goes back to the approved work, and the description records the denial and its reason

#### Scenario: Two review gates open
- **WHEN** two review gates of a plan are open at once
- **THEN** the branch shows the older gate's commit, unchanged, if it descends from the integration tip
- **AND** the newer gate's commit is shown once the older gate is decided, if it still descends from the integration tip then

#### Scenario: Gated commit built on older work
- **WHEN** an open review gate's commit doesn't descend from the current integration tip
- **THEN** the branch never shows it, and the pull request still shows all approved work
- **AND** the description and the gate's message say the commit was built on older work and approving it runs the task again

### Requirement: Only a completed plan can be merged
The plan's pull request SHALL stay a draft until the plan is completed.

#### Scenario: Plan completed
- **WHEN** every task of the plan is completed and no review gate is open
- **THEN** the branch holds the integration tip and the pull request is marked ready for review

#### Scenario: Plan not completed
- **WHEN** any task is unfinished or any review gate is open
- **THEN** the pull request stays a draft
