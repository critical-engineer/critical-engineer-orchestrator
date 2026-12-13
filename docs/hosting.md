# Hosting CEO on the box

`scripts/setup-box.sh` installs CEO as a service with the workers sandboxed (D5, C4, C5).
It runs as root, is safe to re-run, and ends by checking the sandbox from the worker's side.

## Run it

```sh
git clone https://github.com/critical-engineer/critical-engineer-orchestrator.git
sudo bash critical-engineer-orchestrator/scripts/setup-box.sh \
  --seed-env ~/.config/ceo/env \
  --engineer-github <your GitHub login>
```

`--seed-env` copies the chat settings (`CEO_CHANNEL`, `CEO_MATRIX_*`, `CEO_SIGNAL_*`) into `/etc/ceo/env` the
first time. Read the script first: it creates users, a sudoers rule and firewall rules.

For anything beyond trying it out, install a commit you've reviewed rather than a moving branch:
`--ref <commit sha>`.

## What you get

| | |
|---|---|
| `ceo` | Runs the orchestrator (`ceo.service`). Owns the ledger (`/var/lib/ceo/ledger.db`) and its clone of the plan repo (`/var/lib/ceo/plans`). |
| `ceo-worker` | Runs agents and checks. Has its own `opencode`. No sudo, no docker; can't read `/home`, CEO's settings or the ledger. |
| `ceo-share` | Group shared by both, for `/srv/ceo/work` only (per-task workspaces). |
| `/opt/ceo` | CEO's code, owned by root: neither user can change it. |
| `/etc/ceo/env` | Settings (root:ceo 0640), including the Matrix token. |
| sudoers | `ceo` may run commands as `ceo-worker`; nothing else. |
| firewall | `ceo-firewall.service` loads the `inet ceo_worker` table. For the worker, loopback is **denied by default** (no local service is reachable, whatever its port) except DNS to systemd-resolved (127.0.0.53/54) and the kernel's ephemeral port range, where tests start their own servers; the home network is blocked, and so is all IPv6 beyond loopback (a home network may use a global IPv6 prefix); the internet stays open over IPv4 (the model API). |

## After setup

1. **Pick plans to run**: set `CEO_PLANS=<change>` in `/etc/ceo/env`, then
   `sudo systemctl restart ceo`. Empty means CEO only reads chat.
2. **Logs**: `journalctl -u ceo -f`.
3. **Worker model**: the default is OpenCode's free tier. For a paid model, configure the
   worker's opencode (`sudo -u ceo-worker -H /var/lib/ceo-worker/.opencode/bin/opencode auth login`)
   with a key that has its own credit limit (C3), and set `CEO_WORKER_MODEL`.
4. **The skill**: point its `authorized_keys` line (docs/skill.md) at `/opt/ceo/.venv/bin/python`
   and `--env-file /etc/ceo/env`, in `~ceo/.ssh/authorized_keys`.

## Result publishing

When every task of a plan is completed, CEO can push the result as
`ceo/<change>/integration` and open one pull request against `main` for the
engineer to review and merge. It never pushes to `main` or any branch outside
`ceo/`. These settings live in `/etc/ceo/env`:

| Setting | Meaning |
|---|---|
| `CEO_PUBLISHER` | `none` (the default: keep results on the box) or `github`. An unknown value stops CEO at startup. |
| `CEO_GITHUB_APP_CLIENT_ID` | A GitHub App's client ID: publish as that App (recommended). |
| `CEO_GITHUB_APP_KEY_FILE` | That App's private key file, normally `/etc/ceo/github-app.pem`. |
| `CEO_GITHUB_PUSH_TOKEN` | Instead of an App: a bot account's token, read only by CEO. |
| `CEO_GITHUB_BOT` | The login CEO publishes as: `<app-slug>[bot]` for an App, or the bot account's login. It may never approve a gate, and must not be one of the engineer's GitHub logins (`CEO_ENGINEER_GITHUB`). |

With `github`, set either both App settings or the bot token, never both: CEO
refuses to start otherwise. Any of them in CEO's settings requires isolated
workers: if `CEO_WORKER_USER` is empty or names a user with CEO's own UID, CEO
refuses to start, since a worker running as CEO could read them. Without them,
`none` may run with workers as CEO (a local trial).

### As a GitHub App (recommended)

CEO signs a short-lived JWT with the App's private key for each publish, and
uses it to create an installation token for this repository only, with
contents and pull requests write. That token expires within an hour. CEO
keeps it in memory, never on disk, and gives it only to the `git` push (through
that one process's environment) and to its GitHub API calls. Signing uses the
`openssl` command-line tool.

1. Create the App (your organisation's settings, *Developer settings → GitHub
   Apps → New GitHub App*): no webhook, **Repository permissions** *Contents:
   Read and write* and *Pull requests: Read and write*, nothing else, and *Only
   on this account*.
2. Install it on **this repository only**.
3. Generate a private key (the App's settings, *Credentials → Key pairs → New
   key*; older layouts have *Private keys → Generate a private key* at the
   bottom of the General page), and copy the downloaded `.pem` to the box as
   `/etc/ceo/github-app.pem`, owned `root:ceo` with mode `0640`. Delete the
   download afterwards. CEO refuses to start if the file is a symbolic link,
   isn't a regular file, or can be used by others. When this setting is set,
   the setup script also checks that `openssl` is installed, that CEO can read
   the key, and, from the worker's side, that the worker can't.
4. In `/etc/ceo/env`: `CEO_PUBLISHER=github`, `CEO_GITHUB_APP_CLIENT_ID` (on
   the App's page), `CEO_GITHUB_APP_KEY_FILE=/etc/ceo/github-app.pem`,
   `CEO_GITHUB_BOT=<app-slug>[bot]`, and `CEO_GITHUB_PUSH_TOKEN` empty.

To stop CEO publishing, delete the key on the App's page (and the file), or
uninstall the App. Deleting the key stops new tokens, but a token already
issued stays valid until it expires, within the hour. Uninstalling the App
also removes its access to the repository.

### As a bot account

A bot token still works: a GitHub fine-grained personal access token scoped to
**this repository only**, with **contents and pull requests read/write** and
nothing else. It stays valid until it expires or is revoked, which is why the
App is recommended.

### Review pull requests

The first time a plan has a commit for the engineer to review (a high-blast-radius
task, or a task that made unsanctioned assumptions), CEO opens the plan's draft
pull request from `ceo/<change>/integration` to `main` and links it from that
gate's chat message. The same draft pull request is reused for every later
review and at completion, so a plan never gets a second one.

While a review gate is open, the branch shows all approved work plus, at most,
one gated commit: the oldest open gate's commit, and only when it was built on
the current approved work. A commit built on older work is never shown; the
pull request description and the gate's message say so, and approving it runs
the task again. When the gate is decided the branch moves back to the approved
work (or, after an approval, keeps the now-integrated commit), and the next
waiting gate's commit is shown if it qualifies.

The pull request stays a draft until the plan completes. Only then does CEO mark
it ready for review for the final merge. Gates are still decided in chat or
through the skill: reviewing on GitHub does not approve a gate, and the pull
request cannot be merged while unapproved work is in it.

## Known gaps

- Data that is world-readable (e.g. a media library under `/media` or `/mnt`) can be read by the
  worker, against C5. The script warns about it rather than changing permissions other services
  may depend on.
- A local service listening on a port in the ephemeral range (32768-60999) would be reachable
  by the worker. Fixed services on the box listen below it, and setup warns about any
  non-worker listener in that range. Closing this properly means giving each run its own
  network namespace, which is beyond the POC.
