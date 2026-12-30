"""Non-mutating GitLab Self-Managed startup checks (contract \u00a718).

Resolves the numeric Agent Identity and the repository path through the
``/api/v4`` surface, uses the resulting numeric project id for every
project API call, and verifies repository, merge-request and base-branch
access. Covers instance URL prefixes and subgroup paths. The API-returned
HTTPS Git remote is verified against the configured instance and the
resolved project before any credential is attached.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import requests

from coding_agent.gitlab.client import (
    _redirect_target_shown,
    api_base_for_instance,
    canonical_gitlab_instance_url,
    encode_project_path,
    resolve_gitlab_instance_url,
)


class StartupCheckFailed(Exception):
    """A non-mutating GitLab startup check failed; no Attempt may open."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "provider-check-failed",
        role: str = "code_host",
    ) -> None:
        super().__init__(message)
        self.category = category
        """The failure category a Startup Refusal names (§18)."""
        self.role = role
        """The role (``tracker`` or ``code_host``) the refusal names."""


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
    issues_enabled: bool | None = None
    """Whether the project reports issues enabled, where it reports it."""
    project_access_level: int | None = None
    """The reported project role access level (30 is Developer), where reported."""
    auto_close_issues_on_merge: bool | None = None
    """Whether the project reports automatic issue closing on merge."""


DEVELOPER_ACCESS_LEVEL = 30
"""The GitLab project role a GitLab-only Worker needs at least (§18)."""


def merge_close_notices(project: GitLabProject, base_branch: str) -> tuple[str, ...]:
    """Why merging will not close the issue, as notices (never refusals).

    GitLab closes a same-project issue on merge only when the merge
    lands in the project's default branch and automatic closing is on
    (§10.5). A non-default base branch, or a project reporting
    ``auto_close_issues_on_merge: false``, prints a notice at startup
    instead of refusing: delivery still works, it just will not close.
    """
    notices: list[str] = []
    if project.default_branch is not None and project.default_branch != base_branch:
        notices.append(
            f"merging into {base_branch!r} will not close the issue: "
            f"it is not the project's default branch "
            f"({project.default_branch!r})"
        )
    if project.auto_close_issues_on_merge is False:
        notices.append(
            "merging will not close the issue: automatic closing is "
            "turned off for this project"
        )
    return tuple(notices)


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
    issues_enabled = body.get("issues_enabled")
    if issues_enabled is not None and not isinstance(issues_enabled, bool):
        raise StartupCheckFailed(
            f"GET /projects/{project_path} carried a bad issues_enabled"
        )
    auto_close = body.get("auto_close_issues_on_merge")
    if auto_close is not None and not isinstance(auto_close, bool):
        raise StartupCheckFailed(
            f"GET /projects/{project_path} carried a bad auto_close_issues_on_merge"
        )
    access_level: int | None = None
    permissions = body.get("permissions")
    if isinstance(permissions, dict):
        for role_key in ("project_access", "group_access"):
            role = permissions.get(role_key)
            if isinstance(role, dict):
                level = role.get("access_level")
                if isinstance(level, int) and not isinstance(level, bool):
                    access_level = (
                        level
                        if access_level is None
                        else max(access_level, level)
                    )
    return (
        GitLabProject(
            project_id=project_id,
            path_with_namespace=resolved_path,
            http_url_to_repo=remote,
            default_branch=default_branch,
            issues_enabled=issues_enabled,
            project_access_level=access_level,
            auto_close_issues_on_merge=auto_close,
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


def check_project_role_and_issues(project: GitLabProject) -> None:
    """The GitLab-only role and issues gates on the resolved project (§18).

    The reported project role must be at least Developer (access level
    30) and issues must be enabled; either gap refuses startup naming
    the tracker role, provider gitlab, the project target and the
    failure category. Runs only where the GitLab project is also the
    Issue Tracker — a Jira-tracked project may keep GitLab issues off.
    """
    if project.project_access_level is None or (
        project.project_access_level < DEVELOPER_ACCESS_LEVEL
    ):
        raise StartupCheckFailed(
            f"the reported project role for {project.path_with_namespace!r} "
            f"is not at least Developer (access level "
            f"{project.project_access_level!r}; role tracker, provider "
            f"gitlab, target {project.path_with_namespace!r}, field "
            f"permissions.project_access.access_level)",
            category="permission-refusal",
            role="tracker",
        )
    if project.issues_enabled is not True:
        raise StartupCheckFailed(
            f"issues are not enabled for project "
            f"{project.path_with_namespace!r} (role tracker, provider "
            f"gitlab, target {project.path_with_namespace!r}, field "
            f"issues_enabled)",
            category="configuration",
            role="tracker",
        )


def _check_issue_read(
    client: GitLabHttp, project_id: int, iid: int, suffix: str
) -> None:
    """One issue-facet read at startup; a refusal names the facet."""
    response = client.get(f"/projects/{project_id}/issues/{iid}/{suffix}")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/issues/{iid}/{suffix} returned "
            f"{response.status_code}: {response.text} (role tracker, "
            f"provider gitlab, target issue {iid}, field {suffix})",
            category="read-failure",
            role="tracker",
        )


def check_issue_access(client: GitLabHttp, project_id: int) -> int | None:
    """Issues are readable, with their label events, links and notes (§18).

    Lists one issue, then — where an issue exists to read — reads that
    issue and each facet the Claim and authorisation reads consume:
    ``resource_label_events`` for the Selection Label actor test,
    ``links`` for the blocker check and ``notes`` for Claim and
    finalisation. Returns the read issue's iid, or ``None`` where the
    project carries no issue yet. Every call is a ``GET``.
    """
    response = client.get(f"/projects/{project_id}/issues?per_page=1")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/issues returned "
            f"{response.status_code}: {response.text} (role tracker, "
            f"provider gitlab, target project {project_id}, field issues)",
            category="read-failure",
            role="tracker",
        )
    entries = response.json()
    if not isinstance(entries, list):
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/issues returned a non-list body "
            f"(role tracker, provider gitlab, target project {project_id}, "
            f"field issues)",
            category="read-failure",
            role="tracker",
        )
    if not entries:
        return None
    first = entries[0]
    iid = first.get("iid") if isinstance(first, dict) else None
    if not isinstance(iid, int) or isinstance(iid, bool):
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/issues carried no numeric iid "
            f"(role tracker, provider gitlab, target project {project_id}, "
            f"field issues.iid)",
            category="read-failure",
            role="tracker",
        )
    single = client.get(f"/projects/{project_id}/issues/{iid}")
    if single.status_code != 200:
        raise StartupCheckFailed(
            f"GET /projects/{project_id}/issues/{iid} returned "
            f"{single.status_code}: {single.text} (role tracker, provider "
            f"gitlab, target issue {iid}, field issue)",
            category="read-failure",
            role="tracker",
        )
    for suffix in ("resource_label_events?per_page=1", "links?per_page=1", "notes?per_page=1"):
        _check_issue_read(client, project_id, iid, suffix)
    return iid


