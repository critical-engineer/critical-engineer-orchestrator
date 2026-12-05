# Design

## Context

See proposal.md for why. publish-results adds a publisher (`CEO_PUBLISHER`, `none` or
`github`) that pushes a completed plan's integration branch `ceo/<change>/integration` and opens
one pull request for it, with evidence built from the ledger, the token kept out of every command
line and log, and `--force-with-lease` against the last pushed commit (its D1-D5). Since github-app-auth, the
GitHub publisher gets its token from a credential source, `credentials.token()`, once per
publish: a fixed bot token, or a GitHub App's installation token created for that publish. It
removes every secret it holds from text with `publisher.redact` (github-app-auth D4, D5). Judgment
gates are opened in `ceo/execute.py` (`_gate`) and asked in chat by `ceo.questions.ask_gate`. A
`high_radius` gate's payload holds the commit under review; so does an
`unsanctioned_assumption` gate's. A gated commit is built on the integration tip as it was when
the task ran and is integrated only after approval, by fast-forward.

## Goals / Non-Goals

**Goals:**
- The engineer reviews every gated commit in the plan's pull request, reached from the gate's
  chat message.
- One pull request per plan, from the first review until the engineer merges it.
- Unapproved work is never mistaken for approved work, and can't be merged by accident.

**Non-Goals:**
- Deciding gates from GitHub (an approving review or a comment): decisions stay in chat or the
  skill. A later plan can add that route.
- Showing more than one gated commit at a time in the pull request.
- Changing how gates are decided or how commits are integrated.

## Constraints

- C1. Every constraint of publish-results still holds: standard library only, the token secret, only `ceo/` branches pushed, publishing only as `ceo`, HTTPS without redirects, isolated workers whenever a token is configured. With a GitHub App, the same holds for its private key, JWTs and installation tokens (github-app-auth C3, C4).
- C2. The pull request stays a draft while any task of the plan is unfinished or any review gate is open; it is marked ready for review only when the plan is completed and the branch holds only approved work.
- C3. The commit shown for review is exactly the gate's commit (same SHA): CEO never rebases, cherry-picks or merges to display it.
- C4. Publishing for review never blocks or decides a gate: if it fails, the gate is still asked, and the failure is recorded and retried.
- C5. The pull request description says which commit, if any, is under review and for which gate, built only from the ledger.

## Failure Modes

| ID | Failure | Mitigation |
|----|---------|------------|
| F1 | The engineer merges a pull request that holds unapproved work | C2; GitHub can't merge a draft |
| F2 | The engineer reviews a different commit from the one the gate covers | C3, D2 |
| F3 | GitHub is down or the token is wrong when a gate opens, so the question waits forever | C4, D4 |
| F4 | A second pull request is opened for the same plan | D1, D3 |
| F5 | After a denial, the rejected commit stays on the branch and is later merged | D2, D5 |
| F6 | Two review gates are open at once and the branch shows the wrong one | D2, D3 |
| F8 | A gated commit built before other work was integrated hides that work in the pull request | D2 |
| F7 | The token leaks through the new pushes or API calls | C1; tests in 1.1 |

## Decisions

- D1. The plan's pull request is opened as a draft the first time a review gate opens for the plan, from the same branch publish-results uses, `ceo/<change>/integration`. At completion, publish-results' publish step finds it, updates it and marks it ready for review instead of opening another.
  Rejected: a temporary draft pull request per gate (the engineer asked for one pull request that lasts); a separate review branch with its own pull request (two pull requests per plan).
- D2. The remote branch's desired state is computed from the ledger: the gated commit of the oldest open review gate (`high_radius` or `unsanctioned_assumption` with a commit) for the plan's current approved version whose commit descends from the current integration tip, or the integration tip when there is none. Each cycle CEO pushes that state if the remote differs, with publish-results' lease rules (D5 there). So the pull request always shows all approved work, plus at most one gated commit built on it. An open gate whose commit doesn't descend from the integration tip (another task was integrated after it ran) is never shown: approving it can't integrate it, and the task runs again on the new tip (as today). The description lists it as built on older work, and its gate's message, or a follow-up if it was asked before, says so.
  Rejected: pushing every open gate's commit (they aren't on one line and CEO never rewrites them, C3); showing the newest gate first (an older question would lose its view); showing a commit built on older work (the pull request would hide approved work, F8).
- D3. The publisher interface gains one method, `show_for_review(plan)`, which pushes the desired state of D2 (never a commit chosen by the caller) and creates or updates the draft pull request, returning its URL. Like `publish()`, it gets its token from `credentials.token()` once per call, uses it for the push and the pull request calls, and records errors through `publisher.redact`. The `none` publisher returns nothing and records nothing new, so today's behaviour is unchanged.
  Rejected: GitHub calls in the executor (the interface exists so other hosts can be added).
- D4. In `_gate`, after opening the gate, CEO calls `show_for_review` and puts the pull request's URL and the commit in the question. The first review gate of a plan is therefore shown at once; a later one that isn't selected by D2 is asked with the link and a note that its commit appears after the shown gate is decided (or, for one built on older work, that approving it runs the task again). If it fails, the question is asked anyway, saying the pull request couldn't be updated, and `review.failed` is recorded; the loop retries, and once it succeeds it sends a follow-up for that gate with the link.
  Rejected: waiting to ask until the pull request exists (F3); asking without a link and never sending one.
- D5. When a review gate is decided, the next cycle moves the remote branch to the new desired state (D2): after an approval the integration tip now includes the commit, so nothing changes on GitHub; after a denial the branch goes back to the integration tip, a forced push under the lease, and the description says the commit was denied and why.
  Rejected: leaving a denied commit on the branch until the next attempt (F5).

## Risks / Trade-offs

- [Review comments on a denied commit become outdated after the forced push] → GitHub keeps them on the pull request's timeline; the next attempt's commit is shown in the same pull request.
- [With two open review gates, the second waits for the first to be shown] → its question still names its commit; it appears in the pull request when the first is decided.
