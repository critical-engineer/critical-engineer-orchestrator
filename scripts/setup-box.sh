#!/usr/bin/env bash
# Set up CEO on the box (hosting PR; D5, C4, C5). Run as root; safe to re-run.
#
#   sudo bash setup-box.sh [--seed-env FILE] [--engineer-github LOGIN] [--ref REF]
#
# --seed-env FILE         copy CEO_CHANNEL / CEO_MATRIX_* / CEO_SIGNAL_* settings from FILE
#                         (e.g. ~/.config/ceo/env) into /etc/ceo/env the first time
# --engineer-github LOGIN the engineer's GitHub login (approves plans by merging)
# --ref REF               git ref of CEO to install (default: main)
#
# What it does:
#   users      ceo (orchestrator), ceo-worker (agents and checks), shared group
#              ceo-share for the work directory only; no sudo/docker for either
#   sudoers    ceo may run commands as ceo-worker; nothing else
#   firewall   ceo-worker can't reach the home network or local services
#   code       /opt/ceo, owned by root (neither user can change it)
#   settings   /etc/ceo/env (root:ceo 0640); ledger in /var/lib/ceo
#   service    ceo.service runs `python -m ceo.run loop` as ceo
# and finishes by checking the sandbox from the worker's point of view.

set -euo pipefail

REPO_URL="https://github.com/critical-engineer/critical-engineer-orchestrator.git"
REPO_SLUG="critical-engineer/critical-engineer-orchestrator"
REF="main"
SEED_ENV=""
ENGINEER_GITHUB=""

while [ $# -gt 0 ]; do
  case "$1" in
    --seed-env) SEED_ENV="$2"; shift 2 ;;
    --engineer-github) ENGINEER_GITHUB="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0 ..." >&2; exit 1; }
if [ -n "$SEED_ENV" ] && [ ! -r "$SEED_ENV" ]; then
  echo "--seed-env: can't read $SEED_ENV" >&2; exit 1
fi
say() { printf '\n==> %s\n' "$*"; }

say "users and groups"
getent group ceo-share >/dev/null || groupadd --system ceo-share
id ceo >/dev/null 2>&1 || useradd --system --user-group --create-home --home-dir /var/lib/ceo --shell /bin/bash ceo
id ceo-worker >/dev/null 2>&1 || useradd --system --user-group --create-home --home-dir /var/lib/ceo-worker --shell /bin/bash ceo-worker
usermod -aG ceo-share ceo
usermod -aG ceo-share ceo-worker
for user in ceo ceo-worker; do
  for group in sudo admin wheel docker adm lxd; do
    gpasswd -d "$user" "$group" >/dev/null 2>&1 || true
  done
  passwd -l "$user" >/dev/null
done
chmod 0750 /var/lib/ceo /var/lib/ceo-worker

say "directories"
# /srv/ceo is root's and not writable by the worker group, so a worker can't
# rename or replace "work" (e.g. with a symlink to /etc) for a later root run
# of this script to chown/chmod. Only "work" itself is shared.
install -d -o root -g root -m 0755 /srv/ceo
if [ -L /srv/ceo/work ]; then
  echo "/srv/ceo/work is a symlink; refusing to change its owner or mode (remove it and re-run)" >&2
  exit 1
fi
install -d -o ceo -g ceo-share -m 2770 /srv/ceo/work
install -d -o root -g ceo -m 0750 /etc/ceo

say "stopping CEO while it is updated and the sandbox is checked"
# The checks below kill every worker process; CEO must not be running a task.
# Stopped before anything changes: CEO's code is replaced below, and
# ceo.service requires the firewall, so restarting the firewall would
# restart a running CEO.
# stop_ceo: stop CEO and confirm it has stopped. Fails if the stop fails or
# the state can't be confirmed (a failed status query isn't "stopped").
stop_ceo() {
  local state
  systemctl stop ceo.service || return 1
  state=$(systemctl is-active ceo.service 2>/dev/null) || true
  [ "$state" = inactive ] || [ "$state" = failed ]
}
# Not started at boot until the checks below pass (a failed check leaves it
# disabled, so a reboot can't start an unchecked CEO). On a first install
# there is no unit yet, so nothing to stop.
if [ -f /etc/systemd/system/ceo.service ]; then
  systemctl disable ceo.service 2>/dev/null || true
  if ! stop_ceo; then
    echo "couldn't stop ceo.service or confirm it stopped; not running the checks, which kill worker processes." >&2
    exit 1
  fi
