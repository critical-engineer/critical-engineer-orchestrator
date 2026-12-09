"""Showing review gates in the plan's one pull request (review-pull-request).

These tests describe the publisher's ``show_for_review(conn, plan)`` before it
exists. They use a local bare git repository as the remote and
``tests/fake_http.py`` as GitHub's API, so no test touches the network. Gate
messages, retries and follow-ups belong to the executor's tests (task 3.1);
here only the publisher's behaviour is pinned.
"""

import importlib
import json

import pytest
from fake_http import FakeHttpApi

from ceo.gates import Engineer, decide_gate, open_gate
from ceo.ledger import open_ledger
from ceo.workspace import fast_forward

from test_publish import (
    CHANGE,
    ENGINEER,
    ME,
    PR_URL,
    REPO,
    TOKEN,
    Repos,
    event_details,
    event_rows,
    git,
    make_plan,
    publisher,
)
from test_github_app import (
    APP_TOKEN,
    INSTALLATION,
    OPENSSL,
    Calls,
    app_publisher,
    app_routes,
    bearer,
    make_key,
    requests_to,
    sha,
)

PR_NODE = "PR_node_review_5"
SECOND_PR_URL = f"https://github.com/{REPO}/pull/6"
SECOND_NODE = "PR_node_review_6"


def pull_detail(number: int = 5, url: str = PR_URL, node_id: str = PR_NODE,
                draft: bool = True) -> dict:
    return {
        "number": number,
        "html_url": url,
        "node_id": node_id,
        "head": {"ref": f"ceo/{CHANGE}/integration"},
        "base": {"ref": "main"},
        "draft": draft,
    }


def review_routes() -> dict:
    """Routes for the draft pull request, its update, and marking it ready."""
    pull = pull_detail()
    return {
        # The specific PR is first: FakeHttpApi matches by prefix, in order.
        ("GET", f"/repos/{REPO}/pulls/{pull['number']}"): (200, pull),
        ("PATCH", f"/repos/{REPO}/pulls/{pull['number']}"): (200, pull),
        ("GET", f"/repos/{REPO}/pulls"): (200, []),
        ("POST", f"/repos/{REPO}/pulls"): (201, pull),
        ("POST", "/graphql"): (
            200,
            {"data": {"markPullRequestReadyForReview": {"pullRequest": pull}}},
        ),
    }


def set_existing(world, pull: dict | None = None) -> None:
    """Make GitHub already hold ``pull``; opening another would return SECOND_PR_URL."""
    api = world["api"]
    pull = pull or pull_detail()
    extra = {
        key: value
        for key, value in api.routes.items()
        if "/pulls" not in key[1] and key[1] != "/graphql"
    }
    number = pull["number"]
    api.routes = {
        **extra,
        ("GET", f"/repos/{REPO}/pulls/{number}"): (200, pull),
        ("PATCH", f"/repos/{REPO}/pulls/{number}"): (200, pull),
        ("GET", f"/repos/{REPO}/pulls"): (200, [pull]),
        ("POST", f"/repos/{REPO}/pulls"): (
            201,
            pull_detail(number=6, url=SECOND_PR_URL, node_id=SECOND_NODE),
        ),
        ("POST", "/graphql"): (
            200,
            {"data": {"markPullRequestReadyForReview": {"pullRequest": pull}}},
        ),
    }


@pytest.fixture
def world(tmp_path, monkeypatch):
    repos = Repos(tmp_path)
    api = FakeHttpApi()
    api.routes = review_routes()
    calls = Calls(tmp_path, monkeypatch)
    conn = open_ledger(tmp_path / "ledger.db")
    yield {
        "repos": repos,
        "api": api,
        "conn": conn,
        "calls": calls,
        "publish": importlib.import_module("ceo.publish"),
    }
    api.close()
    conn.close()


@pytest.fixture
def app_world(tmp_path, monkeypatch):
    if OPENSSL is None:
        pytest.skip("openssl isn't installed")
    keys = tmp_path / "keys"
    keys.mkdir()
    key, public = make_key(keys)
    repos = Repos(tmp_path)
    api = FakeHttpApi()
    routes = review_routes()
    routes.update(app_routes())
    routes[("POST", f"/repos/{REPO}/pulls")] = (201, pull_detail())
    api.routes = routes
    calls = Calls(tmp_path, monkeypatch)
    conn = open_ledger(tmp_path / "ledger.db")
    yield {
        "tmp": tmp_path,
        "key": key,
        "public": public,
        "repos": repos,
        "api": api,
        "calls": calls,
        "conn": conn,
        "app_module": importlib.import_module("ceo.github_app"),
        "publish": importlib.import_module("ceo.publish"),
    }
    api.close()
    conn.close()


