"""Publishing a completed plan for review (T16).

A completed plan is pushed from CEO's clone as its integration branch and
opened (or updated) as one pull request, whose description is built only from
the ledger. Publishing goes through a small ``Publisher`` interface so another
host can be added later; ``none`` keeps the results on the box.

Configuration (environment):
  CEO_PUBLISHER             "none" (default) or "github"
  CEO_GITHUB_PUSH_TOKEN     the bot's token; only ever in one git process's environment
  CEO_WORKER_USER           the isolated worker user (required with a token or github)
  CEO_PLAN_REPO             owner/name of the plan repo (github)
  CEO_PLAN_REPO_DIR         CEO's own clone of it (github)

The GitHub API URL and timeout are constructor arguments, not settings, so the
token's destination isn't configurable.
"""

import json
import os
import pwd
import sqlite3
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ceo.ledger import record_event
from ceo.notify import ChannelError, check_transport, open_url
from ceo.workspace import _GIT_SAFE

_API = "https://api.github.com"
_TIMEOUT = 30.0
_ASKPASS_TOKEN = "CEO_GITHUB_PUSH_TOKEN"


class PublishError(Exception):
    pass


class Publisher(Protocol):
    def publish(self, conn: sqlite3.Connection, plan_id: int) -> str | None: ...


@dataclass(frozen=True)
class NonePublisher:
    """Keep the results on the box. A later real publisher may still publish them."""

    def publish(self, conn: sqlite3.Connection, plan_id: int) -> None:
        plan = _plan(conn, plan_id)
        record_event(
            conn,
            "publish.skipped",
            plan_id=plan_id,
            detail={"approved_sha": plan["approved_sha"], "publisher": "none"},
        )
        return None


@dataclass
class GitHubPublisher:
    repo: str  # "owner/name"
    path: Path  # CEO's own clone
    token: str
    api: str = _API
    timeout: float = _TIMEOUT

    def publish(self, conn: sqlite3.Connection, plan_id: int) -> str:
        plan = _plan(conn, plan_id)
        approved = plan["approved_sha"]
        if not approved:
            raise PublishError(f"plan {plan_id} is not approved")

        done = _done(conn, plan_id, approved)
        if done is not None:
            return done.get("url")

        branch = f"ceo/{plan['change']}/integration"
        commit = _local_tip(Path(self.path), branch)
        if commit is None:
            message = f"the integration branch {branch} doesn't exist locally"
            _failure(conn, plan_id, {"approved_sha": approved, "branch": branch, "error": message}, self.token)
            raise PublishError(message)

        push_branch(conn, plan_id, self.path, branch, commit, self.token)
        try:
            url = self._open_or_update(conn, plan, branch, commit)
        except PublishError as exc:
            _failure(
                conn,
                plan_id,
                {"approved_sha": approved, "branch": branch, "commit": commit, "error": str(exc)},
                self.token,
            )
            raise
        record_event(
            conn,
            "publish.done",
            plan_id=plan_id,
            detail={"approved_sha": approved, "url": url},
        )
        return url

    def _open_or_update(self, conn: sqlite3.Connection, plan, branch: str, commit: str) -> str:
        owner = self.repo.split("/", 1)[0]
        head = f"{owner}:{branch}"
        query = urllib.parse.urlencode({"head": head, "state": "open"})
        pulls = self._request("GET", f"/repos/{self.repo}/pulls?{query}")
        if not isinstance(pulls, list):
            raise PublishError("GitHub: unexpected response listing pull requests")

        existing = None
        for pull in pulls:
            if not isinstance(pull, dict):
                continue
            pull_head = pull.get("head")
            pull_base = pull.get("base")
            if (
                isinstance(pull_head, dict)
                and pull_head.get("ref") == branch
                and isinstance(pull_base, dict)
                and pull_base.get("ref") == "main"
            ):
                existing = pull
                break

        body = self._description(conn, plan, commit)
        title = f"Publish {plan['change']}"
        if existing is not None:
            number = existing.get("number")
            if not isinstance(number, int):
                raise PublishError("GitHub: pull request has no number")
            updated = self._request(
                "PATCH",
                f"/repos/{self.repo}/pulls/{number}",
                {"title": title, "body": body},
            )
            url = updated.get("html_url") if isinstance(updated, dict) else None
            if not isinstance(url, str) or not url:
                url = existing.get("html_url")
            if not isinstance(url, str) or not url:
                raise PublishError("GitHub: pull request has no URL")
            return url

        created = self._request(
            "POST",
            f"/repos/{self.repo}/pulls",
            {"title": title, "head": branch, "base": "main", "body": body},
        )
        url = created.get("html_url") if isinstance(created, dict) else None
        if not isinstance(url, str) or not url:
            raise PublishError("GitHub: pull request has no URL")
        return url

    def _description(self, conn: sqlite3.Connection, plan, commit: str) -> str:
        lines = [
            f"Published by CEO for `{plan['repo']}`.",
            "",
            f"Approved commit: `{plan['approved_sha']}`",
            f"Integration branch: `ceo/{plan['change']}/integration` at `{commit}`",
            "",
            "## Tasks",
        ]
        tasks = conn.execute(
            "SELECT t.id, r.commit_sha, r.check_command, r.check_exit, r.model, r.cost_usd"
            " FROM tasks t LEFT JOIN runs r ON r.id = ("
            "   SELECT max(id) FROM runs WHERE plan_id = t.plan_id AND task_id = t.id)"
            " WHERE t.plan_id = ? AND t.tombstoned = 0",
            (plan["id"],),
        ).fetchall()
        ordered = sorted(tasks, key=lambda row: _task_key(row["id"]))
        if not ordered:
            lines.append("- (no tasks)")
        for row in ordered:
            lines.append(
                f"- task {row['id']}: commit `{row['commit_sha']}`, "
                f"check `{row['check_command']}` (exit {row['check_exit']}), "
                f"model {row['model']}, cost {row['cost_usd']}"
            )

        lines += ["", "## Gates"]
        gates = conn.execute(
            "SELECT kind, task_id, status, decided_route, decided_identity, reason"
            " FROM gates WHERE plan_id = ? ORDER BY id",
            (plan["id"],),
        ).fetchall()
        if not gates:
            lines.append("- (no gates)")
        for gate in gates:
            where = f" for task {gate['task_id']}" if gate["task_id"] else ""
            line = (
                f"- {gate['kind']}{where}: {gate['status']}, "
                f"by {gate['decided_identity'] or 'nobody'}, "
                f"via {gate['decided_route'] or 'no route'}"
            )
            if gate["reason"]:
                line += f" (reason: {gate['reason']})"
            lines.append(line)
        return "\n".join(lines)

    def _request(self, method: str, path: str, body: dict | None = None):
        url = self.api.rstrip("/") + path
        try:
            check_transport(url, "GitHub API")
        except ChannelError as exc:
            raise PublishError(str(exc)) from exc

        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "critical-engineer-orchestrator",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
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


