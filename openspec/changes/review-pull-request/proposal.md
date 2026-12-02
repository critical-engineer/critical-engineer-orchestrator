# Proposal

## Why

A `high_radius` gate asks the engineer to review code, but the only place CEO shows that code
today is a chat message with a commit hash. Reviewing it means SSH to the box or copying a patch
by hand, which the engineer found impractical on the first dogfood plan (publish-results, gate
Q6). Code review belongs in a pull request: a diff, inline comments and history in one place.

## What Changes

- The first time a plan has a commit for the engineer to review, CEO opens the plan's pull
  request as a **draft**. It is the plan's one pull request (the one publish-results opens),
  opened earlier, not a temporary one.
- While a review gate is open, the plan's branch on GitHub shows the approved work plus one
  gated commit: the oldest open gate's, if it is built on that approved work. When the gate is
  decided, the branch shows the approved work again, plus the next waiting gate's commit if it
  qualifies. A gated commit built on older work is never shown; approving it runs the task again.
- Every review gate's chat message links to that pull request.
- When the plan completes, CEO marks the draft ready for review. The engineer merges it, as
  publish-results already intends.

## Capabilities

### New Capabilities
- `review-pull-request`: reviewing a gated commit in the plan's draft pull request, from the gate's chat message.

### Modified Capabilities
- `result-publishing`: the plan's pull request may already exist as a draft when the plan completes; publishing reuses it and marks it ready for review.

## Impact

- Builds on publish-results (its publisher, token handling and push records); that plan must be
  completed and archived first.
- The executor shows a gated commit through the publisher before it asks the gate; the loop
  keeps the remote branch in step with open gates.
- No new settings or dependencies: the `none` publisher keeps today's behaviour.
