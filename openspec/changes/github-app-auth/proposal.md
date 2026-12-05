# Proposal

## Why

publish-results lets CEO publish with one long-lived token: a personal access token of a bot
account. GitHub recommends a GitHub App for long-lived automation instead. An App doesn't depend
on a person or take a seat, its tokens expire after an hour, and it can be installed on just the
plan repository. CEO should be able to publish as an App, so publishing can be turned on without
a long-lived bot token: the App's private key stays on the box in a file only CEO can read, and
what git and GitHub's API are given are tokens that expire within an hour. A bot token stays
possible, but the App is the recommended setup.

## What Changes

- CEO can publish as a GitHub App. For each publish it signs a short-lived JWT with the App's
  private key, looks up the App's installation on the plan repository, and creates an
  installation token limited to that repository, with contents and pull requests write. The push
  and the pull request calls use that token exactly as they use the bot token today.
- The App's private key is kept in a file that only CEO can read. CEO refuses to start if the
  file is readable by anyone else, or if workers aren't isolated.
- The token, the JWT and the key never appear in a command line, the ledger, chat or logs, as
  today's token doesn't.
- Bot-token publishing keeps working unchanged. CEO refuses to start when both kinds of
  credential are set.

## Capabilities

### New Capabilities
- `publishing-credentials`: how CEO obtains and protects the GitHub credentials it publishes with.

### Modified Capabilities

## Impact

- Builds on publish-results (merged): the GitHub publisher gets its token from a credential
  source instead of a fixed setting. No change to what is pushed or to the pull request.
- New settings: the App's client ID and the path of its private key file.
- New external tool: `openssl` signs the JWT (RS256). No new Python dependency. The setup
  script checks that `openssl` is installed and that the worker can't read the key.
- The loop's redaction of publishing errors covers every token and JWT CEO created.