def publisher_from_env(env: dict[str, str] | None = None) -> Publisher:
    env = os.environ if env is None else env
    kind = env.get("CEO_PUBLISHER", "none") or "none"
    token = env.get("CEO_GITHUB_PUSH_TOKEN", "") or ""
    worker = env.get("CEO_WORKER_USER", "") or ""

    # C8: a token (whichever publisher) or the GitHub publisher needs isolated
    # workers, or a worker running as CEO could read its environment.
    if token or kind == "github":
        if not worker:
            raise PublishError(
                "CEO_WORKER_USER must name a separate user (C8): a worker running as "
                "CEO could read the publishing token"
            )
        try:
            worker_uid = pwd.getpwnam(worker).pw_uid
        except KeyError as exc:
            raise PublishError(f"CEO_WORKER_USER {worker!r} doesn't exist (C8)") from exc
        if worker_uid == os.getuid():
            raise PublishError(
                "CEO_WORKER_USER must have a different UID from CEO (C8): a worker "
                "running as CEO could read the publishing token"
            )

    if kind == "none":
        return NonePublisher()
    if kind == "github":
        if not token:
            raise PublishError("CEO_PUBLISHER=github needs CEO_GITHUB_PUSH_TOKEN")
        repo = env.get("CEO_PLAN_REPO", "") or ""
        path = env.get("CEO_PLAN_REPO_DIR", "") or ""
        if not repo or not path:
            raise PublishError("CEO_PUBLISHER=github needs CEO_PLAN_REPO and CEO_PLAN_REPO_DIR")
        return GitHubPublisher(repo=repo, path=Path(path), token=token)
    raise PublishError(f"unknown CEO_PUBLISHER {kind!r} (expected none or github)")


