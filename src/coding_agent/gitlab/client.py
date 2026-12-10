"""The thin transport under the GitLab Self-Managed Code Host adapter.

Mirrors ``coding_agent.github.client``: no retry, no translation, no GitLab
object model here. Authentication is the ``PRIVATE-TOKEN`` header; the
secret itself is never logged or copied into an exception: only status
codes, paths and header values travel outward.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import requests


def _canonical_instance_url(raw: str, subject: str, *, include_detail: bool) -> str:
    """Canonicalise a GitLab instance root URL.

    ``https`` only with a host, an optional port and an optional path
    prefix (sub-directory deployments). Userinfo, a query or a fragment is
    refused, as is any other scheme or a missing host. The canonical form
    lowercases the scheme and host and drops a trailing ``/``.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        if include_detail:
            raise ValueError(f"{subject} does not parse: {exc}") from exc
        raise ValueError(f"{subject} does not parse") from None
    scheme = parts.scheme.lower()
    if scheme != "https":
        raise ValueError(f"{subject} must use 'https'")
    if parts.username or parts.password:
        raise ValueError(f"{subject} must not include userinfo")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError(f"{subject} must include a host")
    try:
        port = parts.port
    except ValueError as exc:
        if include_detail:
            raise ValueError(f"{subject} has a bad port: {exc}") from exc
        raise ValueError(f"{subject} has a bad port") from None
    if parts.query:
        raise ValueError(f"{subject} must not include a query")
    if parts.fragment:
        raise ValueError(f"{subject} must not include a fragment")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    path = parts.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def canonical_gitlab_instance_url(raw: str) -> str:
    """Canonicalise a literal ``target.code-host.instance-url`` value."""
    return _canonical_instance_url(
        raw, f"target.code-host.instance-url {raw!r}", include_detail=True
    )


def resolve_gitlab_instance_url(env_name: str, env: Any) -> str:
    """Resolve an env-sourced GitLab instance URL, naming the variable."""
    get = env.get if hasattr(env, "get") else dict(env).get
    raw = get(env_name)
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{env_name} is not set")
    return _canonical_instance_url(raw, str(env_name), include_detail=False)


class GitLabClient:
    """Thin wrapper around the GitLab Self-Managed REST API (``/api/v4``)."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str,
        session: requests.Session | None = None,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._session = session or requests.Session()

    @property
    def base_url(self) -> str:
        """The API base URL (instance root plus ``/api/v4``)."""
        return self._base_url

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """One authenticated call; the response comes back to read."""
        url = f"{self._base_url}{path}" if path.startswith("/") else f"{self._base_url}/{path}"
        headers: dict[str, str] = {"Accept": "application/json", "PRIVATE-TOKEN": self._token}
        extra_headers: dict[str, str] | None = kwargs.pop("headers", None)
        if extra_headers:
            headers.update(extra_headers)
        return self._session.request(method, url, headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        """One authenticated ``GET``."""
        return self.request("GET", path, **kwargs)


def api_base_for_instance(instance_url: str) -> str:
    """The API base (``<instance>/api/v4``) for a canonical instance URL."""
    return instance_url.rstrip("/") + "/api/v4"


def encode_project_path(path: str) -> str:
    """URL-encode a full namespace/project path for one API segment."""
    return quote(path, safe="")
