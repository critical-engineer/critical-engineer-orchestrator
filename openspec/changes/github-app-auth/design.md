# Design

## Context

See proposal.md for why. publish-results (merged) added `ceo/publish.py`: `GitHubPublisher`
holds one token from `CEO_GITHUB_PUSH_TOKEN`, hands it to git through a `GIT_ASKPASS` helper
that answers `x-access-token` as the username, and sends it as a bearer token on GitHub API calls
through `ceo.notify.open_url` (HTTPS, no redirects). `publisher_from_env` refuses a token without
isolated workers (C8 of publish-results). The loop (`ceo/run.py`) removes `publisher.token` from
errors before recording or sending them. Settings live in `/etc/ceo/env` (root:ceo 0640) inside
`/etc/ceo` (root:ceo 0750); the worker user isn't in the `ceo` group. CEO's only Python
dependency is `pyyaml`.

## Goals / Non-Goals

**Goals:**
- Publish as a GitHub App with tokens that last at most an hour and only reach the plan repository.
- Keep the private key, JWTs and tokens out of every command line, record and message.
- Keep bot-token publishing working, so an existing setup needn't change.

**Non-Goals:**
- Reading the plan repository with the App (cloning and fetching stay as they are; private
  repositories are a separate plan).
- Rotating the private key, or verifying `CEO_GITHUB_BOT` against the App's name.
- GitHub Enterprise Server, or an App installed on several repositories that CEO serves.

## Constraints

- C1. Standard library only, plus the `openssl` command-line tool for RS256 signing. `openssl` runs through `subprocess` with an argument list (no shell).
- C2. Exactly one kind of credential when the GitHub publisher is selected: CEO refuses to start with both a bot token and App settings, or with only one of `CEO_GITHUB_APP_CLIENT_ID` and `CEO_GITHUB_APP_KEY_FILE`. The `none` publisher without credentials starts as before.
- C3. The key's contents, a JWT and an installation token never appear in a command line, a remote URL, git configuration, the ledger, chat or logs. The key reaches `openssl` only as a file path.
- C4. At startup CEO refuses an App key file that is a symbolic link, isn't a regular file, or has any permission bit for others (mode & 0o007), and refuses App settings without isolated workers, as publish-results C8 does for a token.
- C5. Every GitHub call, including the installation lookup and token creation, goes through `open_url` and `check_transport` (HTTPS, no redirects).
- C6. An installation token is limited to the plan repository and to contents and pull requests write, whatever the App was granted.
- C7. Bot-token publishing behaves exactly as before: the same settings, pushes, records and errors.

## Failure Modes

| ID | Failure | Mitigation |
|----|---------|------------|
| F1 | The key, a JWT or a token leaks through the process list, an error or the ledger | C3, D2, D5; tests in 1.1 |
| F2 | A worker reads the key file | C4; the setup script checks it from the worker's side (4.1) |
| F3 | A token reaches more than the plan repository, or has more than it needs | C6, D3 |
| F4 | The App isn't installed on the plan repository, or was removed | D4: publish.failed with a clear error, retried, the engineer told as for any publishing failure |
| F5 | The box's clock is off and GitHub rejects the JWT | D2: `iat` 60 seconds in the past; the error is recorded |
| F6 | Both kinds of credential are configured and CEO uses the wrong one | C2 |
| F7 | `openssl` is missing or the key is malformed | D2: a clear publish.failed, not a crash; the setup script checks for `openssl` (4.1) |
| F8 | A redirect sends a JWT or token to another host | C5 |
| F9 | The loop records an error holding a token it doesn't know about | D5 |

## Decisions

- D1. Settings: `CEO_GITHUB_APP_CLIENT_ID` and `CEO_GITHUB_APP_KEY_FILE`, used by `CEO_PUBLISHER=github` when set, instead of `CEO_GITHUB_PUSH_TOKEN`. The key lives in its own file, by default `/etc/ceo/github-app.pem` (root:ceo 0640).
  Rejected: the key in `/etc/ceo/env` (a multi-line PEM doesn't fit an environment file, and the key would sit in CEO's environment); the App ID instead of the client ID (GitHub recommends the client ID as the JWT's `iss`); a separate setting to choose the kind of credential (C2 already makes the choice unambiguous).
- D2. The JWT is built in Python (header `{"alg":"RS256","typ":"JWT"}`; claims `iat` = now − 60 s, `exp` = now + 540 s, `iss` = client ID) and signed by `openssl dgst -sha256 -sign <key file>`, with the signing input on stdin and the signature read from stdout. A failure of `openssl` raises `PublishError` with its message, not its input.
  Rejected: the `cryptography` package or PyJWT (a new dependency for one signature); RSA in Python (hand-written cryptography); a 10-minute `exp` (no margin for clock drift).
- D3. Each publish creates a fresh installation token: `GET /repos/{owner}/{repo}/installation` with the JWT, then `POST /app/installations/{id}/access_tokens` with `repositories: [<repo name>]` and `permissions: {contents: write, pull_requests: write}`, also with the JWT. The push and the pull request calls use the installation token. It lives only in memory, and only until the next publish replaces it (D5).
  Rejected: caching tokens until they expire (publishing is rare, and a cache adds expiry handling for one saved call); setting the installation ID by hand (the lookup also proves the App is installed on this repository); an unrestricted token (it would carry everything the App was granted).
- D4. `GitHubPublisher` gets its token from a credential source with one method, `token()`, called once at the start of each publish: a fixed bot token, or the App, which creates one as D3 describes. Everything after that is unchanged: the askpass helper, the push and the API calls (C7). A failure to get a token is a `PublishError`, recorded as `publish.failed`.
  Rejected: a separate `GitHubAppPublisher` (it would duplicate the push, lease and pull request logic).
- D5. The publisher removes secrets from text itself: `redact(text)` replaces the bot token, and the JWT and installation token of the latest publish, with `[redacted]`. Starting a publish replaces the previous one's, so the publisher holds at most one of each. The loop calls `publisher.redact` instead of reading `publisher.token`, after `publish()` has returned or raised.
  Rejected: redacting by pattern (`ghs_…` tokens are changing format, and a JWT has no fixed prefix that is safe to rely on); discarding them when `publish()` returns (the loop redacts the error after that); keeping every one created in the process (the list would grow, holding tokens for no purpose).

## Risks / Trade-offs

- [The key is a long-lived secret on the box] → only CEO can read it (C4), it never leaves its file (C3), and it can be revoked and replaced on GitHub at any time.
- [`CEO_GITHUB_BOT` must be set to the App's bot login, `<app-slug>[bot]`] → docs/hosting.md says so. The check that the bot isn't one of the engineer's logins is unchanged.
- [GitHub's token format changes] → nothing parses or measures tokens; redaction uses the exact values CEO created.

## Migration Plan

1. Merge and deploy. Nothing changes until App settings are added: a bot token keeps working.
2. Create the App with contents and pull requests read/write, install it on the plan repository only, download a private key, and place it at `/etc/ceo/github-app.pem` (root:ceo 0640).
3. Set `CEO_GITHUB_APP_CLIENT_ID`, `CEO_GITHUB_APP_KEY_FILE` and `CEO_GITHUB_BOT=<app-slug>[bot]`, leave `CEO_GITHUB_PUSH_TOKEN` empty, set `CEO_PUBLISHER=github`, and run the setup script.

Rollback: remove the App settings (and the key file), or set `CEO_PUBLISHER=none`.