def verify_git_remote_against_instance(
    *, http_url_to_repo: str, instance_url: str, project_path: str
) -> str:
    """Verify the API-returned Git remote before attaching credentials.

    The remote scheme must equal the instance scheme (``https``, or
    ``http`` where the instance opted in), on the configured instance host
    (and port and path prefix, where the instance uses a sub-directory),
    carrying the resolved project path with a ``.git`` suffix. Returns the
    canonical credential-free remote. Anything else raises
    :class:`StartupCheckFailed` naming the reason, never the credential.
    """
    try:
        remote_parts = urlsplit(http_url_to_repo)
        instance_parts = urlsplit(instance_url)
    except ValueError as exc:
        raise StartupCheckFailed(f"the Git remote does not parse: {exc}") from exc
    remote_scheme = remote_parts.scheme.lower()
    instance_scheme = instance_parts.scheme.lower()
    if remote_scheme != instance_scheme:
        raise StartupCheckFailed(
            f"the Git remote scheme {remote_scheme!r} differs from the "
            f"instance scheme {instance_scheme!r}: the Git remote scheme "
            "must equal the instance scheme"
        )
    if instance_scheme not in ("http", "https"):
        raise StartupCheckFailed(
            f"the Git remote scheme {remote_scheme!r} differs from the "
            f"instance scheme {instance_scheme!r}: the Git remote scheme "
            "must equal the instance scheme"
        )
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
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host if remote_port is None else f"{host}:{remote_port}"
    return f"{instance_scheme}://{netloc}{prefix}/{project_path}.git" if prefix else f"{instance_scheme}://{netloc}/{project_path}.git"


def _port_ok(parts: Any) -> bool:
    try:
        parts.port
    except ValueError:
        raise StartupCheckFailed("the Git remote has a bad port")
    return True


