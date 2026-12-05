# Spec Delta

## Purpose

How CEO obtains and protects the GitHub credentials it publishes with: a bot token, or short-lived tokens of a GitHub App.

## ADDED Requirements

### Requirement: Publish as a GitHub App
When GitHub App credentials are configured, CEO SHALL publish with an installation token it creates for that publish, limited to the plan repository with contents and pull requests write, and SHALL use it for the push and the pull request calls.

#### Scenario: Publishing with an App
- **WHEN** a completed plan is published and App credentials are configured
- **THEN** CEO finds the App's installation on the plan repository and creates an installation token for that repository only, asking for contents and pull requests write and nothing else
- **AND** the installation lookup and the token request use a JWT signed with the App's key
- **AND** the push and the pull request calls of that publish use the installation token

#### Scenario: App not installed on the plan repository
- **WHEN** the App has no installation on the plan repository, or GitHub refuses to create the token
- **THEN** nothing is pushed, the failure is recorded with a clear error and retried on a later cycle, as any publishing failure is

### Requirement: One kind of credential
When the GitHub publisher is selected, CEO SHALL refuse to start unless it has exactly one complete kind of credential: a bot token, or an App's client ID and private key file.

#### Scenario: Both kinds set
- **WHEN** a bot token and App credentials are both set
- **THEN** CEO refuses to start with a clear error

#### Scenario: Incomplete App credentials
- **WHEN** only one of the App's client ID and key file is set, or the key file doesn't exist
- **THEN** CEO refuses to start with a clear error

#### Scenario: Bot token only
- **WHEN** only a bot token is set
- **THEN** CEO publishes with it as before

#### Scenario: No publisher
- **WHEN** the publisher is `none` or absent and no credentials are set
- **THEN** CEO starts as before

### Requirement: The App's private key stays secret
The private key SHALL only be read from its file by CEO. It, the JWTs signed with it and the tokens created with them SHALL never appear in a command line, the ledger, chat or logs, and SHALL never be available to a worker.

#### Scenario: Key file readable by others
- **WHEN** the key file is a symbolic link, isn't a regular file, or can be read or written by users other than its owner and group
- **THEN** CEO refuses to start with a clear error

#### Scenario: Workers not isolated
- **WHEN** App credentials are set and workers don't run as a separate user with a different UID
- **THEN** CEO refuses to start with a clear error

#### Scenario: Signing
- **WHEN** CEO signs a JWT
- **THEN** no command line contains the key, the JWT or a token

#### Scenario: Errors
- **WHEN** creating a token, the push or an API call fails
- **THEN** the recorded error and any chat message contain none of the key, a JWT or a token CEO created
