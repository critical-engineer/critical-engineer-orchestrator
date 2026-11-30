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
| `CEO_GITHUB_PUSH_TOKEN` | The bot's token, read only by CEO. Empty when publishing is off. |
| `CEO_GITHUB_BOT` | The bot's GitHub login. It may never approve a gate, and must not be one of the engineer's GitHub logins (`CEO_ENGINEER_GITHUB`). |

Use a GitHub fine-grained personal access token scoped to **this repository
only**, with **contents and pull requests read/write** and nothing else. A
token in CEO's environment requires isolated workers: if `CEO_WORKER_USER` is
empty or names a user with CEO's own UID, CEO refuses to start, since a worker
running as CEO could read the token. Without a token, `none` may run with
workers as CEO (a local trial).

## Known gaps

- Data that is world-readable (e.g. a media library under `/media` or `/mnt`) can be read by the
  worker, against C5. The script warns about it rather than changing permissions other services
  may depend on.
- A local service listening on a port in the ephemeral range (32768-60999) would be reachable
  by the worker. Fixed services on the box listen below it, and setup warns about any
  non-worker listener in that range. Closing this properly means giving each run its own
  network namespace, which is beyond the POC.