def push_branch(
    conn: sqlite3.Connection,
    plan_id: int,
    path: str | Path,
    branch: str,
    commit: str,
    token: str,
) -> None:
    """Push ``commit`` to ``branch``, guarded by CEO's last push (D5).

    Only ``ceo/`` branches are pushed. The remote tip is checked before any
    push: a tip CEO recorded (or left an intent for) is its own earlier push;
    a tip CEO never pushed is not adopted or overwritten.
    """
    if not branch.startswith("ceo/"):
        message = f"refusing to push {branch!r}: only ceo/ branches may be pushed (C3)"
        _failure(conn, plan_id, {"branch": branch, "error": message}, token)
        raise PublishError(message)

    path = Path(path)
    with _git_env(token) as env:
        try:
            remote_tip = _remote_tip(path, branch, env, token)
        except PublishError as exc:
            _failure(conn, plan_id, {"branch": branch, "commit": commit, "error": str(exc)}, token)
            raise

        pushed = _commits(conn, plan_id, "publish.pushed")
        intents = _commits(conn, plan_id, "publish.intent")

        if remote_tip == commit:
            # The push succeeded but CEO stopped before recording it.
            if commit not in pushed:
                record_event(
                    conn,
                    "publish.pushed",
                    plan_id=plan_id,
                    detail={"branch": branch, "commit": commit},
                )
            return

        if remote_tip is None:
            # A branch deleted after its merge must not block a later publish.
            lease = ""
        elif remote_tip in pushed:
            lease = remote_tip
        elif remote_tip in intents:
            # CEO's own earlier push whose record was lost; adopt it (F9).
            record_event(
                conn,
                "publish.pushed",
                plan_id=plan_id,
                detail={"branch": branch, "commit": remote_tip},
            )
            lease = remote_tip
        else:
            message = (
                "the remote branch holds a commit CEO never pushed; not overwriting or "
                "adopting it (the engineer should look)"
            )
            _failure(
                conn,
                plan_id,
                {"branch": branch, "remote_tip": remote_tip, "commit": commit, "error": message},
                token,
            )
            raise PublishError(message)

        record_event(
            conn,
            "publish.intent",
            plan_id=plan_id,
            detail={"branch": branch, "commit": commit},
        )
        result = _git(
            path,
            [
                "push",
                f"--force-with-lease={branch}:{lease}",
                "origin",
                f"{commit}:refs/heads/{branch}",
            ],
            env=env,
        )
        if result.returncode != 0:
            error = _redact(result.stderr.strip(), token)
            _failure(
                conn,
                plan_id,
                {"branch": branch, "commit": commit, "error": f"git push failed: {error}"},
                token,
            )
            raise PublishError(f"git push failed: {error}")

    record_event(
        conn,
        "publish.pushed",
        plan_id=plan_id,
        detail={"branch": branch, "commit": commit},
    )


def _plan(conn: sqlite3.Connection, plan_id: int):
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise PublishError(f"no plan {plan_id}")
    return plan


def _done(conn: sqlite3.Connection, plan_id: int, approved: str) -> dict | None:
    for detail in _details(conn, "publish.done", plan_id):
        if detail.get("approved_sha") == approved:
            return detail
    return None


def _details(conn: sqlite3.Connection, kind: str, plan_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT detail FROM events WHERE kind = ? AND plan_id = ? ORDER BY id",
        (kind, plan_id),
    ).fetchall()
    result = []
    for row in rows:
        raw = row[0]
        try:
            detail = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            detail = {}
        if isinstance(detail, dict):
            result.append(detail)
    return result


def _commits(conn: sqlite3.Connection, plan_id: int, kind: str) -> set[str]:
    return {
        detail["commit"]
        for detail in _details(conn, kind, plan_id)
        if isinstance(detail.get("commit"), str)
    }


def _failure(conn: sqlite3.Connection, plan_id: int, detail: dict, token: str) -> None:
    safe = dict(detail)
    if "error" in safe:
        safe["error"] = _redact(str(safe["error"]), token)
    record_event(conn, "publish.failed", plan_id=plan_id, detail=safe)


def _redact(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


def _task_key(task_id: str) -> tuple:
    try:
        return tuple(int(part) for part in str(task_id).split("."))
    except ValueError:
        return (10**9, str(task_id))


def _local_tip(path: Path, branch: str) -> str | None:
    result = _git(path, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _remote_tip(path: Path, branch: str, env: dict[str, str], token: str) -> str | None:
    result = _git(path, ["ls-remote", "origin", f"refs/heads/{branch}"], env=env)
    if result.returncode != 0:
        raise PublishError(f"git ls-remote failed: {_redact(result.stderr.strip(), token)}")
    for line in result.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip() == f"refs/heads/{branch}":
            return parts[0].strip()
    return None


def _git(
    path: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    # No credential helper may store the token, and no hook may run.
    command = ["git", "-c", "credential.helper=", *_GIT_SAFE, "-C", str(path), *args]
    return subprocess.run(command, capture_output=True, text=True, env=env, timeout=120)


@contextmanager
def _git_env(token: str):
    """An environment that gives git the token only through a throwaway askpass."""
    with tempfile.TemporaryDirectory(prefix="ceo-publish-") as tmp:
        helper = Path(tmp) / "askpass"
        helper.write_text(f"#!/bin/sh\nprintf '%s\\n' \"${_ASKPASS_TOKEN}\"\n")
        helper.chmod(0o700)
        env = dict(os.environ)
        env["GIT_ASKPASS"] = str(helper)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env[_ASKPASS_TOKEN] = token
        yield env