def plan_row(world, plan_id: int | None = None):
    plan_id = world["plan_id"] if plan_id is None else plan_id
    return world["conn"].execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()


def integration_tip(world) -> str:
    return git(world["repos"].ceo, "rev-parse", world["integration"])


def gate_commit(world, base: str, task_id: str, files: dict | None = None) -> str:
    """A gated task's commit, built on ``base`` but not integrated yet."""
    repos = world["repos"]
    commit = repos.ceo_commit(
        files or {f"{task_id}.txt": f"{task_id}\n"},
        f"task {task_id}",
        f"ceo/{CHANGE}/{task_id}",
        base=base,
    )
    git(repos.ceo, "checkout", "-q", "main")
    return commit


def open_review_gate(world, commit: str, *, task_id: str = "2.1",
                     kind: str = "high_radius", approved_sha: str | None = None,
                     **extra) -> int:
    conn, plan_id = world["conn"], world["plan_id"]
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO tasks (plan_id, id, status, attempts)"
            " VALUES (?, ?, 'pending', 0)",
            (plan_id, task_id),
        )
    payload = {
        "task": task_id,
        "commit": commit,
        "check": "pytest -q",
        "approved_sha": world["repos"].base if approved_sha is None else approved_sha,
    }
    payload.update(extra)
    return open_gate(conn, plan_id, kind, payload, task_id=task_id)


def show(world, pub=None) -> str | None:
    pub = pub or publisher(world)
    return pub.show_for_review(world["conn"], plan_row(world))


def pr_creates(api) -> list[dict]:
    return [
        body
        for method, path, _headers, body in api.requests
        if method == "POST" and path.startswith(f"/repos/{REPO}/pulls")
    ]


def pr_patches(api) -> list[dict]:
    return [
        body
        for method, path, _headers, body in api.requests
        if method == "PATCH" and path.startswith(f"/repos/{REPO}/pulls")
    ]


def graphql_requests(api) -> list[tuple]:
    return [
        request
        for request in api.requests
        if request[0] == "POST" and request[1].startswith("/graphql")
    ]


def clear_calls(world) -> None:
    world["calls"].log.write_text("")


def push_calls(world) -> list[dict]:
    return [
        call for call in world["calls"].of("git")
        if "push" in call["argv"]
    ]


# -- the branch and the draft pull request ---------------------------------


def test_show_for_review_opens_one_draft_with_the_gate_commit(world):
    make_plan(world)
    tip = integration_tip(world)
    commit = gate_commit(world, tip, "2.1")
    open_review_gate(world, commit, task_id="2.1")

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == commit
    assert commit != tip
    # C3: showing the gate's commit does not rewrite the integration branch.
    assert integration_tip(world) == tip

    (created,) = pr_creates(world["api"])
    assert created["draft"] is True
    assert created["head"] == world["integration"]
    assert created["base"] == "main"
    assert commit in created["body"]
    assert "high_radius" in created["body"]
    assert not graphql_requests(world["api"])  # stays a draft while the gate is open

    pushed = event_details(world["conn"], "publish.pushed")
    assert any(detail.get("commit") == commit for detail in pushed)


def test_an_unsanctioned_assumption_gate_is_shown_as_a_review_gate(world):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    open_review_gate(
        world, commit, task_id="2.1", kind="unsanctioned_assumption",
        assumptions=["the plan didn't name the migration"], check_exit=0,
    )

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == commit
    (created,) = pr_creates(world["api"])
    assert created["draft"] is True
    assert "unsanctioned_assumption" in created["body"]


def test_show_for_review_updates_the_same_draft_for_a_later_gate(world):
    make_plan(world)
    tip = integration_tip(world)
    older = gate_commit(world, tip, "2.1")
    open_review_gate(world, older, task_id="2.1")
    assert show(world) == PR_URL

    set_existing(world)
    newer = gate_commit(world, older, "2.2")
    open_review_gate(world, newer, task_id="2.2")

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == older
    assert len(pr_creates(world["api"])) == 1  # only the first call opened one
    (patched,) = pr_patches(world["api"])
    assert older in patched["body"]
    assert "high_radius" in patched["body"]
    assert not graphql_requests(world["api"])


def test_the_older_of_two_open_review_gates_is_shown(world):
    make_plan(world)
    tip = integration_tip(world)
    older = gate_commit(world, tip, "2.1")
    newer = gate_commit(world, older, "2.2")
    open_review_gate(world, older, task_id="2.1")
    open_review_gate(world, newer, task_id="2.2")

    # The call is made after the newer gate opened; the ledger still decides.
    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == older
    (created,) = pr_creates(world["api"])
    assert older in created["body"]


