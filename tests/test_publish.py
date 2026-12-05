"""Publishing a completed plan for review (T16).

These tests describe ``ceo.publish`` before it exists. They use a local bare git
repository as the remote and ``tests/fake_http.py`` as GitHub's API, so no test
touches the network.
"""

import importlib
import json
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fake_http import FakeHttpApi

from ceo.gates import Engineer, decide_gate, open_gate
from ceo.ledger import open_ledger, record_event

REPO = "critical-engineer/plans"
CHANGE = "demo"
TOKEN = "ghp_publish_secret_do_not_leak"
ME = "@me:x"
ENGINEER = Engineer(chat=frozenset({ME}), github=frozenset({"driessamyn"}))
GIT = shutil.which("git")
PR_URL = f"https://github.com/{REPO}/pull/5"
EXISTING_PR_URL = f"https://github.com/{REPO}/pull/7"

DEFAULT_TASKS = [
    ("1.1", "pytest -q", 0, "opencode/model-a", 1.25),
    ("1.2", "ruff check .", 0, "opencode/model-b", 2.5),
]


def git(cwd, *args):
    """A git query for test setup/verification; deliberately not recorded."""
    return subprocess.run(
        [GIT, "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class Repos:
    """A bare 'GitHub' origin, the engineer's clone, and CEO's clone."""

    def __init__(self, tmp: Path):
        self.origin = tmp / "origin.git"
        self.work = tmp / "work"
        self.ceo = tmp / "ceo"
        subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run([GIT, "clone", "-q", str(self.origin), str(self.work)],
                       check=True, capture_output=True)
        self._configure(self.work)
        git(self.work, "checkout", "-q", "-b", "main")
        self.base = self.commit({"README.md": "plans\n"}, "init")
        subprocess.run([GIT, "clone", "-q", str(self.origin), str(self.ceo)],
                       check=True, capture_output=True)
        self._configure(self.ceo)

    @staticmethod
    def _configure(path: Path) -> None:
        for key, value in (
            ("user.name", "Engineer"),
            ("user.email", "e@example.com"),
            ("commit.gpgsign", "false"),
        ):
            git(path, "config", key, value)

    def commit(self, files: dict, message: str, branch: str = "main") -> str:
        if self._current_branch(self.work) != branch:
            git(self.work, "checkout", "-q", branch)
        self._write(self.work, files)
        git(self.work, "add", "--all")
        git(self.work, "commit", "-q", "-m", message)
        git(self.work, "push", "-q", "origin", branch)
        return git(self.work, "rev-parse", "HEAD")

    def ceo_commit(self, files: dict, message: str, branch: str, base: str | None = None) -> str:
        if base is not None:
            git(self.ceo, "checkout", "-q", "-B", branch, base)
        elif self._current_branch(self.ceo) != branch:
            git(self.ceo, "checkout", "-q", branch)
        self._write(self.ceo, files)
        git(self.ceo, "add", "--all")
        git(self.ceo, "commit", "-q", "-m", message)
        return git(self.ceo, "rev-parse", "HEAD")

    @staticmethod
    def _current_branch(repo: Path) -> str:
        result = subprocess.run(
            [GIT, "-C", str(repo), "symbolic-ref", "--short", "HEAD"],
            capture_output=True, text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    @staticmethod
    def _write(repo: Path, files: dict) -> None:
        for name, text in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def push_ref(self, source: str, destination: str) -> None:
        git(self.ceo, "push", "-q", "origin", f"{source}:{destination}")

    def remote_tip(self, branch: str) -> str | None:
        result = subprocess.run(
            [GIT, "-C", str(self.origin), "rev-parse", "--verify", "--quiet",
             f"refs/heads/{branch}"],
            capture_output=True, text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else None


class Recorder:
    """Put a ``git`` shim first on PATH and record the argv of every call."""

    def __init__(self, tmp: Path, monkeypatch):
        self.log = tmp / "git-calls.jsonl"
        self.log.write_text("")
        bindir = tmp / "bin"
        bindir.mkdir()
        shim = bindir / "git"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(self.log)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"os.execv({GIT!r}, [{GIT!r}, *sys.argv[1:]])\n"
        )
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")

    def clear(self) -> None:
        self.log.write_text("")

    def calls(self) -> list[list[str]]:
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


def insert_plan(conn, approved_sha: str, *, change: str = CHANGE, repo: str = REPO) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO plans (repo, change, approved_sha) VALUES (?, ?, ?)",
            (repo, change, approved_sha),
        )
    return cur.lastrowid


def add_completed_task(
    conn,
    plan_id: int,
    task_id: str,
    commit: str,
    *,
    check: str = "pytest -q",
    exit_code: int = 0,
    model: str = "opencode/model-a",
    cost: float = 1.25,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO tasks (plan_id, id, status, attempts) VALUES (?, ?, 'completed', 1)",
            (plan_id, task_id),
        )
        conn.execute(
            "INSERT INTO runs (plan_id, task_id, worker, commit_sha, check_exit,"
            " cost_usd, model, check_command) VALUES (?, ?, 'opencode', ?, ?, ?, ?, ?)",
            (plan_id, task_id, commit, exit_code, cost, model, check),
        )


def make_plan(world, tasks=DEFAULT_TASKS) -> tuple[int, dict[str, str]]:
    """Create an approved plan, its integration branch, tasks and runs."""
    repos, conn = world["repos"], world["conn"]
    plan_id = insert_plan(conn, repos.base)
    integration = f"ceo/{CHANGE}/integration"
    repos.ceo_commit({"base.txt": "approved base\n"}, "approved base", integration, base=repos.base)
    commits = {}
    for task_id, check, exit_code, model, cost in tasks:
        commit = repos.ceo_commit(
            {f"{task_id}.txt": f"{task_id}\n"}, f"task {task_id}", integration
        )
        commits[task_id] = commit
        add_completed_task(
            conn, plan_id, task_id, commit,
            check=check, exit_code=exit_code, model=model, cost=cost,
        )
        git(repos.ceo, "branch", "-f", f"ceo/{CHANGE}/{task_id}", commit)
    git(repos.ceo, "checkout", "-q", "main")
    world.update(plan_id=plan_id, commits=commits, integration=integration)
    return plan_id, commits


def publisher(world):
    module = world["publish"]
    return module.GitHubPublisher(
        repo=REPO,
        path=world["repos"].ceo,
        token=TOKEN,
        api=world["api"].url,
        timeout=5,
    )


def event_rows(conn):
    return [
        (row["kind"], json.loads(row["detail"]) if row["detail"] else None)
        for row in conn.execute("SELECT kind, detail FROM events ORDER BY id")
    ]


def event_details(conn, kind: str):
    return [detail for name, detail in event_rows(conn) if name == kind]


def push_calls(calls):
    return [call for call in calls if "push" in call]


def pr_request(api):
    for method, path, _headers, body in api.requests:
        if method in ("POST", "PATCH") and "/pulls" in path and isinstance(body, dict):
            return body
    raise AssertionError("no pull request create/update request was made")


def pr_body(api) -> str:
    body = pr_request(api)
    assert "body" in body
    return body["body"]


def same_uid_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def other_uid_user() -> str:
    me = os.getuid()
    for name in ("root", "nobody", "ceo"):
        try:
            if pwd.getpwnam(name).pw_uid != me:
                return name
        except KeyError:
            pass
    for entry in pwd.getpwall():
        if entry.pw_uid != me:
            return entry.pw_name
    pytest.skip("no second local user to test worker isolation")


@pytest.fixture
def world(tmp_path, monkeypatch):
    repos = Repos(tmp_path)
    api = FakeHttpApi()
    api.routes = {
        ("GET", f"/repos/{REPO}/pulls"): (200, []),
        ("POST", f"/repos/{REPO}/pulls"): (
            201,
            {"number": 5, "html_url": PR_URL, "head": {"ref": f"ceo/{CHANGE}/integration"},
             "base": {"ref": "main"}},
        ),
    }
    conn = open_ledger(tmp_path / "ledger.db")
    recorder = Recorder(tmp_path, monkeypatch)
    # Import after the shim is on PATH, so even a module-level git lookup sees it.
    publish = importlib.import_module("ceo.publish")
    yield {
        "repos": repos,
        "api": api,
        "conn": conn,
        "recorder": recorder,
        "publish": publish,
    }
    api.close()
    conn.close()


# -- configuration and worker isolation (C8, D1) ---------------------------


def test_none_publisher_starts_without_token_or_worker_user(world):
    module = world["publish"]
    assert isinstance(
        module.publisher_from_env({"CEO_PUBLISHER": "none", "CEO_WORKER_USER": ""}),
        module.NonePublisher,
    )
    assert isinstance(module.publisher_from_env({}), module.NonePublisher)


def test_token_without_a_worker_user_is_refused(world):
    module = world["publish"]
    with pytest.raises(module.PublishError, match="worker|isolat|UID|different"):
        module.publisher_from_env({
            "CEO_PUBLISHER": "none",
            "CEO_GITHUB_PUSH_TOKEN": TOKEN,
            "CEO_WORKER_USER": "",
        })


def test_token_with_a_worker_sharing_ceos_uid_is_refused(world):
    module = world["publish"]
    with pytest.raises(module.PublishError, match="worker|isolat|UID|different"):
        module.publisher_from_env({
            "CEO_PUBLISHER": "none",
            "CEO_GITHUB_PUSH_TOKEN": TOKEN,
            "CEO_WORKER_USER": same_uid_user(),
        })


def test_github_publisher_without_a_worker_user_is_refused(world):
    module = world["publish"]
    with pytest.raises(module.PublishError, match="worker|isolat|UID|different"):
        module.publisher_from_env({
            "CEO_PUBLISHER": "github",
            "CEO_WORKER_USER": "",
            "CEO_PLAN_REPO": REPO,
            "CEO_PLAN_REPO_DIR": str(world["repos"].ceo),
        })


def test_none_publisher_without_a_token_may_share_ceos_uid(world):
    module = world["publish"]
    assert isinstance(
        module.publisher_from_env({
            "CEO_PUBLISHER": "none",
            "CEO_WORKER_USER": same_uid_user(),
        }),
        module.NonePublisher,
    )


def test_github_publisher_starts_with_an_isolated_worker(world):
    module = world["publish"]
    selected = module.publisher_from_env({
        "CEO_PUBLISHER": "github",
        "CEO_GITHUB_PUSH_TOKEN": TOKEN,
        "CEO_WORKER_USER": other_uid_user(),
        "CEO_PLAN_REPO": REPO,
        "CEO_PLAN_REPO_DIR": str(world["repos"].ceo),
    })
    assert isinstance(selected, module.GitHubPublisher)


def test_unknown_publisher_is_refused(world):
    module = world["publish"]
    with pytest.raises(module.PublishError, match="unknown"):
        module.publisher_from_env({"CEO_PUBLISHER": "gitlab"})


# -- pushing and opening the pull request ----------------------------------


def test_plan_completed_pushes_only_the_integration_branch_and_opens_a_pr(world):
    plan_id, commits = make_plan(world)
    recorder = world["recorder"]
    recorder.clear()
    url = publisher(world).publish(world["conn"], plan_id)
    assert url == PR_URL

    pushes = push_calls(recorder.calls())
    assert pushes
    for call in pushes:
        assert any(world["integration"] in arg for arg in call)
        for task_id in commits:
            assert not any(f"ceo/{CHANGE}/{task_id}" in arg for arg in call)
    assert world["repos"].remote_tip(world["integration"]) == commits["1.2"]

    request = pr_request(world["api"])
    assert world["integration"] in request["head"]
    assert request["base"] == "main"
    done = event_details(world["conn"], "publish.done")
    assert done and PR_URL in json.dumps(done[-1])
    assert world["repos"].base in json.dumps(done[-1])


def test_a_plan_is_published_once_per_approved_commit(world):
    plan_id, _ = make_plan(world)
    pub = publisher(world)
    pub.publish(world["conn"], plan_id)
    calls, requests = len(world["recorder"].calls()), len(world["api"].requests)

    world["recorder"].clear()
    pub.publish(world["conn"], plan_id)
    assert world["recorder"].calls() == []
    assert len(world["api"].requests) == requests
    assert calls > 0
    assert len(event_details(world["conn"], "publish.done")) == 1


@pytest.mark.parametrize("branch", ["main", "refs/heads/main", "feature/x", "CEO/demo"])
def test_a_push_outside_ceo_is_refused_before_git_runs(world, branch):
    plan_id, _ = make_plan(world)
    module, recorder = world["publish"], world["recorder"]
    recorder.clear()
    with pytest.raises(module.PublishError):
        module.push_branch(
            world["conn"], plan_id, world["repos"].ceo, branch,
            world["repos"].base, TOKEN,
        )
    assert recorder.calls() == []
    refusals = [
        detail for kind, detail in event_rows(world["conn"])
        if kind.startswith("publish.") and detail and branch in json.dumps(detail)
    ]
    assert refusals


def test_the_token_never_reaches_argv_remote_config_ledger_or_errors(world):
    plan_id, _ = make_plan(world)
    recorder = world["recorder"]
    recorder.clear()
    publisher(world).publish(world["conn"], plan_id)
    calls = recorder.calls()
    assert calls
    assert all(TOKEN not in " ".join(call) for call in calls)

    repos = world["repos"]
    assert TOKEN not in git(repos.ceo, "config", "--list")
    assert TOKEN not in git(repos.ceo, "remote", "get-url", "origin")
    for kind, detail in event_rows(world["conn"]):
        assert TOKEN not in (kind or "")
        assert TOKEN not in (detail or {}).__repr__()


def test_an_api_failure_is_recorded_without_the_token(world):
    plan_id, commits = make_plan(world)
    world["api"].routes[("POST", f"/repos/{REPO}/pulls")] = (500, {"message": "boom"})
    with pytest.raises(world["publish"].PublishError) as excinfo:
        publisher(world).publish(world["conn"], plan_id)
    assert TOKEN not in str(excinfo.value)
    failed = event_details(world["conn"], "publish.failed")
    assert failed and TOKEN not in json.dumps(failed)
    assert world["repos"].remote_tip(world["integration"]) == commits["1.2"]


def test_the_pr_description_lists_every_task_and_every_gate(world):
    plan_id, commits = make_plan(world)
    conn = world["conn"]
    open_gate(conn, plan_id, "plan_approval",
              {"repo": REPO, "change": CHANGE, "tree": "t"})
    plan_gate = conn.execute(
        "SELECT id FROM gates WHERE plan_id = ? AND kind = 'plan_approval'", (plan_id,)
    ).fetchone()[0]
    decide_gate(conn, plan_gate, "approved", route="github",
                identity="driessamyn", engineer=ENGINEER)

    open_gate(conn, plan_id, "high_radius",
              {"task": "1.2", "commit": commits["1.2"]}, task_id="1.2")
    task_gate = conn.execute(
        "SELECT id FROM gates WHERE plan_id = ? AND kind = 'high_radius'", (plan_id,)
    ).fetchone()[0]
    decide_gate(conn, task_gate, "approved", route="chat",
                identity=ME, engineer=ENGINEER)

    publisher(world).publish(conn, plan_id)
    body = pr_body(world["api"])

    assert world["repos"].base in body
    for task_id, check, exit_code, model, cost in DEFAULT_TASKS:
        assert commits[task_id] in body
        assert check in body
        assert str(exit_code) in body
        assert model in body
        assert str(cost) in body
    assert "plan_approval" in body
    assert "driessamyn" in body
    assert "github" in body
    assert "high_radius" in body
    assert ME in body
    assert "chat" in body


def test_an_existing_pull_request_is_updated_not_duplicated(world):
    plan_id, commits = make_plan(world)
    existing = {
        "number": 7,
        "html_url": EXISTING_PR_URL,
        "head": {"ref": world["integration"]},
        "base": {"ref": "main"},
    }
    world["api"].routes = {
        ("GET", f"/repos/{REPO}/pulls/7"): (200, existing),
        ("GET", f"/repos/{REPO}/pulls"): (200, [existing]),
        ("PATCH", f"/repos/{REPO}/pulls/7"): (200, existing),
        ("POST", f"/repos/{REPO}/pulls"): (201, {"number": 8, "html_url": PR_URL}),
    }
    url = publisher(world).publish(world["conn"], plan_id)
    assert url == EXISTING_PR_URL
    assert not any(
        method == "POST" and "/pulls" in path
        for method, path, _headers, _body in world["api"].requests
    )
    patches = [
        body for method, path, _headers, body in world["api"].requests
        if method == "PATCH" and "/pulls/7" in path
    ]
    assert len(patches) == 1
    assert commits["1.2"] in patches[0]["body"]


# -- retries and leases (D5, F8, F9) ---------------------------------------


def test_a_retry_after_the_push_succeeded_but_the_pr_failed_does_not_repush(world):
    plan_id, commits = make_plan(world)
    record_event(world["conn"], "plan.completed", plan_id=plan_id,
                 detail={"sha": world["repos"].base})
    world["api"].routes[("POST", f"/repos/{REPO}/pulls")] = (500, {"message": "boom"})
    pub = publisher(world)
    with pytest.raises(world["publish"].PublishError):
        pub.publish(world["conn"], plan_id)

    pushed = event_details(world["conn"], "publish.pushed")
    assert any(commits["1.2"] in json.dumps(detail) for detail in pushed)
    assert world["repos"].remote_tip(world["integration"]) == commits["1.2"]

    world["api"].routes[("POST", f"/repos/{REPO}/pulls")] = (
        201,
        {"number": 5, "html_url": PR_URL, "head": {"ref": world["integration"]},
         "base": {"ref": "main"}},
    )
    world["recorder"].clear()
    assert pub.publish(world["conn"], plan_id) == PR_URL
    assert push_calls(world["recorder"].calls()) == []
    assert event_details(world["conn"], "publish.done")


def test_a_push_that_succeeded_before_ceo_recorded_it_is_adopted(world):
    plan_id, commits = make_plan(world)
    repos = world["repos"]
    repos.push_ref(commits["1.2"], f"refs/heads/{world['integration']}")
    world["recorder"].clear()

    assert publisher(world).publish(world["conn"], plan_id) == PR_URL
    assert push_calls(world["recorder"].calls()) == []
    assert repos.remote_tip(world["integration"]) == commits["1.2"]
    pushed = event_details(world["conn"], "publish.pushed")
    assert any(commits["1.2"] in json.dumps(detail) for detail in pushed)
    assert event_details(world["conn"], "publish.failed") == []


def test_a_reapproved_plan_uses_an_unrecorded_intent_as_its_lease_target(world):
    repos, conn = world["repos"], world["conn"]
    integration = f"ceo/{CHANGE}/integration"
    plan_id = insert_plan(conn, repos.base)
    old = repos.ceo_commit({"old.txt": "old\n"}, "old push", integration, base=repos.base)
    repos.push_ref(old, f"refs/heads/{integration}")
    record_event(conn, "publish.intent", plan_id=plan_id,
                 detail={"branch": integration, "commit": old})

    new_base = repos.ceo_commit({"plan.txt": "v2\n"}, "reapproved plan", "main")
    with conn:
        conn.execute("UPDATE plans SET approved_sha = ? WHERE id = ?", (new_base, plan_id))
    new = repos.ceo_commit({"new.txt": "new\n"}, "new task", integration, base=new_base)
    add_completed_task(conn, plan_id, "1.1", new, check="pytest -q",
                       exit_code=0, model="opencode/model-a", cost=1.25)
    git(repos.ceo, "checkout", "-q", "main")

    world["recorder"].clear()
    assert publisher(world).publish(conn, plan_id) == PR_URL
    assert repos.remote_tip(integration) == new

    pushes = push_calls(world["recorder"].calls())
    assert pushes
    assert any(old in arg for call in pushes for arg in call)
    assert any("force-with-lease" in arg for call in pushes for arg in call)

    pushed = event_details(conn, "publish.pushed")
    assert any(old in json.dumps(detail) for detail in pushed)
    assert any(new in json.dumps(detail) for detail in pushed)
    done = event_details(conn, "publish.done")
    assert any(new_base in json.dumps(detail) for detail in done)


def test_an_unknown_remote_commit_is_not_pushed_or_adopted(world):
    plan_id, commits = make_plan(world)
    repos = world["repos"]
    unknown = repos.ceo_commit({"other.txt": "someone else\n"}, "someone else",
                               "other-branch", base=repos.base)
    repos.push_ref(unknown, f"refs/heads/{world['integration']}")
    world["recorder"].clear()

    with pytest.raises(world["publish"].PublishError):
        publisher(world).publish(world["conn"], plan_id)
    assert push_calls(world["recorder"].calls()) == []
    assert repos.remote_tip(world["integration"]) == unknown
    assert event_details(world["conn"], "publish.failed")
    assert not any(
        commits["1.2"] in json.dumps(detail)
        for detail in event_details(world["conn"], "publish.pushed")
    )


def test_the_none_publisher_records_skipped_and_a_later_github_publisher_publishes(world):
    plan_id, _ = make_plan(world)
    module, conn = world["publish"], world["conn"]
    none = module.publisher_from_env({"CEO_PUBLISHER": "none", "CEO_WORKER_USER": ""})
    assert none.publish(conn, plan_id) is None
    skipped = event_details(conn, "publish.skipped")
    assert skipped and world["repos"].base in json.dumps(skipped)
    assert push_calls(world["recorder"].calls()) == []

    world["recorder"].clear()
    assert publisher(world).publish(conn, plan_id) == PR_URL
    assert push_calls(world["recorder"].calls())
    assert event_details(conn, "publish.done")


# -- follow-ups from the review of publish-results ---------------------------


def test_a_refused_push_records_one_failure(world):
    plan_id, _ = make_plan(world)
    repos = world["repos"]
    unknown = repos.ceo_commit({"other.txt": "someone else\n"}, "someone else",
                               "other-branch", base=repos.base)
    repos.push_ref(unknown, f"refs/heads/{world['integration']}")
    with pytest.raises(world["publish"].PublishError):
        publisher(world).publish(world["conn"], plan_id)
    failed = event_details(world["conn"], "publish.failed")
    assert len(failed) == 1
    assert failed[0]["approved_sha"] == repos.base  # attributable to the plan version


def test_the_push_publishes_no_tags_even_when_git_would_follow_them(world):
    plan_id, commits = make_plan(world)
    repos = world["repos"]
    git(repos.ceo, "tag", "-a", "planted", "-m", "planted", commits["1.1"])
    git(repos.ceo, "config", "push.followTags", "true")
    publisher(world).publish(world["conn"], plan_id)
    assert repos.remote_tip(world["integration"]) == commits["1.2"]
    assert git(repos.origin, "tag") == ""


def test_the_pr_description_gives_denial_reasons_and_orders_tasks_by_number(world):
    tasks = [("10.1", "pytest -q", 0, "opencode/model-a", 1.0),
             ("2.1", "pytest -q", 0, "opencode/model-a", 1.0)]
    plan_id, commits = make_plan(world, tasks)
    conn = world["conn"]
    open_gate(conn, plan_id, "high_radius", {"task": "2.1", "commit": commits["2.1"]}, task_id="2.1")
    gate = conn.execute("SELECT id FROM gates WHERE plan_id = ?", (plan_id,)).fetchone()[0]
    decide_gate(conn, gate, "denied", route="chat", identity=ME, engineer=ENGINEER,
                reason="the token is in the helper's arguments")
    publisher(world).publish(conn, plan_id)
    body = pr_body(world["api"])
    assert body.index("**2.1**") < body.index("**10.1**")
    assert "the token is in the helper's arguments" in body


def test_the_askpass_helper_gives_the_token_only_for_the_password(world):
    module = world["publish"]
    with module._askpass_env(TOKEN) as env:
        helper = env["GIT_ASKPASS"]
        assert TOKEN not in Path(helper).read_text()

        def ask(prompt):
            return subprocess.run([helper, prompt], env=env, capture_output=True, text=True, check=False)

        assert ask("Username for 'https://github.com': ").stdout.strip() == "x-access-token"
        assert ask("Password for 'https://x-access-token@github.com': ").stdout.strip() == TOKEN
        assert ask("Something else: ").returncode != 0


def test_no_child_process_gets_the_token_in_its_arguments(world, monkeypatch):
    started = []
    real = subprocess.Popen

    class Recording(real):
        def __init__(self, args, *rest, **kwargs):
            started.append([str(a) for a in args] if not isinstance(args, str) else [args])
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    plan_id, _ = make_plan(world)
    started.clear()
    publisher(world).publish(world["conn"], plan_id)
    assert started
    assert all(TOKEN not in arg for argv in started for arg in argv)


def test_a_denial_reason_never_puts_the_token_in_the_pr(world):
    plan_id, commits = make_plan(world)
    conn = world["conn"]
    open_gate(conn, plan_id, "high_radius", {"task": "1.1", "commit": commits["1.1"]}, task_id="1.1")
    gate = conn.execute("SELECT id FROM gates WHERE plan_id = ?", (plan_id,)).fetchone()[0]
    decide_gate(conn, gate, "denied", route="chat", identity=ME, engineer=ENGINEER,
                reason=f"the helper's arguments contain {TOKEN}")
    publisher(world).publish(conn, plan_id)
    body = pr_body(world["api"])
    assert TOKEN not in body
    assert "the helper's arguments contain [redacted]" in body