fi

say "CEO code in /opt/ceo ($REF)"
if [ -d /opt/ceo/.git ]; then
  git -C /opt/ceo fetch -q origin
  git -C /opt/ceo checkout -q --detach "origin/$REF" 2>/dev/null || git -C /opt/ceo checkout -q --detach "$REF"
else
  git clone -q "$REPO_URL" /opt/ceo
  git -C /opt/ceo checkout -q --detach "$REF"
fi
[ -d /opt/ceo/.venv ] || python3 -m venv /opt/ceo/.venv
# The dev extras (pytest) too: checks run with this venv first on PATH.
/opt/ceo/.venv/bin/pip install -q --upgrade "/opt/ceo[dev]"
chown -R root:root /opt/ceo
chmod -R go-w /opt/ceo

say "CEO's clone of the plan repo"
[ -d /var/lib/ceo/plans/.git ] || runuser -u ceo -- git clone -q "$REPO_URL" /var/lib/ceo/plans

say "opencode for the worker user"
if ! runuser -u ceo-worker -- test -x /var/lib/ceo-worker/.opencode/bin/opencode; then
  # The official installer, run as the worker into its own home.
  runuser -u ceo-worker -- env HOME=/var/lib/ceo-worker bash -c 'curl -fsSL https://opencode.ai/install | bash'
fi
runuser -u ceo-worker -- env HOME=/var/lib/ceo-worker /var/lib/ceo-worker/.opencode/bin/opencode --version

say "settings (/etc/ceo/env)"
if [ ! -f /etc/ceo/env ]; then
  {
    echo "# CEO settings. Secret: root:ceo 0640. Read by ceo.service."
    echo "CEO_LEDGER=/var/lib/ceo/ledger.db"
    echo "CEO_PLAN_REPO=$REPO_SLUG"
    echo "CEO_PLAN_REPO_DIR=/var/lib/ceo/plans"
    echo "# Comma-separated OpenSpec change names to run; empty = only read chat."
    echo "CEO_PLANS="
    echo "CEO_WORK_ROOT=/srv/ceo/work"
    echo "CEO_WORKER_USER=ceo-worker"
    echo "CEO_OPENCODE_BIN=/var/lib/ceo-worker/.opencode/bin/opencode"
    echo "CEO_ENGINEER_GITHUB=$ENGINEER_GITHUB"
    echo "# Result publishing: none (keep results on the box) or github."
    echo "CEO_PUBLISHER=none"
    echo "# The bot's GitHub token (this repository only; contents and pull requests read/write)."
    echo "CEO_GITHUB_PUSH_TOKEN="
    echo "# The bot's GitHub login; it may never be one of the engineer's logins."
    echo "CEO_GITHUB_BOT="
    echo "# Or publish as a GitHub App (recommended): its client ID and private key file"
    echo "# (/etc/ceo/github-app.pem, root:ceo 0640), with the token empty."
    echo "CEO_GITHUB_APP_CLIENT_ID="
    echo "CEO_GITHUB_APP_KEY_FILE="
    echo "CEO_BUDGET_USD=20"
    echo "CEO_INTERVAL=60"
    if [ -n "$SEED_ENV" ]; then
      grep -E '^(CEO_CHANNEL|CEO_MATRIX_[A-Z_]+|CEO_SIGNAL_[A-Z_]+|CEO_ENGINEER_CHAT)=' "$SEED_ENV" || true
    fi
  } > /etc/ceo/env
fi
chown root:ceo /etc/ceo/env
chmod 0640 /etc/ceo/env

say "sudoers: ceo may run commands as ceo-worker, nothing else"
visudo -cf /opt/ceo/deploy/sudoers-ceo >/dev/null
install -o root -g root -m 0440 /opt/ceo/deploy/sudoers-ceo /etc/sudoers.d/ceo
visudo -c >/dev/null

say "firewall for ceo-worker"
nft -c -f /opt/ceo/deploy/ceo-worker.nft
install -o root -g root -m 0644 /opt/ceo/deploy/ceo-worker.nft /etc/ceo/ceo-worker.nft
install -o root -g root -m 0644 /opt/ceo/deploy/ceo-firewall.service /etc/systemd/system/ceo-firewall.service
install -o root -g root -m 0644 /opt/ceo/deploy/ceo.service /etc/systemd/system/ceo.service
systemctl daemon-reload
systemctl enable --now ceo-firewall.service
systemctl restart ceo-firewall.service

