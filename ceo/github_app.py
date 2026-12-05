"""Publish as a GitHub App (github-app-auth).

For each publish, a JWT signed with the App's private key finds the App's
installation on the plan repository and creates an installation token for that
repository only, with contents and pull requests write (D2, D3). The key only
ever reaches ``openssl`` as a file path (C3); GitHub calls go through
``ceo.notify.open_url`` like every other publishing call (C5).

Configuration (environment, read by ``ceo.publish.publisher_from_env``):
  CEO_GITHUB_APP_CLIENT_ID  the App's client ID (the JWT's issuer)
  CEO_GITHUB_APP_KEY_FILE   the App's private key, e.g. /etc/ceo/github-app.pem
"""

import base64
import json
import subprocess
import time
from pathlib import Path

from ceo.publish import PublishError, api_request

_PERMISSIONS = {"contents": "write", "pull_requests": "write"}  # C6


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _segment(value: dict) -> str:
    return _b64url(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def app_jwt(client_id: str, key_file: str | Path, *, now: float | None = None,
            openssl: str = "openssl") -> str:
    """A JWT for the App, valid from 60 s ago (clock drift) for 10 minutes (D2)."""
    issued = int(time.time() if now is None else now) - 60
    signing_input = (
        f"{_segment({'alg': 'RS256', 'typ': 'JWT'})}."
        f"{_segment({'iat': issued, 'exp': issued + 600, 'iss': client_id})}"
    )
    try:
        result = subprocess.run(
            [openssl, "dgst", "-sha256", "-sign", str(key_file)],
            input=signing_input.encode("ascii"),
            capture_output=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError:
        raise PublishError(f"openssl not found ({openssl}); it signs the GitHub App JWT") from None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PublishError(f"signing the GitHub App JWT failed: {exc}") from None
    if result.returncode != 0 or not result.stdout:
        reason = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise PublishError(
            "signing the GitHub App JWT failed"
            + (f": {reason[0]}" if reason else f" (openssl exit {result.returncode})")
        )
    return f"{signing_input}.{_b64url(result.stdout)}"


class GitHubApp:
    """A credential source that creates one installation token per publish (D3, D4)."""

    def __init__(
        self,
        *,
        client_id: str,
        key_file: str | Path,
        repo: str,
        api: str = "https://api.github.com",
        timeout: float = 30,
        openssl: str = "openssl",
    ):
        self.client_id = client_id
        self.key_file = Path(key_file)
        self.repo = repo
        self.api = api
        self.timeout = timeout
        self.openssl = openssl
        self._secrets: list[str] = []

    def token(self) -> str:
        self._secrets = []  # a new publish replaces the previous one's (D5)
        jwt = app_jwt(self.client_id, self.key_file, openssl=self.openssl)
        self._secrets.append(jwt)
        try:
            found = api_request(self.api, self.timeout, "GET",
                                f"/repos/{self.repo}/installation", None, jwt)
        except PublishError as exc:
            if exc.status == 404:
                raise PublishError(f"the GitHub App isn't installed on {self.repo}") from None
            raise
        installation = found.get("id") if isinstance(found, dict) else None
        if not isinstance(installation, int):
            raise PublishError("GitHub: the App's installation has no id")
        created = api_request(
            self.api,
            self.timeout,
            "POST",
            f"/app/installations/{installation}/access_tokens",
            {"repositories": [self.repo.split("/", 1)[1]], "permissions": _PERMISSIONS},
            jwt,
        )
        token = created.get("token") if isinstance(created, dict) else None
        if not isinstance(token, str) or not token:
            raise PublishError("GitHub: the token response has no token")
        self._secrets.append(token)
        return token

    def secrets(self) -> list[str]:
        """The latest publish's JWT and token, for redaction (D5)."""
        return list(self._secrets)
