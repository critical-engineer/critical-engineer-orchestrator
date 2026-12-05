"""Publishing as a GitHub App (github-app-auth).

These tests describe ``ceo.github_app`` before it exists, and the publisher in
``ceo.publish`` taking its token from a credential source. A throwaway RSA key
is made with openssl; GitHub's API is ``tests/fake_http.py`` and the remote is
a local bare repository, so no test touches the network.
"""

import base64
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fake_http import FakeHttpApi
from test_publish import (
    GIT,
    REPO,
    Repos,
    add_completed_task,
    event_details,
    event_rows,
    insert_plan,
    other_uid_user,
    same_uid_user,
)

OPENSSL = shutil.which("openssl")
CLIENT_ID = "Iv23liTESTCLIENT"
INSTALLATION = 42
APP_TOKEN = "ghs_app_installation_secret_do_not_leak"
BOT_TOKEN = "ghp_bot_secret_do_not_leak"
CHANGE = "demo"
PR_URL = f"https://github.com/{REPO}/pull/5"

pytestmark = pytest.mark.skipif(OPENSSL is None, reason="openssl isn't installed")


def b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Calls:
    """Shims for git and openssl first on PATH: record argv, and a hash of the
    token git was given (never the token itself)."""

    def __init__(self, tmp: Path, monkeypatch):
        self.log = tmp / "calls.jsonl"
        self.log.write_text("")
        bindir = tmp / "shims"
        bindir.mkdir()
        for name, real in (("git", GIT), ("openssl", OPENSSL)):
            shim = bindir / name
            shim.write_text(
                f"#!{sys.executable}\n"
                "import hashlib, json, os, sys\n"
                "token = os.environ.get('CEO_GIT_PUSH_TOKEN')\n"
                f"entry = {{'tool': {name!r}, 'argv': sys.argv[1:],\n"
                "         'token': hashlib.sha256(token.encode()).hexdigest() if token else None}\n"
                f"with open({str(self.log)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(entry) + '\\n')\n"
                f"os.execv({real!r}, [{real!r}, *sys.argv[1:]])\n"
            )
            shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")

    def all(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def of(self, tool: str) -> list[dict]:
        return [c for c in self.all() if c["tool"] == tool]


def make_key(directory: Path) -> tuple[Path, Path]:
    key = directory / "github-app.pem"
    public = directory / "github-app.pub"
    subprocess.run([OPENSSL, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
                    "-out", str(key)], check=True, capture_output=True)
    subprocess.run([OPENSSL, "pkey", "-in", str(key), "-pubout", "-out", str(public)],
                   check=True, capture_output=True)
    key.chmod(0o600)  # owner only: the test's stand-in worker may share this user's groups
    return key, public


def app_routes(token=APP_TOKEN):
    return {
        ("GET", f"/repos/{REPO}/installation"): (200, {"id": INSTALLATION}),
        ("POST", f"/app/installations/{INSTALLATION}/access_tokens"): (
            201, {"token": token, "expires_at": "2099-01-01T00:00:00Z"}),
        ("GET", f"/repos/{REPO}/pulls"): (200, []),
        ("POST", f"/repos/{REPO}/pulls"): (
            201, {"number": 5, "html_url": PR_URL, "head": {"ref": f"ceo/{CHANGE}/integration"},
                  "base": {"ref": "main"}}),
    }


@pytest.fixture
def world(tmp_path, monkeypatch):
    keys = tmp_path / "keys"
    keys.mkdir()
    key, public = make_key(keys)
    repos = Repos(tmp_path)
    api = FakeHttpApi()
    api.routes = app_routes()
    calls = Calls(tmp_path, monkeypatch)
    from ceo.ledger import open_ledger
    conn = open_ledger(tmp_path / "ledger.db")
    yield {
        "tmp": tmp_path, "key": key, "public": public, "repos": repos, "api": api,
        "calls": calls, "conn": conn,
        "app_module": importlib.import_module("ceo.github_app"),
        "publish": importlib.import_module("ceo.publish"),
    }
    api.close()
    conn.close()


def make_plan(world) -> tuple[int, str]:
    repos, conn = world["repos"], world["conn"]
    plan_id = insert_plan(conn, repos.base, change=CHANGE)
    integration = f"ceo/{CHANGE}/integration"
    repos.ceo_commit({"base.txt": "approved\n"}, "approved base", integration, base=repos.base)
    commit = repos.ceo_commit({"1.1.txt": "1.1\n"}, "task 1.1", integration)
    add_completed_task(conn, plan_id, "1.1", commit)
    subprocess.run([GIT, "-C", str(repos.ceo), "checkout", "-q", "main"], check=True)
    world["integration"] = integration
    return plan_id, commit


def app(world, **overrides):
    settings = {"client_id": CLIENT_ID, "key_file": world["key"], "repo": REPO,
                "api": world["api"].url, "timeout": 5}
    settings.update(overrides)
    return world["app_module"].GitHubApp(**settings)


def app_publisher(world, credentials=None):
    return world["publish"].GitHubPublisher(
        repo=REPO, path=world["repos"].ceo, credentials=credentials or app(world),
        api=world["api"].url, timeout=5,
    )


def requests_to(api, method, prefix):
    return [(m, p, h, b) for m, p, h, b in api.requests if m == method and p.startswith(prefix)]


def bearer(headers) -> str:
    value = {k.lower(): v for k, v in headers.items()}.get("authorization", "")
    assert value.startswith("Bearer ")
    return value[len("Bearer "):]


def app_env(world, **extra):
    env = {
        "CEO_PUBLISHER": "github",
        "CEO_WORKER_USER": other_uid_user(),
        "CEO_PLAN_REPO": REPO,
        "CEO_PLAN_REPO_DIR": str(world["repos"].ceo),
        "CEO_GITHUB_APP_CLIENT_ID": CLIENT_ID,
        "CEO_GITHUB_APP_KEY_FILE": str(world["key"]),
    }
    env.update(extra)
    return {k: v for k, v in env.items() if v is not None}


# -- the JWT (D2, F5) ---------------------------------------------------------


def test_the_jwt_is_signed_with_the_key_and_carries_the_expected_claims(world):
    before = int(time.time())
    jwt = world["app_module"].app_jwt(CLIENT_ID, world["key"])
    header, claims, signature = jwt.split(".")
    assert json.loads(b64url_decode(header)) == {"alg": "RS256", "typ": "JWT"}
    body = json.loads(b64url_decode(claims))
    assert body["iss"] == CLIENT_ID
    assert before - 61 <= body["iat"] <= int(time.time()) - 59  # 60 s back, for clock drift
    assert body["exp"] - body["iat"] == 600  # 540 s ahead of now: under GitHub's 10 minutes

    signed = world["tmp"] / "signed"
    signed.write_bytes(f"{header}.{claims}".encode())
    sig = world["tmp"] / "sig"
    sig.write_bytes(b64url_decode(signature))
    check = subprocess.run([OPENSSL, "dgst", "-sha256", "-verify", str(world["public"]),
                            "-signature", str(sig), str(signed)],
                           capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr


# -- publishing with an App (D3, D4, C6) --------------------------------------


def test_the_lookup_and_the_token_request_use_the_jwt_and_ask_for_a_narrow_token(world):
    plan_id, _ = make_plan(world)
    assert app_publisher(world).publish(world["conn"], plan_id) == PR_URL
    api = world["api"]
    (lookup,) = requests_to(api, "GET", f"/repos/{REPO}/installation")
    (minted,) = requests_to(api, "POST", f"/app/installations/{INSTALLATION}/access_tokens")
    for _m, _p, headers, _b in (lookup, minted):
        assert bearer(headers).count(".") == 2  # a JWT, not a token
    assert minted[3] == {
        "repositories": [REPO.split("/", 1)[1]],
        "permissions": {"contents": "write", "pull_requests": "write"},
    }


def test_the_push_and_the_pull_request_calls_use_the_installation_token(world):
    plan_id, commit = make_plan(world)
    app_publisher(world).publish(world["conn"], plan_id)
    assert world["repos"].remote_tip(world["integration"]) == commit
    pushes = [c for c in world["calls"].of("git") if "push" in c["argv"] or "ls-remote" in c["argv"]]
    assert pushes and all(c["token"] == sha(APP_TOKEN) for c in pushes)
    pulls = [r for r in world["api"].requests if r[1].startswith(f"/repos/{REPO}/pulls")]
    assert pulls and all(bearer(headers) == APP_TOKEN for _m, _p, headers, _b in pulls)


def test_each_publish_creates_a_new_token(world):
    plan_id, _ = make_plan(world)
    api = world["api"]
    api.routes[("POST", f"/repos/{REPO}/pulls")] = (500, {"message": "boom"})
    publisher = app_publisher(world)
    with pytest.raises(world["publish"].PublishError):
        publisher.publish(world["conn"], plan_id)
    api.routes.update(app_routes(token="ghs_second_token_do_not_leak"))
    assert publisher.publish(world["conn"], plan_id) == PR_URL
    assert len(requests_to(api, "POST", f"/app/installations/{INSTALLATION}/access_tokens")) == 2
    last_pr = requests_to(api, "POST", f"/repos/{REPO}/pulls")[-1]
    assert bearer(last_pr[2]) == "ghs_second_token_do_not_leak"


# -- secrets (C3, D5, F1, F9) --------------------------------------------------


def test_no_command_line_contains_the_key_a_jwt_or_a_token(world):
    plan_id, _ = make_plan(world)
    publisher = app_publisher(world)
    publisher.publish(world["conn"], plan_id)
    jwts = [bearer(h) for _m, p, h, _b in world["api"].requests if "/installation" in p]
    key_text = world["key"].read_text()
    calls = world["calls"].all()
    assert world["calls"].of("openssl") and world["calls"].of("git")
    for call in calls:
        line = " ".join(call["argv"])
        assert APP_TOKEN not in line
        assert all(jwt not in line for jwt in jwts)
        assert "PRIVATE KEY" not in line and key_text not in line
    assert any(str(world["key"]) in " ".join(c["argv"]) for c in world["calls"].of("openssl"))


def test_errors_and_redact_hide_the_jwt_and_token_after_a_failed_publish(world):
    plan_id, _ = make_plan(world)
    world["api"].routes[("POST", f"/repos/{REPO}/pulls")] = (500, {"message": "boom"})
    publisher = app_publisher(world)
    with pytest.raises(world["publish"].PublishError) as raised:
        publisher.publish(world["conn"], plan_id)
    jwt = bearer(requests_to(world["api"], "GET", f"/repos/{REPO}/installation")[0][2])
    text = f"{raised.value} {APP_TOKEN} {jwt}"
    redacted = publisher.redact(text)
    assert APP_TOKEN not in redacted and jwt not in redacted and "[redacted]" in redacted
    for kind, detail in event_rows(world["conn"]):
        dumped = json.dumps(detail)
        assert APP_TOKEN not in dumped and jwt not in dumped, kind


def test_a_new_publish_replaces_the_secrets_redact_knows(world, monkeypatch):
    plan_id, _ = make_plan(world)
    api = world["api"]
    api.routes[("POST", f"/repos/{REPO}/pulls")] = (500, {"message": "boom"})
    publisher = app_publisher(world)
    with pytest.raises(world["publish"].PublishError):
        publisher.publish(world["conn"], plan_id)
    old_jwt = bearer(requests_to(api, "GET", f"/repos/{REPO}/installation")[0][2])
    api.routes.update(app_routes(token="ghs_second_token_do_not_leak"))
    later = time.time() + 30  # a JWT signed in the same second would be identical
    monkeypatch.setattr(world["app_module"].time, "time", lambda: later)
    publisher.publish(world["conn"], plan_id)
    assert publisher.redact("ghs_second_token_do_not_leak") == "[redacted]"
    assert publisher.redact(APP_TOKEN) == APP_TOKEN  # the first publish's token is gone
    assert publisher.redact(old_jwt) == old_jwt  # and so is its JWT


# -- configuration (C2, C4, D1) ------------------------------------------------


def test_both_kinds_of_credential_are_refused(world):
    with pytest.raises(world["publish"].PublishError, match="both"):
        world["publish"].publisher_from_env(app_env(world, CEO_GITHUB_PUSH_TOKEN=BOT_TOKEN))


def test_incomplete_app_settings_are_refused(world):
    module = world["publish"]
    for missing in ("CEO_GITHUB_APP_CLIENT_ID", "CEO_GITHUB_APP_KEY_FILE"):
        env = app_env(world)
        del env[missing]
        with pytest.raises(module.PublishError, match=missing):
            module.publisher_from_env(env)


def test_a_missing_key_file_is_refused(world):
    with pytest.raises(world["publish"].PublishError, match="doesn't exist"):
        world["publish"].publisher_from_env(
            app_env(world, CEO_GITHUB_APP_KEY_FILE=str(world["tmp"] / "nope.pem")))


def test_a_symlinked_key_file_is_refused(world):
    link = world["tmp"] / "link.pem"
    link.symlink_to(world["key"])
    with pytest.raises(world["publish"].PublishError, match="symbolic link"):
        world["publish"].publisher_from_env(app_env(world, CEO_GITHUB_APP_KEY_FILE=str(link)))


def test_a_key_file_that_isnt_a_regular_file_is_refused(world):
    directory = world["tmp"] / "a-directory.pem"
    directory.mkdir()
    with pytest.raises(world["publish"].PublishError, match="regular file"):
        world["publish"].publisher_from_env(app_env(world, CEO_GITHUB_APP_KEY_FILE=str(directory)))


def test_a_key_file_others_can_read_is_refused(world):
    world["key"].chmod(0o644)
    with pytest.raises(world["publish"].PublishError, match="others"):
        world["publish"].publisher_from_env(app_env(world))


def test_app_settings_without_isolated_workers_are_refused(world):
    module = world["publish"]
    for worker in ("", same_uid_user()):
        with pytest.raises(module.PublishError, match="CEO_WORKER_USER"):
            module.publisher_from_env(app_env(world, CEO_WORKER_USER=worker))


def test_complete_app_settings_give_a_publisher_with_app_credentials(world):
    publisher = world["publish"].publisher_from_env(app_env(world))
    assert isinstance(publisher.credentials, world["app_module"].GitHubApp)


def test_the_none_publisher_without_credentials_starts(world):
    publisher = world["publish"].publisher_from_env({"CEO_PUBLISHER": "none", "CEO_WORKER_USER": ""})
    assert isinstance(publisher, world["publish"].NonePublisher)


# -- failures recorded, never a crash (D4, F4, F7, F8) -------------------------


def assert_failed_without_push(world, plan_id, publisher, match):
    world["calls"].log.write_text("")
    with pytest.raises(world["publish"].PublishError, match=match):
        publisher.publish(world["conn"], plan_id)
    assert not [c for c in world["calls"].of("git") if "push" in c["argv"]]
    assert world["repos"].remote_tip(world["integration"]) is None
    failed = event_details(world["conn"], "publish.failed")
    assert len(failed) == 1 and failed[0]["approved_sha"] == world["repos"].base


def test_an_app_not_installed_on_the_repository_is_recorded(world):
    plan_id, _ = make_plan(world)
    world["api"].routes[("GET", f"/repos/{REPO}/installation")] = (404, {"message": "Not Found"})
    assert_failed_without_push(world, plan_id, app_publisher(world), "isn't installed")


def test_a_refused_token_request_is_recorded(world):
    plan_id, _ = make_plan(world)
    world["api"].routes[("POST", f"/app/installations/{INSTALLATION}/access_tokens")] = (
        422, {"message": "permissions not granted"})
    assert_failed_without_push(world, plan_id, app_publisher(world), "HTTP 422")


def test_a_malformed_key_is_recorded(world):
    plan_id, _ = make_plan(world)
    world["key"].write_text("-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----\n")
    assert_failed_without_push(world, plan_id, app_publisher(world), "signing")


def test_a_missing_openssl_is_recorded(world):
    plan_id, _ = make_plan(world)
    publisher = app_publisher(world, app(world, openssl=str(world["tmp"] / "no-openssl")))
    assert_failed_without_push(world, plan_id, publisher, "openssl")


def test_a_redirect_is_not_followed(world):
    plan_id, _ = make_plan(world)
    world["api"].routes[("GET", f"/repos/{REPO}/installation")] = (
        302, b"", {"Location": world["api"].url + "/elsewhere"})
    assert_failed_without_push(world, plan_id, app_publisher(world), "HTTP 302")
    assert not requests_to(world["api"], "GET", "/elsewhere")


# -- bot tokens unchanged (C7) -------------------------------------------------


def test_bot_token_publishing_is_unchanged(world):
    plan_id, commit = make_plan(world)
    env = app_env(world, CEO_GITHUB_APP_CLIENT_ID=None, CEO_GITHUB_APP_KEY_FILE=None,
                  CEO_GITHUB_PUSH_TOKEN=BOT_TOKEN)
    publisher = world["publish"].publisher_from_env(env)
    publisher.api = world["api"].url
    assert publisher.publish(world["conn"], plan_id) == PR_URL
    assert world["repos"].remote_tip(world["integration"]) == commit
    assert not world["calls"].of("openssl")
    assert not requests_to(world["api"], "GET", f"/repos/{REPO}/installation")
    pulls = [r for r in world["api"].requests if r[1].startswith(f"/repos/{REPO}/pulls")]
    assert all(bearer(headers) == BOT_TOKEN for _m, _p, headers, _b in pulls)
    assert publisher.redact(f"x {BOT_TOKEN} y") == "x [redacted] y"


def test_a_key_file_the_worker_can_read_through_its_group_is_refused(world, monkeypatch):
    module = world["publish"]
    world["key"].chmod(0o640)  # group-readable, as on the box
    key_group = os.stat(world["key"]).st_gid
    monkeypatch.setattr(module.os, "getgrouplist", lambda name, gid: [gid, key_group])
    with pytest.raises(module.PublishError, match="worker .* can read"):
        module.publisher_from_env(app_env(world))


def test_only_a_worker_outside_the_keys_owner_and_group_is_safe(world):
    readable = world["publish"]._worker_can_read
    info = os.stat_result((0o100640, 0, 0, 1, 1000, 2000, 10, 0, 0, 0))  # owner 1000, group 2000
    assert readable(info, 1000, [3000])  # the worker owns it
    assert readable(info, 1001, [2000])  # the worker is in its group
    assert not readable(info, 1001, [3000])  # neither
    owner_only = os.stat_result((0o100600, 0, 0, 1, 1000, 2000, 10, 0, 0, 0))
    assert not readable(owner_only, 1001, [2000])  # the group can't read it


def test_a_publisher_that_holds_a_token_redacts_it_by_default(world):
    class Custom(world["publish"].Publisher):  # an out-of-tree publisher without its own redact
        token = "ghp_custom_secret_do_not_leak"

    assert Custom().redact("denied for ghp_custom_secret_do_not_leak") == "denied for [redacted]"
