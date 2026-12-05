# Tasks

## 1. Tests first (the engineer signs these off before any implementation)

- [ ] 1.1 Write tests/test_github_app.py covering every scenario in specs/publishing-credentials/spec.md and every failure mode F1-F9 in design.md, against a module ceo/github_app.py that doesn't exist yet and the publisher in ceo/publish.py: generate a throwaway RSA key with openssl in a fixture, and check each JWT's header, claims (iat 60 s back, exp 540 s ahead, iss the client ID) and signature with openssl; use tests/fake_http.py's FakeHttpApi as GitHub's API and a local bare git repository as the remote (as tests/test_publish.py does); assert that the installation lookup and the token request use the JWT and that the token request asks for only the plan repository (repositories) and only contents and pull_requests write (permissions), that the push and the pull request calls use the created token, and that each publish creates a new one; assert no command line (record the argv of every git and openssl call) contains the key, a JWT or a token, and that recorded errors and publisher.redact output contain none of them, including after publish() raised, and that a new publish replaces the secrets redact knows; cover refusing to start with both kinds of credential, with incomplete App settings, with a missing, symlinked, non-regular or other-readable key file, and without isolated workers; an App not installed on the repository, a refused token request, a malformed key and a missing openssl each recorded as publish.failed without crashing; and bot-token publishing unchanged; at least 14 test functions, and don't create ceo/github_app.py

## 2. App credentials

- [ ] 2.1 Make tests/test_github_app.py pass without changing any test, and keep tests/test_publish.py passing: add ceo/github_app.py with the JWT (D2) and token creation (D3); give GitHubPublisher a credential source with token(), called once per publish (D4), and redact() covering the bot token and the latest publish's JWT and installation token (D5); extend publisher_from_env with CEO_GITHUB_APP_CLIENT_ID and CEO_GITHUB_APP_KEY_FILE, refusing to start as C2 and C4 require; and document the App in docs/hosting.md: how to create and install it (contents and pull requests read/write, this repository only), where the key goes (/etc/ceo/github-app.pem, root:ceo 0640), both settings, CEO_GITHUB_BOT as <app-slug>[bot], and that a bot token still works

## 3. The loop

- [ ] 3.1 In ceo/run.py, remove secrets from publishing errors with publisher.redact instead of publisher.token (D5), so a created token or JWT never reaches the ledger or chat; add tests for this to tests/test_run.py

## 4. Setup

- [ ] 4.1 In scripts/setup-box.sh, add CEO_GITHUB_APP_CLIENT_ID and CEO_GITHUB_APP_KEY_FILE empty to the settings file it writes; when CEO_GITHUB_APP_KEY_FILE is set in /etc/ceo/env, check that openssl is installed and, from the worker's side, that the worker can't read the key file ("worker can't read the GitHub App key"); add tests for both to tests/test_deploy.py, and describe the checks in docs/hosting.md
