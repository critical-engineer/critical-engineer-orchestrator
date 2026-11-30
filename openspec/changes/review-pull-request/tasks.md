# Tasks

## 1. Tests first (the engineer signs these off before any implementation)

- [ ] 1.1 Write tests/test_review_pr.py covering every scenario in specs/review-pull-request/spec.md and every failure mode F1-F7 in design.md, against the publisher in ceo/publish.py: use a local bare git repository as the remote and tests/fake_http.py's FakeHttpApi as GitHub's API, as tests/test_publish.py does; assert the draft pull request is opened once per plan and reused at completion (marked ready, never a second one), that the pushed commit is exactly the gate's commit, that a denial moves the branch back to the integration tip under the lease, that the older of two open review gates is shown whichever gate triggered the call, that a gated commit not descending from the integration tip is never shown, that a failing push or API call raises without the token, that the none publisher changes nothing, and that the token never appears in any command line, remote URL, git configuration, ledger event, chat message or error; only the publisher's behaviour (asking gates, retries and follow-up messages are task 3.1's tests); at least 10 test functions, and don't change ceo/

## 2. Implementation

- [ ] 2.1 Make tests/test_review_pr.py pass without changing any test: add show_for_review(plan) to the publisher interface in ceo/publish.py (D3), with NonePublisher returning nothing and GitHubPublisher pushing the desired state from the ledger (D2) under publish-results' lease rules and creating or updating the draft pull request, a description built only from the ledger that names the commit and gate under review (C5), and marking the pull request ready when the plan is completed (C2, D1)

## 3. Wiring

- [ ] 3.1 In ceo/execute.py, show a review gate's commit through the publisher before asking it and put the URL and commit in the question, asking anyway with a note when publishing fails, and noting when the gate's commit isn't the one shown (D4); in ceo/run.py, move the remote branch to its desired state each cycle (D2, D5), retry failed reviews and send the follow-up link once, tell the engineer when a gate's commit turns out to be built on older work, and make publish-results' completion step mark the existing draft ready (D1); add tests for this to tests/test_checks.py and tests/test_run.py

## 4. Docs

- [ ] 4.1 Describe the review pull request in docs/hosting.md: when it opens, what the branch shows while a gate is open, that it stays a draft until the plan completes, and that gates are still decided in chat
