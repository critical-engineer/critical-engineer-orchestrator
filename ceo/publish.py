"""Publish a completed plan's results for review (T16).

A completed plan is pushed as ``ceo/<change>/integration`` and opened (or
updated) as one pull request, with the plan's evidence taken only from the
ledger. The GitHub token is handed to git through a ``GIT_ASKPASS`` helper and
the environment of that one git process (C2, D4); GitHub API calls go through
``ceo.notify.open_url`` (C5). The token comes from a credential source: a fixed
bot token, or a GitHub App that creates one per publish (``ceo.github_app``).

Configuration (environment):
  CEO_PUBLISHER             "none" (default) or "github"
  CEO_GITHUB_PUSH_TOKEN     the bot token; never printed
  CEO_GITHUB_APP_CLIENT_ID  a GitHub App's client ID, instead of a bot token
  CEO_GITHUB_APP_KEY_FILE   that App's private key file (root:ceo 0640)
  CEO_WORKER_USER        the isolated worker user (C8)
  CEO_PLAN_REPO          "owner/name" of the plan repository
  CEO_PLAN_REPO_DIR      CEO's own clone of that repository
"""

import json
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from ceo.ledger import record_event
from ceo.notify import ChannelError, check_transport, open_url
from ceo.workspace import _GIT_SAFE

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_ASKPASS = """#!{python}
import os
import sys

prompt = sys.argv[1] if len(sys.argv) > 1 else ""
if "username" in prompt.lower():
    print("x-access-token")
elif "password" in prompt.lower():
    print(os.environ.get("CEO_GIT_PUSH_TOKEN", ""))
else:
    sys.exit(1)
"""


class PublishError(Exception):
    recorded = False  # True once push_branch has recorded it as a failure event
    status: int | None = None  # the HTTP status, when GitHub answered with an error


class Publisher:
    """The operations the loop needs: show a review and publish a completed plan."""

    def publish(self, conn, plan_id: int) -> str | None:
        raise NotImplementedError

    def show_for_review(self, conn, plan) -> str | None:
        raise NotImplementedError

    def redact(self, text: str) -> str:
        """``text`` without any secret this publisher holds (D5)."""
        return _without_token(text, getattr(self, "token", "") or "")


class StaticToken:
    """A credential source with one fixed bot token."""

    def __init__(self, token: str):
        self.value = token

    def token(self) -> str:
        return self.value

    def secrets(self) -> list[str]:
        return [self.value] if self.value else []


class NonePublisher(Publisher):
    """Keep results on the box, but record that publishing was skipped (D3)."""

    def show_for_review(self, conn, plan) -> None:
        return None

    def publish(self, conn, plan_id: int) -> None:
        plan = _plan(conn, plan_id)
        record_event(
            conn,
            "publish.skipped",
            plan_id=plan_id,
            detail={
                "approved_sha": plan["approved_sha"],
                "repo": plan["repo"],
                "change": plan["change"],
            },
        )
        return None


