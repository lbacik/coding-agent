from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import requests

DEFAULT_BASE_URL = "https://api.github.com"
API_VERSION = "2022-11-28"


def _canonical_api_base_url(raw: str, subject: str, *, include_detail: bool) -> str:
    """Canonicalise a GitHub REST API base URL, naming ``subject`` in refusals.

    The shared rule behind a literal ``target.api-url`` and an env-sourced
    ``target.api-url-env`` value: an ``http`` or ``https`` URL with a host,
    an optional port and an optional path. Userinfo, a query or a fragment
    is refused, as is any other scheme or a missing host. The canonical
    form lowercases the scheme and host and drops a trailing ``/``, so two
    spellings of one URL produce the same record.

    ``include_detail`` controls whether refusals quote the refused value and
    its parse detail: a literal URL refusal does (the value is the
    operator's own YAML text), while an env-sourced refusal never does (a
    refused value may carry userinfo, which must not reach a message, a log
    or the live status).
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        if include_detail:
            raise ValueError(f"{subject} does not parse: {exc}") from exc
        raise ValueError(f"{subject} does not parse") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{subject} must use 'http' or 'https'")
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


def canonical_github_api_url(raw: str) -> str:
    """Canonicalise a literal ``target.api-url`` value."""
    return _canonical_api_base_url(raw, f"target.api-url {raw!r}", include_detail=True)


def resolve_github_api_url(name: str, env: Mapping[str, str]) -> str:
    """Resolve a ``target.api-url-env`` name to its canonical base URL.

    The value is read once per Worker process at startup. An unset, empty
    or malformed value raises ``ValueError`` naming the variable and the
    rule it broke - never the value, which may carry userinfo.
    """
    if name not in env:
        raise ValueError(f"target.api-url-env: {name} is not set")
    value = env[name]
    if not value:
        raise ValueError(f"target.api-url-env: {name} is empty")
    return _canonical_api_base_url(value, f"target.api-url-env: {name}", include_detail=False)


class GitHubClient:
    """Thin wrapper around the GitHub REST API.

    Carries auth and the required headers; callers inspect the returned
    `requests.Response` themselves, since preflight and startup checks each
    need different things from the same status codes and headers.
    """

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        session: requests.Session | None = None,
    ) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._session = session or requests.Session()

    def request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = f"{self._base_url}{path}" if path.startswith("/") else f"{self._base_url}/{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
        }
        extra_headers: dict[str, str] | None = kwargs.pop("headers", None)
        if extra_headers:
            headers.update(extra_headers)
        return self._session.request(method, url, headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("PATCH", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> requests.Response:
        return self.request("DELETE", path, **kwargs)