say "checking the sandbox from the worker's side"
fail=0
ok()   { echo "  ok   $*"; }
bad()  { echo "  FAIL $*"; fail=1; }
# Run as the worker and return the command's own exit status (126/127 if the
# account switch itself fails, which every check below treats as a failure).
as_worker() { runuser -u ceo-worker -- "$@"; }
# A negative check only means something if the same mechanism works positively,
# so every "can't" below has a control that must succeed first.
expect_exit() {  # expect_exit <code> <description> <command...>
  local want=$1 desc=$2; shift 2
  local got=0
  "$@" >/dev/null 2>&1 || got=$?   # `|| got=$?` keeps `set -e` from aborting the script
  if [ "$got" -eq "$want" ]; then ok "$desc"; else bad "$desc (exit $got, expected $want)"; fi
}
# blocked_for_worker <description> <url> [curl options]: the worker gets curl's 7 ("couldn't
# connect") only means something if root *can* connect, so root goes first.
# Root reached it only on 0 (a response) or 52 (connected, empty reply); 7
# (refused) or 28 (timed out) mean nothing answers, and any other exit means
# root's own attempt failed. Either way the block can't be tested: a warning.
blocked_for_worker() {
  local desc=$1 url=$2 got=0
  shift 2
  curl -s -k -m 3 -o /dev/null "$@" "$url" >/dev/null 2>&1 || got=$?
  case $got in
    0|52) expect_exit 7 "$desc" as_worker curl -s -k -m 3 -o /dev/null "$@" "$url" ;;
    7|28) echo "  WARN $desc: nothing answers at $url even for root, so this can't be tested here" ;;
    *)    echo "  WARN $desc: root couldn't reach $url either (curl exit $got), so this can't be tested here" ;;
  esac
}
# check_app_key <settings file>: with a GitHub App configured, openssl is there
# to sign its JWT, CEO can read the key, and the worker can't.
check_app_key() {
  local key
  # Indented lines count too: systemd's EnvironmentFile accepts them.
  key=$(sed -n 's/^[[:space:]]*CEO_GITHUB_APP_KEY_FILE=//p' "$1" | tail -n 1)
  case "$key" in  # systemd accepts either quote style
    \"*\") key=${key#\"}; key=${key%\"} ;;
    \'*\') key=${key#\'}; key=${key%\'} ;;
  esac
  [ -n "$key" ] || return 0
  if command -v openssl >/dev/null 2>&1; then ok "openssl is installed (it signs the GitHub App JWT)"
  else bad "openssl isn't installed, so CEO can't sign the GitHub App JWT"; fi
  expect_exit 0 "ceo can read the GitHub App key"      runuser -u ceo -- test -r "$key"
  expect_exit 1 "worker can't read the GitHub App key" as_worker test -r "$key"
}
# is_worker_probe <pid>: a live (not zombie) `sleep` owned by the worker.
is_worker_probe() {
  local info
  info=$(ps -o user:32=,stat=,comm= -p "$1" 2>/dev/null) || return 1  # wide: no "ceo-wor+"
  set -- $info
  [ "${1:-}" = ceo-worker ] && [ "${2#Z}" = "${2:-}" ] && [ -n "${2:-}" ] && [ "${3:-}" = sleep ]
}

if as_worker true; then ok "can run commands as the worker"; else bad "can't run commands as the worker"; fi
expect_exit 0 "worker can read its own home"            as_worker test -r /var/lib/ceo-worker
expect_exit 1 "worker can't read CEO's settings"        as_worker test -r /etc/ceo/env
check_app_key /etc/ceo/env
expect_exit 1 "worker can't read CEO's home or ledger"  as_worker test -r /var/lib/ceo
# Read (-r) lists a directory; search (-x) is enough to open a file by its path.
if as_worker bash -c 'for d in /home/* /root; do [ -e "$d" ] || continue; { test -r "$d" || test -x "$d"; } && { echo "$d"; exit 1; }; done; exit 0'
then ok "worker can't read or enter any home directory"; else bad "worker can read or enter a home directory (or the check couldn't run)"; fi
expect_exit 1 "worker has no sudo"                      as_worker sudo -n true
if id -nG ceo-worker | grep -qwE "docker|sudo|adm|lxd"; then bad "worker is in a privileged group"; else ok "worker isn't in docker/sudo/adm/lxd"; fi
expect_exit 0 "ceo can run as the worker"               runuser -u ceo -- sudo -n -u ceo-worker true
# The cleanup CEO runs after every task (Sandbox._clean_up): nothing survives it.
# Start a known process first and check it by PID, so the check can't pass
# because the process never started.
probe=$(runuser -u ceo -- sudo -n -u ceo-worker -- bash -c 'nohup sleep 300 >/dev/null 2>&1 & echo $!' 2>/dev/null || true)
if [ -n "$probe" ] && is_worker_probe "$probe"; then
  runuser -u ceo -- sudo -n -u ceo-worker -- pkill -KILL -u ceo-worker || true
  sleep 1
  if is_worker_probe "$probe"; then bad "a worker process survived CEO's cleanup (pid $probe)"
  else ok "no worker process survives CEO's cleanup"; fi