class GitHubPublisher(Publisher):
    def __init__(
        self,
        *,
        repo: str,
        path: str | Path,
        token: str = "",
        credentials=None,
        api: str = "https://api.github.com",
        timeout: float = 30,
        base: str = "main",
    ):
        if not _REPO.fullmatch(repo):
            raise PublishError(f"not a GitHub repo name: {repo!r}")
        self.repo = repo
        self.path = Path(path)
        self.token = token  # the bot token, if that is the credential
        self.credentials = credentials if credentials is not None else StaticToken(token)
        self._current = ""  # the token this publish uses (D4)
        self.api = api
        self.timeout = timeout
        self.base = base

    def publish(self, conn, plan_id: int) -> str | None:
        plan = _plan(conn, plan_id)
        if not plan["approved_sha"]:
            raise PublishError(f"plan {plan_id} is not approved")
        approved = plan["approved_sha"]
        branch = f"ceo/{plan['change']}/integration"

        done = _done_url(conn, plan_id, approved)
        if done is not None:
            return done

        try:
            self._current = self.credentials.token()  # once per publish (D4)
            commit = _local_tip(self.path, branch)
            push_branch(conn, plan_id, self.path, branch, commit, self._current,
                        approved_sha=approved)
            url = self._open_or_update(conn, plan_id, branch, ready=True)
        except PublishError as exc:
            if not exc.recorded:  # one publish.failed per failure
                record_event(
                    conn,
                    "publish.failed",
                    plan_id=plan_id,
                    detail={
                        "approved_sha": approved,
                        "branch": branch,
                        "error": self.redact(str(exc)),
                    },
                )
            raise

        record_event(
            conn,
            "publish.done",
            plan_id=plan_id,
            detail={
                "approved_sha": approved,
                "branch": branch,
                "url": url,
                "repo": self.repo,
            },
        )
        return url

    def show_for_review(self, conn, plan) -> str | None:
        plan_id = plan["id"]
        approved = plan["approved_sha"]
        if not approved:
            raise PublishError(f"plan {plan_id} is not approved")
        branch = f"ceo/{plan['change']}/integration"

        try:
            self._current = self.credentials.token()
            tip, selected, _gates = _review_state(conn, plan_id, self.path, branch)
            commit = selected[1] if selected is not None else tip
            push_branch(conn, plan_id, self.path, branch, commit, self._current,
                        approved_sha=approved, event_kind="review.failed")
            url = self._open_or_update(conn, plan_id, branch, draft=True)
        except PublishError as exc:
            if not exc.recorded:
                record_event(
                    conn,
                    "review.failed",
                    plan_id=plan_id,
                    detail={
                        "approved_sha": approved,
                        "branch": branch,
                        "error": self.redact(str(exc)),
                    },
                )
            raise
        return url

    def redact(self, text: str) -> str:
        for secret in self.credentials.secrets():
            text = _without_token(text, secret)
        return text

    def _request(self, method: str, path: str, body: dict | None = None):
        return api_request(self.api, self.timeout, method, path, body, self._current)

    def _find_pull(self, branch: str) -> dict | None:
        owner = self.repo.split("/", 1)[0]
        path = (
            f"/repos/{self.repo}/pulls?head={owner}:{branch}"
            "&state=open"
        )
        pulls = self._request("GET", path)
        if not isinstance(pulls, list):
            raise PublishError("GitHub: unexpected response listing pull requests")
        for pull in pulls:
            if not isinstance(pull, dict):
                continue
            head = pull.get("head")
            base = pull.get("base")
            head_ref = head.get("ref") if isinstance(head, dict) else None
            base_ref = base.get("ref") if isinstance(base, dict) else None
            if head_ref == branch and base_ref == self.base:
                return pull
        return None

    def _open_or_update(self, conn, plan_id: int, branch: str, *,
                        draft: bool = False, ready: bool = False) -> str:
        # Free text (a denial reason) could quote the token; it never reaches the PR.
        description = self.redact(_description(conn, plan_id, branch, self.path))
        existing = self._find_pull(branch)
        if existing is not None:
            number = existing.get("number")
            if not isinstance(number, int):
                raise PublishError("GitHub: existing pull request has no number")
            updated = self._request(
                "PATCH",
                f"/repos/{self.repo}/pulls/{number}",
                {"body": description},
            )
            pull = updated if isinstance(updated, dict) else existing
            url = pull.get("html_url") if isinstance(pull, dict) else None
            if ready and existing.get("draft") is True:
                self._mark_ready(pull.get("node_id") or existing.get("node_id"))
            return url or existing.get("html_url") or ""

        plan = _plan(conn, plan_id)
        created = self._request(
            "POST",
            f"/repos/{self.repo}/pulls",
            {
                "title": f"CEO result: {plan['change']}",
                "head": branch,
                "base": self.base,
                "body": description,
                "draft": draft,
            },
        )
        url = created.get("html_url") if isinstance(created, dict) else None
        if not isinstance(url, str) or not url:
            raise PublishError("GitHub: pull request response has no html_url")
        return url

    def _mark_ready(self, node_id) -> None:
        if not isinstance(node_id, str) or not node_id:
            raise PublishError("GitHub: draft pull request has no node_id")
        query = (
            "mutation MarkReady($pullRequestId: ID!) {"
            " markPullRequestReadyForReview(input: {pullRequestId: $pullRequestId})"
            " { pullRequest { id } } }"
        )
        self._request("POST", "/graphql",
                      {"query": query, "variables": {"pullRequestId": node_id}})


