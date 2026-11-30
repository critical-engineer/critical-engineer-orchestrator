"""Publishing a completed plan for review (T16).

A plan's work lives on ``ceo/<change>/integration`` in CEO's own clone. This
module puts the results where the engineer can review them: it pushes that one
branch over HTTPS and opens (or updates) a single pull request whose description
is built only from the ledger. Publishing goes through a small interface, chosen
by ``CEO_PUBLISHER``; ``none`` keeps everything on the box.

The token is only ever placed in the environment of the git process that needs
it, through a temporary ``GIT_ASKPASS`` helper. It never appears in an argument,
a remote URL, git configuration, the ledger or an error.

Configuration (environment):
  CEO_PUBLISHER          "none" (default) or "github"
  CEO_GITHUB_PUSH_TOKEN  the bot's token for the plan repo
  CEO_WORKER_USER        the isolated worker user (required with a token/github)
  CEO_PLAN_REPO          owner/name of the plan repo
  CEO_PLAN_REPO_DIR      CEO's own clone of it
"""

import json
import os
import pwd
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

from ceo.ledger import record_event
from ceo.notify import ChannelError, check_transport, open_url

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_ASKPASS = """#!{python}
import os
import sys

prompt = sys.argv[1] if len(sys.argv) > 1 else ""
if "username" in prompt.lower():
    print("x-access-token")
else:
    print(os.environ.get("CEO_GIT_ASKPASS_TOKEN", ""))
"""


class PublishError(Exception):
    pass


class Publisher(Protocol):
    """Publishes a completed plan, returning where it went (or None)."""

    def publish(self, conn, plan_id: int) -> str | None: ...


def _scrub(text: str, secret: str) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    return text


def _plan(conn, plan_id: int):
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise PublishError(f"no plan {plan_id}")
    return plan


def _integration_branch(change: str) -> str:
    return f"ceo/{change}/integration"


def _event_details(conn, plan_id: int, kind: str) -> list[dict]:
    details = []
    for row in conn.execute(
        "SELECT detail FROM events WHERE plan_id = ? AND kind = ? ORDER BY id",
        (plan_id, kind),
    ):
        try:
            detail = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict):
            details.append(detail)
    return details


def _done_event(conn, plan_id: int, approved_sha: str) -> dict | None:
    for detail in _event_details(conn, plan_id, "publish.done"):
        if detail.get("approved_sha") == approved_sha:
            return detail
    return None


def _workers_are_isolated(user: str) -> bool:
    user = (user or "").strip()
    if not user:
        return False
    try:
        return pwd.getpwnam(user).pw_uid != os.getuid()
    except KeyError:
        return False


def publisher_from_env(env: dict[str, str] | None = None) -> Publisher:
    env = os.environ if env is None else env
    kind = env.get("CEO_PUBLISHER") or "none"
    token = env.get("CEO_GITHUB_PUSH_TOKEN") or ""
    worker = env.get("CEO_WORKER_USER") or ""

    if kind not in ("none", "github"):
        raise PublishError(f"unknown CEO_PUBLISHER {kind!r} (expected none or github)")

    # A token in CEO's environment would be readable by a worker running as
    # CEO, whichever publisher is selected (C8).
    if (token or kind == "github") and not _workers_are_isolated(worker):
        raise PublishError(
            "a publishing token needs an isolated worker: set CEO_WORKER_USER to a"
            " user with a different UID than CEO (C8)"
        )

    if kind == "none":
        return NonePublisher()

    return GitHubPublisher(
        repo=env.get("CEO_PLAN_REPO", ""),
        path=Path(env.get("CEO_PLAN_REPO_DIR", ".")),
        token=token,
    )


class NonePublisher:
    """Keep results on the box; record that publishing was skipped."""

    def publish(self, conn, plan_id: int) -> None:
        plan = _plan(conn, plan_id)
        record_event(
            conn,
            "publish.skipped",
            plan_id=plan_id,
            detail={
                "approved_sha": plan["approved_sha"],
                "branch": _integration_branch(plan["change"]),
                "publisher": "none",
            },
        )
        return None


def _git(path, *args: str, env: dict[str, str] | None = None, secret: str = "", check: bool = True):
    result = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    if check and result.returncode != 0:
        raise PublishError(
            _scrub(f"git {args[0]} failed: {result.stderr.strip()}", secret)
        )
    return result


