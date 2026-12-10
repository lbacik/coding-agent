"""Non-mutating GitLab Self-Managed startup checks (contract \u00a718).

Resolves the numeric Agent Identity and the repository path through the
``/api/v4`` surface, uses the resulting numeric project id for every
project API call, and verifies repository, merge-request and base-branch
access. Covers instance URL prefixes and subgroup paths. The API-returned
HTTPS Git remote is verified against the configured instance and the
resolved project before any credential is attached.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import requests

from coding_agent.gitlab.client import (
    api_base_for_instance,
    canonical_gitlab_instance_url,
    encode_project_path,
    resolve_gitlab_instance_url,
)


class StartupCheckFailed(Exception):
    """A non-mutating GitLab startup check failed; no Attempt may open."""


class GitLabHttp(Protocol):
    """The narrow HTTP surface the GitLab startup checks need."""

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        """One authenticated ``GET`` against the GitLab API."""
        ...


@dataclass(frozen=True)
class GitLabIdentity:
    """The numeric Agent Identity GitLab reports."""

    account_id: int
    username: str


@dataclass(frozen=True)
class GitLabProject:
    """The resolved GitLab repository and its verified HTTPS remote."""

    project_id: int
    path_with_namespace: str
    http_url_to_repo: str
    default_branch: str | None


@dataclass(frozen=True)
class GitLabStartupResult:
    """The verified GitLab Code Host binding."""

    identity: GitLabIdentity
    project: GitLabProject
    instance_url: str
    api_base_url: str


def _need_json_mapping(response: requests.Response, what: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise StartupCheckFailed(f"{what} returned no JSON body: {exc}") from exc
    if not isinstance(body, dict):
        raise StartupCheckFailed(f"{what} returned a non-mapping body")
    return body


def resolve_identity(client: GitLabHttp) -> GitLabIdentity:
    """``GET /user``: the numeric Agent Identity."""
    response = client.get("/user")
    if response.status_code != 200:
        raise StartupCheckFailed(f"GET /user returned {response.status_code}: {response.text}")
    body = _need_json_mapping(response, "GET /user")
    account_id = body.get("id")
    username = body.get("username")
    if not isinstance(account_id, int) or isinstance(account_id, bool):
        raise StartupCheckFailed("GET /user carried no numeric id")
    if not isinstance(username, str) or not username:
        raise StartupCheckFailed("GET /user carried no username")
    return GitLabIdentity(account_id=account_id, username=username)


def resolve_project(
    client: GitLabHttp, project_path: str
) -> tuple[GitLabProject, dict[str, Any]]:
    """``GET /projects/:encoded-path``: the numeric project id and remote."""
    encoded = encode_project_path(project_path)
    response = client.get(f"/projects/{encoded}")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_path} returned {response.status_code}: {response.text}"
        )
    body = _need_json_mapping(response, f"GET /projects/{project_path}")
    project_id = body.get("id")
    if not isinstance(project_id, int) or isinstance(project_id, bool):
        raise StartupCheckFailed(f"GET /projects/{project_path} carried no numeric id")
    resolved_path = body.get("path_with_namespace")
    if not isinstance(resolved_path, str) or not resolved_path:
        raise StartupCheckFailed(f"GET /projects/{project_path} carried no path")
    remote = body.get("http_url_to_repo")
    if not isinstance(remote, str) or not remote:
        raise StartupCheckFailed(f"GET /projects/{project_path} carried no HTTPS remote")
    default_branch = body.get("default_branch")
    if default_branch is not None and (
        not isinstance(default_branch, str) or not default_branch
    ):
        raise StartupCheckFailed(f"GET /projects/{project_path} carried a bad default branch")
    return (
        GitLabProject(
            project_id=project_id,
            path_with_namespace=resolved_path,
            http_url_to_repo=remote,
            default_branch=default_branch,
        ),
        body,
    )


def check_project_access(client: GitLabHttp, project_id: int) -> None:
    """``GET /projects/:id``: repository access through the numeric id."""
    response = client.get(f"/projects/{project_id}")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_id} returned {response.status_code}: {response.text}"
        )


def check_merge_request_access(client: GitLabHttp, project_id: int) -> None:
    """One merge-request read: the token reaches the MR surface."""
    response = client.get(f"/projects/{project_id}/merge_requests?state=opened&per_page=1")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/merge_requests returned "
            f"{response.status_code}: {response.text}"
        )


def check_base_branch(
    client: GitLabHttp, project_id: int, base_branch: str
) -> None:
    """``GET /projects/:id/repository/branches/:branch``: base-branch access."""
    from urllib.parse import quote

    encoded = quote(base_branch, safe="")
    response = client.get(f"/projects/{project_id}/repository/branches/{encoded}")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/repository/branches/{base_branch} returned "
            f"{response.status_code}: {response.text}"
        )


def verify_git_remote_against_instance(
    *, http_url_to_repo: str, instance_url: str, project_path: str
) -> str:
    """Verify the API-returned HTTPS remote before attaching credentials.

    The remote must be ``https`` on the configured instance host (and port
    and path prefix, where the instance uses a sub-directory), carrying the
    resolved project path with a ``.git`` suffix. Returns the canonical
    credential-free remote. Anything else raises :class:`StartupCheckFailed`
    naming the reason, never the credential.
    """
    try:
        remote_parts = urlsplit(http_url_to_repo)
        instance_parts = urlsplit(instance_url)
    except ValueError as exc:
        raise StartupCheckFailed(f"the Git remote does not parse: {exc}") from exc
    if remote_parts.scheme.lower() != "https":
        raise StartupCheckFailed("the Git remote must use 'https'")
    if (remote_parts.hostname or "").lower() != (instance_parts.hostname or "").lower():
        raise StartupCheckFailed("the Git remote host differs from the instance host")
    remote_port = remote_parts.port if _port_ok(remote_parts) else None
    instance_port = instance_parts.port if _port_ok(instance_parts) else None
    if remote_port != instance_port:
        raise StartupCheckFailed("the Git remote port differs from the instance port")
    prefix = instance_parts.path.rstrip("/")
    remote_path = remote_parts.path
    if prefix and not remote_path.startswith(prefix + "/"):
        raise StartupCheckFailed("the Git remote path misses the instance prefix")
    suffix = remote_path[len(prefix):] if prefix else remote_path
    expected = f"/{project_path}.git"
    if suffix != expected:
        raise StartupCheckFailed(
            f"the Git remote path {suffix!r} differs from the resolved project {expected!r}"
        )
    host = (remote_parts.hostname or "").lower()
    netloc = host if remote_port is None else f"{host}:{remote_port}"
    return f"https://{netloc}{prefix}/{project_path}.git" if prefix else f"https://{netloc}/{project_path}.git"


def _port_ok(parts: Any) -> bool:
    try:
        parts.port
    except ValueError:
        raise StartupCheckFailed("the Git remote has a bad port")
    return True


def run_gitlab_startup_checks(
    client: GitLabHttp,
    *,
    instance_url: str,
    project_path: str,
    base_branch: str,
) -> GitLabStartupResult:
    """Every non-mutating GitLab check the Worker startup requires."""
    identity = resolve_identity(client)
    project, _body = resolve_project(client, project_path)
    if project.path_with_namespace != project_path:
        raise StartupCheckFailed(
            f"the resolved project path {project.path_with_namespace!r} "
            f"differs from the configured {project_path!r}"
        )
    check_project_access(client, project.project_id)
    check_merge_request_access(client, project.project_id)
    check_base_branch(client, project.project_id, base_branch)
    canonical_remote = verify_git_remote_against_instance(
        http_url_to_repo=project.http_url_to_repo,
        instance_url=instance_url,
        project_path=project.path_with_namespace,
    )
    verified = GitLabProject(
        project_id=project.project_id,
        path_with_namespace=project.path_with_namespace,
        http_url_to_repo=canonical_remote,
        default_branch=project.default_branch,
    )
    try:
        api_base = api_base_for_instance(instance_url)
    except ValueError as exc:
        raise StartupCheckFailed(str(exc)) from exc
    return GitLabStartupResult(
        identity=identity,
        project=verified,
        instance_url=instance_url,
        api_base_url=api_base,
    )


def resolve_instance_url(target: Any, env: Any) -> str:
    """Resolve the configured GitLab instance URL (literal or env)."""
    instance_url = getattr(target, "instance_url", None)
    instance_url_env = getattr(target, "instance_url_env", None)
    if instance_url is not None:
        return canonical_gitlab_instance_url(instance_url)
    if instance_url_env is not None:
        get = env.get if hasattr(env, "get") else dict(env).get
        raw = get(instance_url_env)
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"{instance_url_env} is not set")
        try:
            from coding_agent.gitlab.client import _canonical_instance_url as _canon

            return _canon(raw, str(instance_url_env), include_detail=False)
        except ValueError as exc:
            raise ValueError(f"{instance_url_env}: {exc}") from exc
    raise ValueError("a 'gitlab' code-host requires 'instance-url' or 'instance-url-env'")


__all__ = [
    "GitLabHttp",
    "GitLabIdentity",
    "GitLabProject",
    "GitLabStartupResult",
    "StartupCheckFailed",
    "api_base_for_instance",
    "canonical_gitlab_instance_url",
    "resolve_gitlab_instance_url",
    "resolve_instance_url",
    "run_gitlab_startup_checks",
    "verify_git_remote_against_instance",
]
