"""The thin transport under the GitLab Self-Managed Code Host adapter.

Mirrors ``coding_agent.github.client``. Authentication uses the
``PRIVATE-TOKEN`` header. A refused redirect from a plain HTTP instance
reports only the destination scheme and host.
"""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from coding_agent.http_url import (
    canonical_http_root,
    is_http_redirect,
    redirect_destination,
)
from coding_agent.inputs.errors import StepTrackerError


class GitLabRedirectRefused(StepTrackerError):
    """An authenticated plain HTTP API call received a redirect."""


_PLAIN_HTTP_HINT = " (set 'target.code-host.allow-insecure-http: true' to allow 'http')"

DEFAULT_TIMEOUT: tuple[float, float] = (10.0, 10.0)
"""The connect and read timeout every GitLab request carries by default."""

TimeoutValue = float | int | tuple[float | int, float | int] | list[float | int]
"""A validated ``requests`` timeout: one bound, or ``(connect, read)``."""


def _validated_timeout(value: Any) -> float | tuple[float, float]:
    """Normalise a timeout, rejecting any form that leaves a leg unbounded.

    Accepts a positive finite number (bounding connect and read alike)
    or a tuple/list of exactly two such numbers (connect, read),
    normalised to a tuple. ``None``, booleans, NaN/infinity,
    non-positive values, wrong lengths and non-numbers raise.
    """

    def _valid_part(part: Any) -> bool:
        return (
            isinstance(part, (int, float))
            and not isinstance(part, bool)
            and math.isfinite(float(part))
            and float(part) > 0
        )

    if isinstance(value, (tuple, list)):
        if len(value) == 2 and all(_valid_part(part) for part in value):
            return (float(value[0]), float(value[1]))
    elif _valid_part(value):
        return float(value)
    raise ValueError(
        f"invalid GitLab timeout {value!r}: expected a positive finite "
        "number or a (connect, read) pair of positive finite numbers"
    )


def canonical_gitlab_instance_url(
    raw: str, *, allow_insecure_http: bool = False
) -> str:
    """Canonicalise a literal ``target.code-host.instance-url`` value."""
    return canonical_http_root(
        raw,
        f"target.code-host.instance-url {raw!r}",
        allow_http=allow_insecure_http,
        http_refusal_hint=_PLAIN_HTTP_HINT,
    )


def resolve_gitlab_instance_url(
    env_name: str, env: Any, *, allow_insecure_http: bool = False
) -> str:
    """Resolve an env-sourced GitLab instance URL, naming the variable."""
    get = env.get if hasattr(env, "get") else dict(env).get
    raw = get(env_name)
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{env_name} is not set")
    return canonical_http_root(
        raw,
        str(env_name),
        include_detail=False,
        allow_http=allow_insecure_http,
        http_refusal_hint=_PLAIN_HTTP_HINT,
    )


class GitLabClient:
    """Thin wrapper around the GitLab Self-Managed REST API (``/api/v4``)."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str,
        session: requests.Session | None = None,
        timeout: TimeoutValue = DEFAULT_TIMEOUT,
    ) -> None:
        self._timeout = _validated_timeout(timeout)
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
        kwargs["timeout"] = _validated_timeout(kwargs.pop("timeout", self._timeout))
        if urlsplit(self._base_url).scheme == "http":
            # Requests prepares a possible next request even with following
            # disabled. Inspect the response before it parses Location.
            kwargs["allow_redirects"] = False
            hooks = (kwargs.get("hooks") or {}).get("response") or self._session.hooks["response"]
            if callable(hooks):
                hooks = [hooks]
            kwargs["hooks"] = {"response": [self._refuse_redirect, *hooks]}
        return self._session.request(method, url, headers=headers, **kwargs)

    def _refuse_redirect(self, response: requests.Response, **_kwargs: Any) -> None:
        location = response.headers.get("Location", "")
        if is_http_redirect(response.status_code, location):
            target = redirect_destination(location, response.url)
            if self._token:
                target = target.replace(self._token, "[redacted]")
            response.close()
            raise GitLabRedirectRefused(
                f"the GitLab instance redirected the request to {target}; redirect refused",
                method=response.request.method,
                status_code=response.status_code,
                failure_class="gitlab",
            )

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        """One authenticated ``GET``."""
        return self.request("GET", path, **kwargs)


def api_base_for_instance(instance_url: str) -> str:
    """The API base (``<instance>/api/v4``) for a canonical instance URL."""
    return instance_url.rstrip("/") + "/api/v4"


def encode_project_path(path: str) -> str:
    """URL-encode a full namespace/project path for one API segment."""
    return quote(path, safe="")