def test_a_newer_gate_is_shown_once_the_older_is_decided(world):
    make_plan(world)
    tip = integration_tip(world)
    older = gate_commit(world, tip, "2.1")
    newer = gate_commit(world, older, "2.2")
    old_gate = open_review_gate(world, older, task_id="2.1")
    open_review_gate(world, newer, task_id="2.2")
    assert show(world) == PR_URL

    decide_gate(world["conn"], old_gate, "approved", route="chat",
                identity=ME, engineer=ENGINEER)
    fast_forward(world["repos"].ceo, world["integration"], older)
    set_existing(world)

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == newer
    (patched,) = pr_patches(world["api"])
    assert newer in patched["body"]


def test_a_gated_commit_not_descending_from_the_integration_tip_is_never_shown(world):
    _plan_id, commits = make_plan(world)
    tip = integration_tip(world)
    assert tip == commits["1.2"]
    # This task ran on older work; another task was integrated after it.
    older_work = gate_commit(world, commits["1.1"], "2.1")
    open_review_gate(world, older_work, task_id="2.1")

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == tip
    assert older_work not in json.dumps(event_details(world["conn"], "publish.pushed"))

    (created,) = pr_creates(world["api"])
    assert "older" in created["body"].lower()


def test_a_gate_for_another_approved_version_is_ignored(world):
    make_plan(world)
    tip = integration_tip(world)
    commit = gate_commit(world, tip, "2.1")
    open_review_gate(world, commit, task_id="2.1", approved_sha="f" * 40)

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == tip
    assert commit not in json.dumps(event_details(world["conn"], "publish.pushed"))


def test_a_denied_gate_moves_the_branch_back_to_the_integration_tip_under_the_lease(world):
    make_plan(world)
    tip = integration_tip(world)
    commit = gate_commit(world, tip, "2.1")
    gate = open_review_gate(world, commit, task_id="2.1")
    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == commit

    decide_gate(world["conn"], gate, "denied", route="chat", identity=ME,
                engineer=ENGINEER, reason="the token is in the helper's arguments")
    set_existing(world)
    clear_calls(world)

    assert show(world) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == tip
    pushes = push_calls(world)
    assert pushes
    assert any("force-with-lease" in arg and commit in arg
               for call in pushes for arg in call["argv"])

    (patched,) = pr_patches(world["api"])
    assert "denied" in patched["body"]
    assert "the token is in the helper's arguments" in patched["body"]


def test_completion_reuses_the_draft_and_marks_it_ready_through_graphql(world):
    plan_id, _commits = make_plan(world)
    tip = integration_tip(world)
    commit = gate_commit(world, tip, "2.1")
    gate = open_review_gate(world, commit, task_id="2.1")
    assert show(world) == PR_URL

    decide_gate(world["conn"], gate, "approved", route="chat",
                identity=ME, engineer=ENGINEER)
    fast_forward(world["repos"].ceo, world["integration"], commit)
    set_existing(world)

    assert publisher(world).publish(world["conn"], plan_id) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == commit
    assert len(pr_creates(world["api"])) == 1  # never a second pull request
    (patched,) = pr_patches(world["api"])
    assert "high_radius" in patched["body"]
    assert "approved" in patched["body"]

    (graphql,) = graphql_requests(world["api"])
    body = json.dumps(graphql[3])
    assert "markPullRequestReadyForReview" in body
    assert PR_NODE in body


# -- credentials, token use and secret handling -----------------------------


class SpyToken:
    """A bot-token credential source that counts how often it is asked."""

    def __init__(self, value: str):
        self.value = value
        self.uses = 0

    def token(self) -> str:
        self.uses += 1
        return self.value

    def secrets(self) -> list[str]:
        return [self.value]


def test_a_bot_token_is_read_once_for_the_push_and_the_pull_request(world):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    open_review_gate(world, commit, task_id="2.1")
    credentials = SpyToken(TOKEN)
    pub = world["publish"].GitHubPublisher(
        repo=REPO, path=world["repos"].ceo, credentials=credentials,
        api=world["api"].url, timeout=5,
    )

    assert show(world, pub) == PR_URL
    assert credentials.uses == 1

    git_calls = [
        call for call in world["calls"].of("git")
        if "push" in call["argv"] or "ls-remote" in call["argv"]
    ]
    assert git_calls and all(call["token"] == sha(TOKEN) for call in git_calls)
    pulls = [r for r in world["api"].requests
             if r[1].startswith(f"/repos/{REPO}/pulls")]
    assert pulls and all(bearer(headers) == TOKEN for _m, _p, headers, _b in pulls)