def api_request(api: str, timeout: float, method: str, path: str,
                body: dict | None, bearer: str):
    """One GitHub API call, HTTPS and no redirects (C5); errors as PublishError."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "critical-engineer-orchestrator",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    url = api.rstrip("/") + path
    check_transport(url, "GitHub API")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        raw = open_url(request, timeout)
    except urllib.error.HTTPError as exc:
        error = PublishError(f"GitHub {method} {path}: HTTP {exc.code}")
        error.status = exc.code
        raise error from None
    except ChannelError as exc:
        raise PublishError(f"GitHub {method} {path}: {exc}") from None
    try:
        return json.loads(raw) if raw else None
    except ValueError as exc:
        raise PublishError(f"GitHub {method} {path}: response is not JSON") from exc


def _worker_can_read(info: os.stat_result, worker_uid: int, worker_groups: list[int]) -> bool:
    """Whether a user with this UID and these groups can read a file with ``info``."""
    mode = info.st_mode
    if info.st_uid == worker_uid:
        return bool(mode & 0o400)
    if info.st_gid in worker_groups:
        return bool(mode & 0o040)
    return bool(mode & 0o004)


def _check_key_file(path: str, worker: pwd.struct_passwd) -> None:
    """C4: a regular file that nobody but its owner and group can use, and the
    worker is neither."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise PublishError(f"CEO_GITHUB_APP_KEY_FILE {path!r} doesn't exist") from None
    if stat.S_ISLNK(info.st_mode):
        raise PublishError(f"CEO_GITHUB_APP_KEY_FILE {path!r} is a symbolic link")
    if not stat.S_ISREG(info.st_mode):
        raise PublishError(f"CEO_GITHUB_APP_KEY_FILE {path!r} isn't a regular file")
    if info.st_mode & 0o007:
        raise PublishError(
            f"CEO_GITHUB_APP_KEY_FILE {path!r} can be used by others; make it root:ceo 0640"
        )
    if not os.access(path, os.R_OK):
        raise PublishError(f"CEO can't read CEO_GITHUB_APP_KEY_FILE {path!r}")
    if _worker_can_read(info, worker.pw_uid, os.getgrouplist(worker.pw_name, worker.pw_gid)):
        raise PublishError(
            f"the worker {worker.pw_name!r} can read CEO_GITHUB_APP_KEY_FILE {path!r} "
            "through its owner or group; make it root:ceo 0640 and keep the worker out of 'ceo'"
        )


def publisher_from_env(env: dict[str, str] | None = None) -> Publisher:
    env = os.environ if env is None else env
    kind = env.get("CEO_PUBLISHER") or "none"
    if kind not in ("none", "github"):
        raise PublishError(f"unknown CEO_PUBLISHER {kind!r} (expected none or github)")

    token = env.get("CEO_GITHUB_PUSH_TOKEN", "")
    client_id = env.get("CEO_GITHUB_APP_CLIENT_ID", "")
    key_file = env.get("CEO_GITHUB_APP_KEY_FILE", "")
    worker = env.get("CEO_WORKER_USER", "")

    # C8, C4: a token, App settings, or the GitHub publisher require workers in
    # another UID.
    if token or client_id or key_file or kind == "github":
        if not worker:
            raise PublishError(
                "a GitHub token, GitHub App settings or CEO_PUBLISHER=github require "
                "CEO_WORKER_USER to run as a different UID"
            )
        try:
            worker_entry = pwd.getpwnam(worker)
        except KeyError as exc:
            raise PublishError(f"CEO_WORKER_USER {worker!r} does not exist") from exc
        worker_uid = worker_entry.pw_uid
        if worker_uid == os.getuid():
            raise PublishError(
                f"CEO_WORKER_USER {worker!r} has CEO's UID; workers must run as "
                "a different UID"
            )

    if key_file:
        _check_key_file(key_file, worker_entry)  # set above: a key file requires a worker

    if kind == "none":
        return NonePublisher()

    # C2: exactly one complete kind of credential.
    if token and (client_id or key_file):
        raise PublishError(
            "both CEO_GITHUB_PUSH_TOKEN and GitHub App settings are set; use one"
        )
    if (client_id or key_file) and not (client_id and key_file):
        raise PublishError(
            "a GitHub App needs both CEO_GITHUB_APP_CLIENT_ID and CEO_GITHUB_APP_KEY_FILE"
        )
    if not token and not client_id:
        raise PublishError(
            "CEO_PUBLISHER=github requires CEO_GITHUB_PUSH_TOKEN or a GitHub App"
        )

    repo = env.get("CEO_PLAN_REPO", "")
    path = env.get("CEO_PLAN_REPO_DIR", "")
    if not repo or not path:
        raise PublishError("CEO_PLAN_REPO and CEO_PLAN_REPO_DIR are required for github")
    if not client_id:
        return GitHubPublisher(repo=repo, path=Path(path).expanduser(), token=token)
    if not _REPO.fullmatch(repo):
        raise PublishError(f"not a GitHub repo name: {repo!r}")
    from ceo.github_app import GitHubApp  # it imports this module

    return GitHubPublisher(
        repo=repo,
        path=Path(path).expanduser(),
        credentials=GitHubApp(client_id=client_id, key_file=key_file, repo=repo),
    )


