# Tasks

## 1. Tests first (the engineer signs these off before any implementation)

- [ ] 1.1 Write tests/test_judge.py covering every scenario in specs/gate-judge/spec.md and every failure mode F1-F8 in design.md, against a module ceo/judge.py that doesn't exist yet: use tests/fake_http.py's FakeHttpApi as the chat completions endpoint; assert what the request contains (payload, task, check evidence, diff cut to CEO_JUDGE_MAX_DIFF, the plan's Constraints, Failure Modes and Decisions) and what it never contains (the worker's final message, the key outside the Authorization header); cover malformed answers, timeouts and HTTP errors (no recommendation, judge.failed recorded without the key), the policy function that decides whether a recommendation may be applied automatically (allowed kinds, thresholds, minimum samples and agreement, high risk and protected paths blocking approvals but not denials), refusing to start for a threshold on any kind but unsanctioned_assumption and escalation, for a key without isolated workers, and for a missing or non-HTTPS endpoint; CEO's own secret values replaced in the request; the protected-path guard using the full changed-file list when the diff is cut; no automatic decisions without a chat channel; the agreement report, and the judge's cost in the month's spend whether reported, computed from usage, or bounded; at least 15 test functions, and don't create ceo/judge.py

## 2. Implementation

- [ ] 2.1 Implement ceo/judge.py so that tests/test_judge.py passes without changing any test: settings from CEO_JUDGE_* (D1, C2, C4), the request with untrusted material delimited and the worker's final message left out (D2), strict parsing of the JSON answer, judge.recommendation and judge.failed events with the key never recorded (D3), the automatic-decision policy (D4, D5), the agreement report as python -m ceo.judge agreement, the judge's cost included in ceo/budget.py's month_spend (C7), secrets replaced before sending (C8); and document every CEO_JUDGE_* setting in docs/hosting.md (no default endpoint, prices required) and add them empty to the settings file scripts/setup-box.sh writes

## 3. Recommendations in gate messages

- [ ] 3.1 Ask the judge when a gate opens (ceo/execute.py's _gate, and gates opened by ceo/run.py) and show the recommendation in the message as D6 describes, asking without it when the judge fails (C3); add tests for this to tests/test_checks.py and tests/test_run.py, and describe the recommendation in docs/hosting.md

## 4. Automatic decisions

- [ ] 4.1 Add a ledger migration that allows the judge decision route (D7) with every gate, trigger and decision kept, let Engineer accept the judge's identity only on that route and for unsanctioned_assumption and escalation gates, apply automatic decisions through decide_gate after a recommendation when the policy allows it and announce them in chat, sending a failed announcement again each cycle (C5); add tests to tests/test_ledger.py, tests/test_gates.py and tests/test_run.py; document automatic decisions in docs/hosting.md (off by default, which kinds, how they are earned, the protected paths) and update README principles 4 and 5 to say what the judge may and may not decide

