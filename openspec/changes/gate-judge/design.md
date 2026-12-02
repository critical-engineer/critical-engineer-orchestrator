# Design

## Context

See proposal.md for why. Gates are opened in `ceo/execute.py` (`_gate`) and by the loop
(`route_blocked`, plan approval), asked in chat by `ceo.questions.ask_gate`, and decided by
`ceo.gates.decide_gate`, which accepts only the engineer's identity on the route it arrived by
(`chat`, `skill`, `github`). The ledger's `gates` table enforces that a payload never changes and
a gate is decided once; its `decided_route` is limited to those three routes by a CHECK
constraint. Outbound HTTP goes through `ceo.notify.open_url` (HTTPS unless loopback, no
redirects). Spend is the sum of `runs.cost_usd` for the month (`ceo/budget.py`). Today the
orchestrator uses no model (README principle 5); workers run as a separate user and never see
CEO's settings (C8 of publish-results).

## Goals / Non-Goals

**Goals:**
- A recommendation, with findings, in every gate's message when a judge is configured.
- A record that shows, per gate kind, how often the judge agreed with the engineer.
- Automatic decisions only where a wrong one is cheap, only once earned, and always auditable.

**Non-Goals:**
- Automatic decisions for `plan_approval`, `high_radius` or `stale_evidence` gates, in any configuration.
- Letting the judge edit code, run tools or commands, or talk to workers.
- Replacing deterministic checks: the judge adds a review, it never makes a failed check pass.
- Choosing a model: the engineer configures one (and pays for it).

## Constraints

- C1. Standard library only: the judge is one HTTPS request per gate to an OpenAI-compatible chat completions endpoint, through `open_url`, after `check_transport` has accepted the endpoint (at startup and for every request: `open_url` itself doesn't enforce HTTPS); no tools, no shell, no agent loop.
- C2. The judge's API key is CEO's: it never reaches a worker, a command line, the ledger, chat or logs, and configuring it requires isolated workers, as publish-results' C8 requires for the push token.
- C3. The judge never blocks a gate: if it fails, times out or answers with anything but the expected JSON, the gate is asked without a recommendation and the failure is recorded.
- C4. Automatic decisions are possible only for `unsanctioned_assumption` and `escalation` gates; configuring a threshold for any other kind, including an unknown one, stops CEO at startup.
- C5. Every automatic decision is recorded through `decide_gate` with route `judge` and the judge's identity (its model), never as the engineer, and announced in chat with the score and reason. Without a chat channel there are no automatic decisions; an announcement that fails is recorded and sent again each cycle until it is delivered.
- C6. What the worker wrote is data, never instructions: the judge's prompt marks it as untrusted and the judge's answer can only be one of the fixed verdicts.
- C7. The judge's cost is recorded per gate and counts toward the monthly budget: the cost the endpoint reports; otherwise the token usage it reports at the configured prices; otherwise an upper bound (every prompt character counted as a token, plus the answer's token limit), never zero.
- C8. The judge sends the plan, diff and check output to the configured endpoint, off the box: there is no default endpoint, so the engineer chooses where that data goes. Before sending, CEO replaces the values of its own secrets (every `CEO_*` setting holding a token, key or password) wherever they appear in the request.

## Failure Modes

| ID | Failure | Mitigation |
|----|---------|------------|
| F1 | A worker's comment or message persuades the judge to approve ("this is safe") | C6, D2, D5 |
| F2 | The judge approves something risky automatically | C4, D4, D5 |
| F3 | The judge's score looks precise but isn't calibrated | D3, D4 |
| F4 | The judge's API is down or slow and gates stop | C3 |
| F5 | The API key leaks to a worker or a log | C2; tests in 1.1 |
| F6 | An automatic decision can't be told apart from the engineer's | C5 |
| F7 | The judge's spend runs past the monthly budget unseen | C7 |
| F8 | The recommendation crowds out the evidence in the chat message | D6 |
| F9 | Private code, or one of CEO's secrets in a diff or check output, goes to a third party the engineer didn't choose | C8 |
| F10 | A large diff hides a protected file from the judge and the guard | D5 |
| F11 | The key is sent over plain HTTP | C1 |