def test_the_bot_token_never_appears_in_argv_remote_config_ledger_body_or_output(
        world, capsys):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    open_review_gate(world, commit, task_id="2.1")
    clear_calls(world)

    assert show(world) == PR_URL
    out, err = capsys.readouterr()
    text = out + err
    assert TOKEN not in text

    calls = world["calls"].all()
    assert calls
    assert all(TOKEN not in " ".join(call["argv"]) for call in calls)

    repos = world["repos"]
    assert TOKEN not in git(repos.ceo, "config", "--list")
    assert TOKEN not in git(repos.ceo, "remote", "get-url", "origin")
    assert TOKEN not in " ".join(world["api"].raw_paths)

    for kind, detail in event_rows(world["conn"]):
        assert TOKEN not in kind
        assert TOKEN not in json.dumps(detail)

    for _method, _path, _headers, body in world["api"].requests:
        assert TOKEN not in json.dumps(body)


def test_a_push_failure_raises_without_the_token_and_records_review_failed(world):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    open_review_gate(world, commit, task_id="2.1")

    hook = world["repos"].origin / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\necho 'rejected for {TOKEN}' >&2\nexit 1\n")
    hook.chmod(0o755)

    with pytest.raises(world["publish"].PublishError) as raised:
        show(world)
    assert TOKEN not in str(raised.value)

    kinds = [kind for kind, _detail in event_rows(world["conn"])]
    assert "review.failed" in kinds
    assert "publish.failed" not in kinds  # D4 names it review.failed
    failed = event_details(world["conn"], "review.failed")
    assert len(failed) == 1
    assert TOKEN not in json.dumps(failed)
    assert world["repos"].remote_tip(world["integration"]) is None
    assert pr_creates(world["api"]) == []


def test_an_api_failure_raises_without_the_token_and_records_review_failed(world):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    open_review_gate(world, commit, task_id="2.1")
    world["api"].routes[("POST", f"/repos/{REPO}/pulls")] = (
        500, {"message": "boom"}
    )

    with pytest.raises(world["publish"].PublishError) as raised:
        show(world)
    assert TOKEN not in str(raised.value)

    kinds = [kind for kind, _detail in event_rows(world["conn"])]
    assert "review.failed" in kinds
    assert "publish.failed" not in kinds
    failed = event_details(world["conn"], "review.failed")
    assert len(failed) == 1
    assert TOKEN not in json.dumps(failed)
    assert world["repos"].remote_tip(world["integration"]) == commit


def test_a_denial_reason_never_puts_the_token_in_the_pr(world):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    gate = open_review_gate(world, commit, task_id="2.1")
    assert show(world) == PR_URL

    decide_gate(world["conn"], gate, "denied", route="chat", identity=ME,
                engineer=ENGINEER,
                reason=f"the log line quoted {TOKEN}")
    set_existing(world)
    assert show(world) == PR_URL

    (patched,) = pr_patches(world["api"])
    assert TOKEN not in patched["body"]
    assert "the log line quoted [redacted]" in patched["body"]


def test_the_none_publisher_changes_nothing(world):
    make_plan(world)
    commit = gate_commit(world, integration_tip(world), "2.1")
    open_review_gate(world, commit, task_id="2.1")
    module, conn = world["publish"], world["conn"]
    before = event_rows(conn)
    clear_calls(world)

    assert module.NonePublisher().show_for_review(conn, plan_row(world)) is None
    assert event_rows(conn) == before
    assert world["calls"].all() == []
    assert world["api"].requests == []


# -- GitHub App credentials -------------------------------------------------


def test_an_app_show_for_review_mints_one_token_used_for_push_and_pulls(app_world):
    make_plan(app_world)
    commit = gate_commit(app_world, integration_tip(app_world), "2.1")
    open_review_gate(app_world, commit, task_id="2.1")
    clear_calls(app_world)

    assert show(app_world, app_publisher(app_world)) == PR_URL
    assert app_world["repos"].remote_tip(app_world["integration"]) == commit

    minted = requests_to(
        app_world["api"], "POST",
        f"/app/installations/{INSTALLATION}/access_tokens",
    )
    assert len(minted) == 1
    lookup = requests_to(
        app_world["api"], "GET", f"/repos/{REPO}/installation"
    )
    assert len(lookup) == 1
    assert bearer(lookup[0][2]).count(".") == 2  # the lookup uses the JWT

    git_calls = [
        call for call in app_world["calls"].of("git")
        if "push" in call["argv"] or "ls-remote" in call["argv"]
    ]
    assert git_calls and all(call["token"] == sha(APP_TOKEN) for call in git_calls)
    pulls = [
        request for request in app_world["api"].requests
        if request[1].startswith(f"/repos/{REPO}/pulls")
    ]
    assert pulls and all(bearer(headers) == APP_TOKEN
                         for _m, _p, headers, _b in pulls)