else
  bad "couldn't start a test process as the worker, so CEO's cleanup is untested"
fi
# Network: curl exit 7 means "couldn't connect" (refused or rejected), so a
# typo, a missing curl or a failed account switch can't pass these.
expect_exit 0 "worker can reach the internet"           as_worker curl -s -m 10 -o /dev/null https://opencode.ai/
if nft list table inet ceo_worker >/dev/null 2>&1; then ok "the worker firewall table is loaded"; else bad "the worker firewall table isn't loaded"; fi
# A local service of our own, on a fixed port below the ephemeral range, so the
# loopback block is always tested against something that is really listening.
listen_dir=$(mktemp -d)
python3 -m http.server 18999 --bind 127.0.0.1 --directory "$listen_dir" >/dev/null 2>&1 &
listener=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do curl -s -m 1 -o /dev/null http://127.0.0.1:18999/ && break; sleep 0.5; done
expect_exit 0 "root reaches a test service on 127.0.0.1:18999" curl -s -m 3 -o /dev/null http://127.0.0.1:18999/
expect_exit 7 "worker can't reach that local service"     as_worker curl -s -m 3 -o /dev/null http://127.0.0.1:18999/
kill "$listener" 2>/dev/null || true
rm -rf "$listen_dir"
gateway=$(ip route | awk '/^default/ {print $3; exit}')
if [ -z "$gateway" ]; then
  bad "no default route found; couldn't check the home network"
else
  blocked_for_worker "worker can't reach the home network ($gateway, http)"  "http://$gateway/"
  blocked_for_worker "worker can't reach the home network ($gateway, https)" "https://$gateway/"
fi
blocked_for_worker "worker has no IPv6 beyond loopback" "https://opencode.ai/" -6
expect_exit 0 "checks can run pytest as the worker" as_worker env PATH=/opt/ceo/.venv/bin:/usr/bin:/bin python -m pytest --version

# The ephemeral port range stays open on loopback for the servers checks start
# themselves; anything else listening there is reachable by the worker.
worker_uid=$(id -u ceo-worker)
exposed=$(ss -Hltnue 2>/dev/null | awk -v w="uid:$worker_uid" '{
  n = split($5, a, ":"); p = a[n] + 0
  if (p >= 32768 && p <= 60999 && index($0, w " ") == 0) print $5 }' | sort -u | tr '\n' ' ')
if [ -n "$exposed" ]; then
  echo "  WARN non-worker services listen in the ephemeral range the worker may reach: $exposed"
fi

# Mounted data (media libraries, backups) is often world-readable. C5 says the
# worker shouldn't read it, but other services may depend on those permissions,
# so this warns instead of changing them.
for d in /media/* /media/*/* /mnt/*; do
  [ -d "$d" ] || continue
  if runuser -u ceo-worker -- test -r "$d" 2>/dev/null; then
    echo "  WARN worker can read $d. C5 says it shouldn't; decide, e.g.: chmod o-rx $d"
  fi
done

if [ "$fail" -ne 0 ]; then
  echo "Some checks FAILED; see above. ceo.service is left stopped and disabled."
  exit 1
fi

say "starting CEO"
systemctl enable ceo.service
systemctl start ceo.service
sleep 2
if systemctl is-active --quiet ceo.service; then
  echo "  ok   ceo.service is running"
  echo "All checks passed."
else
  echo "  FAIL ceo.service didn't start: journalctl -u ceo -n 50"
  exit 1
fi