class _AskPass:
    """The token lives only in this helper's environment, for one git process."""

    def __init__(self, token: str):
        self.token = token
        self._dir = None

    def __enter__(self) -> dict[str, str]:
        self._dir = tempfile.TemporaryDirectory(prefix="ceo-publish-")
        helper = Path(self._dir.name) / "askpass.py"
        helper.write_text(_ASKPASS.format(python=os.sys.executable), encoding="utf-8")
        helper.chmod(0o755)
        env = os.environ.copy()
        env.pop("CEO_GIT_ASKPASS_TOKEN", None)
        env["CEO_GIT_ASKPASS_TOKEN"] = self.token
        env["GIT_ASKPASS"] = str(helper)
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def __exit__(self, *exc_info) -> None:
        if self._dir is not None:
            self._dir.cleanup()
            self._dir = None


def _valid_branch(branch: str) -> bool:
    if not isinstance(branch, str) or not branch.startswith("ceo/") or branch == "ceo/":
        return False
    if branch.startswith("-") or ".." in branch or branch.endswith("/"):
        return False
    if any(ch.isspace() or ord(ch) < 0x20 for ch in branch):
        return False
    return not any(ch in branch for ch in ":?*[\\~^")


def _remote_tip(path, branch: str, env: dict[str, str], token: str) -> str | None:
    ref = f"refs/heads/{branch}"
    result = _git(path, "ls-remote", "--heads", "origin", ref, env=env, secret=token)
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == ref:
            return parts[0]
    return None


def push_branch(
    conn,
    plan_id: int,
    path,
    branch: str,
    commit: str,
    token: str,
    *,
    remote: str = "origin",
) -> str:
    """Push one ``ceo/`` branch with a lease based on the ledger (C3, D5)."""
    if not _valid_branch(branch):
        record_event(
            conn,
            "publish.refused",
            plan_id=plan_id,
            detail={"branch": branch, "commit": commit, "reason": "only ceo/ branches may be pushed"},
        )
        raise PublishError(f"refusing to push branch outside ceo/: {branch!r}")

    intents = [
        detail.get("commit")
        for detail in _event_details(conn, plan_id, "publish.intent")
        if detail.get("branch") == branch
    ]
    pushed = [
        detail.get("commit")
        for detail in _event_details(conn, plan_id, "publish.pushed")
        if detail.get("branch") == branch
    ]
    pushed_set = {c for c in pushed if c}
    unrecorded_intents = [c for c in intents if c and c not in pushed_set]
    last_pushed = next((c for c in reversed(pushed) if c), None)

    with _AskPass(token) as env:
        tip = _remote_tip(path, branch, env, token)

        if tip == commit:
            # A previous push succeeded but CEO stopped before recording it.
            record_event(
                conn,
                "publish.pushed",
                plan_id=plan_id,
                detail={"branch": branch, "commit": commit, "adopted": True},
            )
            return commit

        if tip is not None and tip in unrecorded_intents:
            # CEO's own earlier push, from an intent it never got to record.
            record_event(
                conn,
                "publish.pushed",
                plan_id=plan_id,
                detail={"branch": branch, "commit": tip, "adopted": True},
            )
            last_pushed = tip
        elif tip is not None and tip != last_pushed:
            raise PublishError(
                f"remote {branch} is at {tip}, which CEO never pushed; not overwriting it"
            )

        lease = last_pushed or ""
        record_event(
            conn,
            "publish.intent",
            plan_id=plan_id,
            detail={"branch": branch, "commit": commit},
        )
        args = [
            "push",
            f"--force-with-lease=refs/heads/{branch}:{lease}",
            remote,
            f"refs/heads/{branch}:refs/heads/{branch}",
        ]
        _git(path, *args, env=env, secret=token)

    record_event(
        conn,
        "publish.pushed",
        plan_id=plan_id,
        detail={"branch": branch, "commit": commit},
    )
    return commit