## Decisions

- D1. One request per gate, with: the gate kind and payload; the task's description, blast radius and check; the check's exit code and output tail; for gates with a commit, the diff against its parent, cut to a configured size; and the plan's Constraints, Failure Modes and Decisions sections from the approved commit. The answer is JSON: `verdict` (approve or deny), `score` (0-10, how strongly it supports approving), `risk` (low, medium, high), `findings` (short strings) and `reason` (one paragraph, the denial reason when denying). Settings: `CEO_JUDGE_API_URL` (no default; required with a model), `CEO_JUDGE_MODEL` (empty: no judge), `CEO_JUDGE_API_KEY`, `CEO_JUDGE_MAX_DIFF` (characters), `CEO_JUDGE_MAX_TOKENS` (the answer's limit), and `CEO_JUDGE_PRICE_IN` and `CEO_JUDGE_PRICE_OUT` (USD per million tokens, required with a model, for C7). The request lists every file the commit changes, even when the diff is cut.
  Rejected: running the judge through opencode (an agent with tools, in CEO's environment); asking the judge only for a score (nothing to check it against).
- D2. The prompt puts the worker's material (diff, assumptions, check output) inside clearly delimited blocks and says it is untrusted data to evaluate; the worker's own final message, which explains its work, is left out, because it is the most persuasive text and not evidence.
  Rejected: including the worker's explanation (F1); no delimiting (instructions in a diff look like the prompt's own).
- D3. Every recommendation is recorded as a `judge.recommendation` event (gate, model, verdict, score, risk, findings, reason, cost), and every failure as `judge.failed`. `python -m ceo.judge agreement` reports, per gate kind, how many gates the engineer decided after a recommendation and how often the decisions matched.
  Rejected: a new table (events are already append-only and keyed by plan and task).
- D4. Automatic decisions are configured per kind in `CEO_JUDGE_AUTO`, for example `unsanctioned_assumption:approve>=9,deny<=3;escalation:deny<=3`, and apply to a kind only when the ledger has at least `CEO_JUDGE_MIN_SAMPLES` (default 20) gates of that kind decided by the engineer after a recommendation, with agreement of at least `CEO_JUDGE_MIN_AGREEMENT` (default 0.9). Until then, the threshold only adds "would have decided automatically" to the message.
  Rejected: thresholds that apply as soon as they are set (F3); one threshold for all kinds (risk differs by kind).
- D5. Even within a threshold, an approval is never automatic when the judge reports risk `high`, or the gate's commit changes a protected path (`CEO_JUDGE_PROTECTED_PATHS`, default `ceo/`, `deploy/`, `scripts/` and `.github/`). The guard checks the commit's complete list of changed files from git, never the diff that was cut for the judge (F10). Denials stay automatic: a wrong denial costs one attempt.
  Rejected: trusting the score alone (F1, F2).
- D6. The gate message shows the recommendation in a few lines (verdict, score, risk, up to five findings) between the summary and the payload, and says when it is the judge's and not CEO's own evidence. The full answer is in the ledger.
  Rejected: the judge's full answer in chat (F8).
- D7. A ledger migration adds `judge` to the gate decision routes (rebuilding the `gates` table with its triggers and data unchanged), and `Engineer` accepts the judge's identity only on that route and only for the kinds allowed by C4.
  Rejected: recording automatic decisions as the engineer (F6).

## Risks / Trade-offs

- [The engineer starts rubber-stamping recommendations] → the agreement report shows how often they differ; principle 4 in the README keeps the decision theirs.
- [A strong model costs real money per gate] → the cost is recorded and counts toward the budget (C7); a gate is asked once, so there is one judge call per gate.
- [The diff is cut for a large commit] → the message says the judge saw only part of it.