def test_each_app_show_for_review_call_mints_a_new_token(app_world):
    make_plan(app_world)
    commit = gate_commit(app_world, integration_tip(app_world), "2.1")
    open_review_gate(app_world, commit, task_id="2.1")
    pub = app_publisher(app_world)
    assert show(app_world, pub) == PR_URL

    second = "ghs_second_installation_token_do_not_leak"
    app_world["api"].routes[
        ("POST", f"/app/installations/{INSTALLATION}/access_tokens")
    ] = (201, {"token": second, "expires_at": "2099-01-01T00:00:00Z"})
    set_existing(app_world)

    assert show(app_world, pub) == PR_URL
    minted = requests_to(
        app_world["api"], "POST",
        f"/app/installations/{INSTALLATION}/access_tokens",
    )
    assert len(minted) == 2
    last_pull = [
        request for request in app_world["api"].requests
        if request[1].startswith(f"/repos/{REPO}/pulls")
    ][-1]
    assert bearer(last_pull[2]) == second


def test_the_app_key_jwt_and_token_never_appear_in_argv_config_ledger_body_or_output(
        app_world, capsys):
    make_plan(app_world)
    commit = gate_commit(app_world, integration_tip(app_world), "2.1")
    open_review_gate(app_world, commit, task_id="2.1")
    clear_calls(app_world)

    assert show(app_world, app_publisher(app_world)) == PR_URL
    out, err = capsys.readouterr()
    output = out + err

    jwts = [
        bearer(headers)
        for _method, path, headers, _body in app_world["api"].requests
        if "/installation" in path
    ]
    assert jwts
    key_text = app_world["key"].read_text()
    calls = app_world["calls"].all()
    assert app_world["calls"].of("openssl")
    assert app_world["calls"].of("git")

    for call in calls:
        line = " ".join(call["argv"])
        assert APP_TOKEN not in line
        assert all(jwt not in line for jwt in jwts)
        assert "PRIVATE KEY" not in line
        assert key_text not in line
    assert any(str(app_world["key"]) in " ".join(call["argv"])
               for call in app_world["calls"].of("openssl"))

    repos = app_world["repos"]
    assert APP_TOKEN not in git(repos.ceo, "config", "--list")
    assert APP_TOKEN not in git(repos.ceo, "remote", "get-url", "origin")
    assert APP_TOKEN not in output
    assert all(jwt not in output for jwt in jwts)

    for kind, detail in event_rows(app_world["conn"]):
        dumped = json.dumps(detail)
        assert APP_TOKEN not in kind and APP_TOKEN not in dumped
        assert all(jwt not in dumped for jwt in jwts)
    for _method, _path, _headers, body in app_world["api"].requests:
        dumped = json.dumps(body)
        assert APP_TOKEN not in dumped
        assert all(jwt not in dumped for jwt in jwts)


def test_an_app_failure_records_review_failed_without_the_jwt_or_token(app_world):
    make_plan(app_world)
    commit = gate_commit(app_world, integration_tip(app_world), "2.1")
    open_review_gate(app_world, commit, task_id="2.1")
    app_world["api"].routes[("POST", f"/repos/{REPO}/pulls")] = (
        500, {"message": "boom"}
    )
    pub = app_publisher(app_world)

    with pytest.raises(app_world["publish"].PublishError) as raised:
        show(app_world, pub)
    jwt = bearer(requests_to(
        app_world["api"], "GET", f"/repos/{REPO}/installation"
    )[0][2])
    assert APP_TOKEN not in str(raised.value)
    assert jwt not in str(raised.value)

    kinds = [kind for kind, _detail in event_rows(app_world["conn"])]
    assert "review.failed" in kinds
    assert "publish.failed" not in kinds
    failed = event_details(app_world["conn"], "review.failed")
    assert len(failed) == 1
    dumped = json.dumps(failed)
    assert APP_TOKEN not in dumped and jwt not in dumped

    redacted = pub.redact(f"{APP_TOKEN} {jwt}")
    assert APP_TOKEN not in redacted and jwt not in redacted
    assert "[redacted]" in redacted