def clear_text_token_notice(instance_url: str) -> str | None:
    """The one startup notice an http instance requires, or ``None``.

    The notice names the clear-text risk only; it carries no credential.
    """
    if urlsplit(instance_url).scheme.lower() != "http":
        return None
    return (
        "the GitLab instance URL uses http: the token travels in clear "
        "text; use this only on a private network with a bot token "
        "limited to one project"
    )


class _HttpRedirectRefusingClient:
    """Refuse redirects from a plain-http instance at startup (#941).

    The real transport already refuses them; this wrapper gives the same
    refusal (naming only the target scheme and host, never the token)
    when startup runs against any other ``GitLabHttp`` surface.
    """

    def __init__(self, inner: GitLabHttp, instance_url: str) -> None:
        self._inner = inner
        self._instance_url = instance_url

    def get(self, path: str, **kwargs: Any) -> Any:
        try:
            response = self._inner.get(path, **kwargs)
        except ValueError as exc:
            if "redirect" in str(exc):
                raise StartupCheckFailed(str(exc)) from exc
            raise
        status = getattr(response, "status_code", None)
        if status in (301, 302, 303, 307, 308):
            headers = getattr(response, "headers", {}) or {}
            location = ""
            if isinstance(headers, dict):
                location = str(headers.get("Location") or headers.get("location") or "")
            raise StartupCheckFailed(
                "the GitLab instance redirected the request to "
                f"{_redirect_target_shown(location, self._instance_url)}: "
                "refusing to follow a "
                "redirect with the token; configure "
                "'target.code-host.instance-url' to address the instance "
                "directly"
            )
        return response


def run_gitlab_startup_checks(
    client: GitLabHttp,
    *,
    instance_url: str,
    project_path: str,
    base_branch: str,
    require_issues: bool = False,
) -> GitLabStartupResult:
    """Every non-mutating GitLab check the Worker startup requires.

    With ``require_issues`` (the GitLab-only arrangement, #883) the
    project must also report issues enabled and a role of at least
    Developer, and its issues with label events, links and notes must
    be readable where an issue exists. The Jira/GitLab arrangement
    leaves those tracker-side gates off: GitLab issues are not its
    tracker.
    """
    notice = clear_text_token_notice(instance_url)
    if notice is not None:
        print(f"run: startup: gitlab-checks notice: {notice}", file=sys.stderr)
        client = _HttpRedirectRefusingClient(client, instance_url)
    identity = resolve_identity(client)
    project, _body = resolve_project(client, project_path)
    if project.path_with_namespace != project_path:
        raise StartupCheckFailed(
            f"the resolved project path {project.path_with_namespace!r} "
            f"differs from the configured {project_path!r}"
        )
    if require_issues:
        check_project_role_and_issues(project)
    check_project_access(client, project.project_id)
    check_merge_request_access(client, project.project_id)
    check_base_branch(client, project.project_id, base_branch)
    if require_issues:
        check_issue_access(client, project.project_id)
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
        issues_enabled=project.issues_enabled,
        project_access_level=project.project_access_level,
        auto_close_issues_on_merge=project.auto_close_issues_on_merge,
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
    allow_insecure_http = getattr(target, "allow_insecure_http", None) is True
    instance_url = getattr(target, "instance_url", None)
    instance_url_env = getattr(target, "instance_url_env", None)
    if instance_url is not None:
        return canonical_gitlab_instance_url(
            instance_url, allow_insecure_http=allow_insecure_http
        )
    if instance_url_env is not None:
        get = env.get if hasattr(env, "get") else dict(env).get
        raw = get(instance_url_env)
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"{instance_url_env} is not set")
        try:
            from coding_agent.gitlab.client import _canonical_instance_url as _canon

            return _canon(
                raw,
                str(instance_url_env),
                include_detail=False,
                allow_insecure_http=allow_insecure_http,
            )
        except ValueError as exc:
            raise ValueError(f"{instance_url_env}: {exc}") from exc
    raise ValueError("a 'gitlab' code-host requires 'instance-url' or 'instance-url-env'")


__all__ = [
    "DEVELOPER_ACCESS_LEVEL",
    "GitLabHttp",
    "GitLabIdentity",
    "GitLabProject",
    "GitLabStartupResult",
    "StartupCheckFailed",
    "api_base_for_instance",
    "canonical_gitlab_instance_url",
    "check_issue_access",
    "check_project_role_and_issues",
    "clear_text_token_notice",
    "merge_close_notices",
    "resolve_gitlab_instance_url",
    "resolve_instance_url",
    "run_gitlab_startup_checks",
    "verify_git_remote_against_instance",
]