class GitHubPublisher:
    """Publish over HTTPS, using GitHub's REST API through ``open_url`` (C5)."""

    def __init__(
        self,
        *,
        repo: str,
        path,
        token: str,
        api: str = "https://api.github.com",
        timeout: float = 30,
        branch: str = "main",
    ):
        if not _REPO.fullmatch(repo or ""):
            raise PublishError(f"not a GitHub repo name: {repo!r}")
        check_transport(api, "GitHub API URL")
        self.repo = repo
        self.path = Path(path)
        self.token = token or ""
        self.api = api
        self.timeout = timeout
        self.branch = branch

    def _request(self, method: str, path: str, payload: dict | None = None):
        check_transport(self.api, "GitHub API URL")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "critical-engineer-orchestrator",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.api.rstrip("/") + path, data=data, headers=headers, method=method
        )
        try:
            raw = open_url(request, self.timeout)
        except urllib.error.HTTPError as exc:
            raise PublishError(f"GitHub {method} {path}: HTTP {exc.code}") from exc
        except ChannelError as exc:
            raise PublishError(f"GitHub {method} {path}: {exc}") from exc
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise PublishError(f"GitHub {method} {path}: response is not JSON") from exc

    def _find_pull(self, branch: str) -> dict | None:
        owner = self.repo.split("/", 1)[0]
        per_page = 100
        for page in range(1, 11):
            query = urlencode(
                {
                    "head": f"{owner}:{branch}",
                    "state": "open",
                    "per_page": per_page,
                    "page": page,
                }
            )
            pulls = self._request("GET", f"/repos/{self.repo}/pulls?{query}")
            if not isinstance(pulls, list):
                raise PublishError("GitHub: unexpected response listing pull requests")
            for pull in pulls:
                head = pull.get("head") if isinstance(pull, dict) else None
                ref = head.get("ref") if isinstance(head, dict) else None
                if ref == branch and isinstance(pull.get("number"), int):
                    return pull
            if len(pulls) < per_page:
                return None
        return None

    def _description(self, conn, plan) -> str:
        lines = [
            f"## Publish {plan['change']} for review",
            "",
            f"Repository: `{plan['repo']}`",
            f"Approved commit: `{plan['approved_sha']}`",
            f"Integration branch: `{_integration_branch(plan['change'])}`",
            "",
            "### Tasks",
        ]
        tasks = conn.execute(
            "SELECT id, status FROM tasks WHERE plan_id = ? AND tombstoned = 0",
            (plan["id"],),
        ).fetchall()
        tasks = sorted(tasks, key=lambda row: _task_key(row["id"]))
        if not tasks:
            lines.append("No tasks.")
        for task in tasks:
            run = conn.execute(
                "SELECT * FROM runs WHERE plan_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1",
                (plan["id"], task["id"]),
            ).fetchone()
            lines.append(f"- **{task['id']}** — {task['status']}")
            if run is None:
                lines.append("  - not run")
                continue
            lines.extend(
                [
                    f"  - commit: `{_value(run['commit_sha'])}`",
                    f"  - check: `{_value(run['check_command'])}`",
                    f"  - exit code: {_value(run['check_exit'])}",
                    f"  - model: {_value(run['model'])}",
                    f"  - cost: {_value(run['cost_usd'])}",
                ]
            )

        lines.extend(["", "### Gates"])
        gates = conn.execute(
            "SELECT * FROM gates WHERE plan_id = ? ORDER BY id", (plan["id"],)
        ).fetchall()
        if not gates:
            lines.append("No gates.")
        for gate in gates:
            task = f"; task: {gate['task_id']}" if gate["task_id"] else ""
            lines.append(
                f"- **{gate['kind']}** — decision: {gate['status']};"
                f" decider: {_value(gate['decided_identity'])};"
                f" route: {_value(gate['decided_route'])}{task}"
            )
            if gate["reason"]:
                lines.append(f"  - reason: {gate['reason']}")
        return "\n".join(lines) + "\n"

    def _open_or_update(self, conn, plan, branch: str) -> str:
        body = self._description(conn, plan)
        existing = self._find_pull(branch)
        if existing is not None:
            number = existing["number"]
            updated = self._request(
                "PATCH", f"/repos/{self.repo}/pulls/{number}", {"body": body}
            )
            return (updated or existing)["html_url"]
        created = self._request(
            "POST",
            f"/repos/{self.repo}/pulls",
            {
                "title": f"Publish {plan['change']} for review",
                "head": branch,
                "base": self.branch,
                "body": body,
            },
        )
        return created["html_url"]

    def publish(self, conn, plan_id: int) -> str | None:
        plan = _plan(conn, plan_id)
        approved = plan["approved_sha"]
        if not approved:
            raise PublishError(f"plan {plan_id} is not approved")
        done = _done_event(conn, plan_id, approved)
        if done is not None:
            return done.get("url")

        branch = _integration_branch(plan["change"])
        try:
            commit = _git(
                self.path, "rev-parse", "--verify", f"refs/heads/{branch}"
            ).stdout.strip()
            push_branch(conn, plan_id, self.path, branch, commit, self.token)
            url = self._open_or_update(conn, plan, branch)
        except Exception as exc:
            message = _scrub(str(exc), self.token)
            record_event(
                conn,
                "publish.failed",
                plan_id=plan_id,
                detail={
                    "approved_sha": approved,
                    "branch": branch,
                    "error": message,
                },
            )
            if isinstance(exc, PublishError):
                raise PublishError(message) from None
            raise PublishError(message) from exc

        record_event(
            conn,
            "publish.done",
            plan_id=plan_id,
            detail={
                "approved_sha": approved,
                "branch": branch,
                "commit": commit,
                "url": url,
            },
        )
        return url


def _task_key(task_id: str) -> tuple:
    try:
        return tuple(int(part) for part in task_id.split("."))
    except ValueError:
        return (float("inf"), task_id)


def _value(value) -> str:
    return "—" if value is None else str(value)