def _plan(conn, plan_id: int):
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise PublishError(f"no plan {plan_id}")
    return plan


def _done_url(conn, plan_id: int, approved: str) -> str | None:
    rows = conn.execute(
        "SELECT detail FROM events WHERE plan_id = ? AND kind = 'publish.done' ORDER BY id",
        (plan_id,),
    )
    for row in rows:
        detail = _detail(row)
        if detail.get("approved_sha") == approved:
            url = detail.get("url")
            return url if isinstance(url, str) else ""
    return None


def _detail(row) -> dict:
    try:
        detail = json.loads(row["detail"] or "{}")
    except (TypeError, ValueError):
        return {}
    return detail if isinstance(detail, dict) else {}


def _recorded_commits(conn, plan_id: int, kind: str, branch: str) -> set[str]:
    commits = set()
    for row in conn.execute(
        "SELECT detail FROM events WHERE plan_id = ? AND kind = ?", (plan_id, kind)
    ):
        detail = _detail(row)
        if detail.get("branch") == branch and isinstance(detail.get("commit"), str):
            commits.add(detail["commit"])
    return commits


def _local_tip(path: Path, branch: str) -> str:
    result = subprocess.run(
        ["git", *_GIT_SAFE, "-C", str(path), "rev-parse", "--verify", "--quiet",
         f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise PublishError(f"local branch {branch!r} does not exist")
    return result.stdout.strip()


@contextmanager
def _askpass_env(token: str):
    with tempfile.TemporaryDirectory(prefix="ceo-publish-") as tmp:
        helper = Path(tmp) / "askpass"
        helper.write_text(_ASKPASS.format(python=sys.executable), encoding="utf-8")
        helper.chmod(0o700)
        env = os.environ.copy()
        env["CEO_GIT_PUSH_TOKEN"] = token
        env["GIT_ASKPASS"] = str(helper)
        env["GIT_TERMINAL_PROMPT"] = "0"
        yield env


def _git(path: Path, args: list[str], token: str) -> subprocess.CompletedProcess:
    with _askpass_env(token) as env:
        try:
            return subprocess.run(
                ["git", "-c", "credential.helper=", *_GIT_SAFE, "-C", str(path), *args],
                capture_output=True,
                text=True,
                timeout=300,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PublishError(f"git {args[0]} failed: {exc}") from exc


def _remote_tip(path: Path, branch: str, token: str) -> str | None:
    result = _git(path, ["ls-remote", "origin", f"refs/heads/{branch}"], token)
    if result.returncode != 0:
        raise PublishError(
            f"git ls-remote failed: {_without_token(result.stderr.strip(), token)}"
        )
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.strip() == f"refs/heads/{branch}" and sha.strip():
            return sha.strip()
    return None


def push_branch(conn, plan_id: int, path: str | Path, branch: str, commit: str, token: str,
                *, approved_sha: str | None = None,
                event_kind: str = "publish.failed") -> str:
    """Push ``commit`` as ``branch`` with the token's lease, or adopt CEO's own tip.

    A refusal is recorded here, with ``approved_sha`` when given, so the one
    ``publish.failed`` it leaves says which plan version it was for.
    """
    path = Path(path)
    version = {"approved_sha": approved_sha} if approved_sha else {}
    if not branch.startswith("ceo/"):
        record_event(
            conn,
            event_kind,
            plan_id=plan_id,
            detail={
                **version,
                "branch": branch,
                "error": "only branches under ceo/ are pushed",
            },
        )
        raise _recorded(PublishError(f"refusing to push {branch!r}: only branches under ceo/ are published"))

    remote = _remote_tip(path, branch, token)
    pushed = _recorded_commits(conn, plan_id, "publish.pushed", branch)
    intents = _recorded_commits(conn, plan_id, "publish.intent", branch)
    known = pushed | intents

    if remote is None:
        # D5: a missing remote branch is "must not exist", even if CEO pushed it
        # before and it was deleted after merge.
        lease = ""
    elif remote == commit:
        record_event(
            conn,
            "publish.pushed",
            plan_id=plan_id,
            detail={"branch": branch, "commit": commit, "adopted": True},
        )
        return commit
    elif remote in known:
        if remote not in pushed:
            # F9: the remote matches an intent CEO recorded but never followed
            # with publish.pushed. It is CEO's own earlier push; adopt it and
            # use it as the lease target even if the plan was re-approved.
            record_event(
                conn,
                "publish.pushed",
                plan_id=plan_id,
                detail={"branch": branch, "commit": remote, "adopted": True},
            )
        lease = remote
    else:
        record_event(
            conn,
            event_kind,
            plan_id=plan_id,
            detail={
                **version,
                "branch": branch,
                "commit": commit,
                "remote": remote,
                "error": "remote branch has a commit CEO did not push; refusing to "
                "overwrite or adopt it",
            },
        )
        raise _recorded(PublishError(
            f"remote branch {branch!r} is at {remote}, which CEO never pushed"
        ))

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
            "--no-follow-tags",  # only the branch, even if push.followTags is set
            f"--force-with-lease=refs/heads/{branch}:{lease}",
            "origin",
            f"{commit}:refs/heads/{branch}",
        ],
        token,
    )
    if result.returncode != 0:
        raise PublishError(
            f"git push {branch} failed: {_without_token(result.stderr.strip(), token)}"
        )
    record_event(
        conn,
        "publish.pushed",
        plan_id=plan_id,
        detail={"branch": branch, "commit": commit},
    )
    return commit


def _gate_payload(gate) -> dict:
    try:
        payload = json.loads(gate["payload"] or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _open_review_gates(conn, plan_id: int, approved_sha: str) -> list[tuple]:
    rows = conn.execute(
        "SELECT * FROM gates WHERE plan_id = ? AND status = 'open'"
        " AND kind IN ('high_radius', 'unsanctioned_assumption') ORDER BY id",
        (plan_id,),
    ).fetchall()
    gates = []
    for gate in rows:
        payload = _gate_payload(gate)
        commit = payload.get("commit")
        if not isinstance(commit, str) or not commit:
            continue
        if payload.get("approved_sha") != approved_sha:
            continue
        gates.append((gate, commit))
    return gates


def _descends(path: Path, ancestor: str, commit: str) -> bool:
    result = subprocess.run(
        ["git", *_GIT_SAFE, "-C", str(path), "merge-base", "--is-ancestor",
         ancestor, commit],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode == 0


def _review_state(conn, plan_id: int, path: Path, branch: str):
    plan = _plan(conn, plan_id)
    tip = _local_tip(path, branch)
    gates = [
        (gate, commit, _descends(path, tip, commit))
        for gate, commit in _open_review_gates(conn, plan_id, plan["approved_sha"])
    ]
    selected = next(((gate, commit) for gate, commit, descends in gates if descends), None)
    return tip, selected, gates


def review_snapshot(conn, plan_id: int, path: str | Path, branch: str) -> dict:
    """What the review pull request should show now, and what it last showed.

    ``open`` and ``decided`` are the plan's review gate IDs for this approved
    version, so a caller can tell whether another update is needed without
    asking GitHub.
    """
    plan = _plan(conn, plan_id)
    approved = plan["approved_sha"]
    path = Path(path)
    try:
        tip = _local_tip(path, branch)
    except PublishError:
        tip = None
    open_gates = _open_review_gates(conn, plan_id, approved)
    decided = [
        gate["id"]
        for gate in conn.execute(
            "SELECT * FROM gates WHERE plan_id = ? AND status <> 'open'"
            " AND kind IN ('high_radius', 'unsanctioned_assumption') ORDER BY id",
            (plan_id,),
        )
        if _gate_payload(gate).get("approved_sha") == approved
    ]
    gates = [
        (gate, commit, tip is not None and _descends(path, tip, commit))
        for gate, commit in open_gates
    ]
    selected = next(((gate, commit) for gate, commit, descends in gates if descends), None)
    return {
        "plan_id": plan_id,
        "approved_sha": approved,
        "tip": tip,
        "open": [gate["id"] for gate, _commit in open_gates],
        "decided": decided,
        "gates": gates,
        "selected": selected,
    }


def record_review_shown(conn, snapshot: dict, url: str | None) -> None:
    """Record exactly what a successful review update showed (D4, D5)."""
    record_event(
        conn,
        "review.shown",
        plan_id=snapshot["plan_id"],
        detail={
            "approved_sha": snapshot["approved_sha"],
            "tip": snapshot["tip"],
            "open": snapshot["open"],
            "decided": snapshot["decided"],
            "url": url,
        },
    )


def _description(conn, plan_id: int, branch: str, path: Path | None = None) -> str:
    plan = _plan(conn, plan_id)
    lines = [
        f"## CEO result: {plan['change']}",
        "",
        f"Approved commit: `{plan['approved_sha']}`",
        f"Integration branch: `{branch}`",
        "",
        "### Tasks",
        "",
    ]

    tasks = sorted(
        conn.execute(
            "SELECT id FROM tasks WHERE plan_id = ? AND tombstoned = 0", (plan_id,)
        ).fetchall(),
        key=lambda task: _task_order(task["id"]),
    )
    for task in tasks:
        run = conn.execute(
            "SELECT * FROM runs WHERE plan_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1",
            (plan_id, task["id"]),
        ).fetchone()
        if run is None:
            lines.append(f"- **{task['id']}** — no run recorded")
            continue
        lines.append(
            f"- **{task['id']}** — commit `{run['commit_sha']}`; "
            f"check `{run['check_command']}` exit {run['check_exit']}; "
            f"model `{run['model']}`; cost {run['cost_usd']}"
        )

    lines.extend(["", "### Review", ""])
    review_gates = []
    selected = None
    if path is not None:
        try:
            _tip, selected, review_gates = _review_state(conn, plan_id, path, branch)
        except PublishError:
            review_gates = []
    if selected is not None:
        gate, commit = selected
        task = f" task {gate['task_id']}" if gate["task_id"] else ""
        lines.append(
            f"- Under review: commit `{commit}` — gate **{gate['kind']}**{task}"
        )
        for gate, commit, descends in review_gates:
            if gate["id"] == selected[0]["id"] or not descends:
                continue
            task = f" task {gate['task_id']}" if gate["task_id"] else ""
            lines.append(
                f"- Waiting to be shown: commit `{commit}` — gate **{gate['kind']}**{task}; "
                "it appears once the gate above is decided"
            )
    for gate, commit, descends in review_gates:
        if descends:
            continue
        task = f" task {gate['task_id']}" if gate["task_id"] else ""
        lines.append(
            f"- Built on older work: commit `{commit}` — gate **{gate['kind']}**{task}; "
            "approving it runs the task again"
        )
    if not review_gates:
        lines.append("- No commit under review.")

    lines.extend(["", "### Gates", ""])
    gates = conn.execute(
        "SELECT * FROM gates WHERE plan_id = ? ORDER BY id", (plan_id,)
    ).fetchall()
    for gate in gates:
        task = f" task {gate['task_id']}" if gate["task_id"] else ""
        line = (
            f"- **{gate['kind']}**{task} — {gate['status']} "
            f"by `{gate['decided_identity']}` via `{gate['decided_route']}`"
        )
        if gate["status"] == "denied" and gate["reason"]:
            line += f": {gate['reason']}"
        lines.append(line)

    return "\n".join(lines) + "\n"


def _task_order(task_id: str) -> tuple:
    """Sort "2.1" before "10.1": numeric parts compare as numbers."""
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in task_id.split("."))


def _recorded(exc: PublishError) -> PublishError:
    exc.recorded = True
    return exc


def _without_token(text: str, token: str) -> str:
    return text.replace(token, "[redacted]") if token else text
