# Spec Delta

## MODIFIED Requirements

### Requirement: Publish a completed plan for review
When every task of an approved plan is completed and a real publisher is configured, CEO SHALL push the plan's integration branch and make one pull request for the plan against the protected branch ready for review, opening it if a review gate hasn't already opened it as a draft, so the engineer can review and merge it. With the `none` publisher nothing is pushed or opened (see Pluggable publisher).

#### Scenario: Plan completed
- **WHEN** every non-removed task of an approved plan is `completed`
- **THEN** the plan's integration branch `ceo/<change>/integration` (the approved commit plus every completed task, in the order they completed) is pushed to the plan repo
- **AND** one pull request from that branch to `main` is opened, or the draft a review gate opened is reused
- **AND** that pull request is marked ready for review

#### Scenario: Published once
- **WHEN** a plan has already been published for its current approved version
- **THEN** a later cycle does not push or open anything again

#### Scenario: Publishing failed
- **WHEN** publishing a completed plan fails, whether the push or the pull request call
- **THEN** a later cycle tries again, even though the plan's completion was already announced
- **AND** a push that already succeeded is not rejected when it's retried, even if CEO stopped before recording it
- **AND** if the remote branch holds a commit CEO never pushed, CEO doesn't overwrite or adopt it, and asks the engineer

#### Scenario: Pull request already exists
- **WHEN** a pull request from `ceo/<change>/integration` already exists, including a draft opened at a review gate
- **THEN** CEO updates its branch and description instead of opening a second one
