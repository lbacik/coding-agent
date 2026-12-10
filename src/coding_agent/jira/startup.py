"""Non-mutating Jira Cloud startup checks (contract \u00a718).

Verifies the site and cloud id, resolves the opaque Agent Identity through
``/myself``, confirms the canonical project key and stable id, and checks
the available project permissions for browsing, label edits, assignment
and own comments (including Claim cleanup). All calls use the scoped
Atlassian API endpoint with Basic authentication (email plus API token).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import requests


class StartupCheckFailed(Exception):
    """A non-mutating Jira startup check failed; no Attempt may open."""


class JiraHttp(Protocol):
    """The narrow HTTP surface the Jira startup checks need."""

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        """One authenticated ``GET`` against the scoped Jira API."""
        ...


@dataclass(frozen=True)
class JiraIdentity:
    """The opaque Agent Identity Jira reports."""

    account_id: str
    display_name: str


@dataclass(frozen=True)
class JiraProject:
    """The confirmed Jira project and its stable id."""

    key: str
    project_id: str


@dataclass(frozen=True)
class JiraStartupResult:
    """The verified Jira tracker binding."""

    identity: JiraIdentity
    project: JiraProject
    site_url: str
    cloud_id: str


REQUIRED_PERMISSIONS: tuple[str, ...] = (
    "BROWSE_PROJECTS",
    "EDIT_ISSUES",
    "ASSIGN_ISSUES",
    "ADD_COMMENTS",
    "DELETE_OWN_COMMENTS",
    "EDIT_OWN_COMMENTS",
)
"""Project permissions the Agent Identity must hold (§18)."""


def scoped_base(cloud_id: str) -> str:
    """The scoped Atlassian API base for one cloud site."""
    return f"https://api.atlassian.com/ex/jira/{cloud_id}"


def _need_json_mapping(response: requests.Response, what: str) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise StartupCheckFailed(f"{what} returned no JSON body: {exc}") from exc
    if not isinstance(body, dict):
        raise StartupCheckFailed(f"{what} returned a non-mapping body")
    return body


def verify_site_and_cloud(
    site_client: JiraHttp, scoped_client: JiraHttp, *, site_url: str, cloud_id: str
) -> None:
    """Verify the site root and cloud id describe one Jira Cloud site."""
    response = site_client.get("/rest/api/3/serverInfo")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /rest/api/3/serverInfo returned {response.status_code}: {response.text}"
        )
    body = _need_json_mapping(response, "GET /rest/api/3/serverInfo")
    base_url = body.get("baseUrl")
    if not isinstance(base_url, str) or not base_url:
        raise StartupCheckFailed("GET /rest/api/3/serverInfo carried no baseUrl")
    if base_url.rstrip("/") != site_url.rstrip("/"):
        raise StartupCheckFailed(
            f"the Jira site {base_url!r} differs from the configured {site_url!r}"
        )
    tenant = scoped_client.get("/rest/api/3/serverInfo")
    if tenant.status_code == 404:
        raise StartupCheckFailed(
            f"the Jira cloud id {cloud_id!r} does not match the site {site_url!r}"
        )
    if tenant.status_code != 200:
        raise StartupCheckFailed(
            f"GET scoped /rest/api/3/serverInfo for cloud {cloud_id!r} returned "
            f"{tenant.status_code}: {tenant.text}"
        )


def resolve_identity(client: JiraHttp) -> JiraIdentity:
    """``GET /myself``: the opaque Agent Identity."""
    response = client.get("/rest/api/3/myself")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /rest/api/3/myself returned {response.status_code}: {response.text}"
        )
    body = _need_json_mapping(response, "GET /rest/api/3/myself")
    account_id = body.get("accountId")
    if not isinstance(account_id, str) or not account_id:
        raise StartupCheckFailed("GET /rest/api/3/myself carried no accountId")
    display_name = body.get("displayName")
    if not isinstance(display_name, str) or not display_name:
        display_name = account_id
    return JiraIdentity(account_id=account_id, display_name=display_name)


def resolve_project(
    client: JiraHttp, *, project_key: str
) -> JiraProject:
    """``GET /project/{key}``: confirm the canonical key and stable id."""
    response = client.get(f"/rest/api/3/project/{project_key}")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /rest/api/3/project/{project_key} returned "
            f"{response.status_code}: {response.text}"
        )
    body = _need_json_mapping(response, f"GET /rest/api/3/project/{project_key}")
    key = body.get("key")
    if not isinstance(key, str) or not key:
        raise StartupCheckFailed(f"GET /rest/api/3/project/{project_key} carried no key")
    if key != project_key:
        raise StartupCheckFailed(
            f"the Jira project key {key!r} differs from the configured {project_key!r}"
        )
    project_id = body.get("id")
    if not isinstance(project_id, (str, int)) or project_id == "":
        raise StartupCheckFailed(
            f"GET /rest/api/3/project/{project_key} carried no stable id"
        )
    return JiraProject(key=key, project_id=str(project_id))


def check_project_permissions(
    client: JiraHttp, *, project_key: str
) -> None:
    """``GET /mypermissions``: the Agent Identity holds the Claim permissions."""
    response = client.get(f"/rest/api/3/mypermissions?projectKey={project_key}")
    if response.status_code != 200:
        raise StartupCheckFailed(
            f"GET /rest/api/3/mypermissions returned {response.status_code}: {response.text}"
        )
    body = _need_json_mapping(response, "GET /rest/api/3/mypermissions")
    permissions = body.get("permissions")
    if not isinstance(permissions, dict):
        raise StartupCheckFailed("GET /rest/api/3/mypermissions carried no permissions")
    missing: list[str] = []
    for name in REQUIRED_PERMISSIONS:
        entry = permissions.get(name)
        if not isinstance(entry, dict) or not entry.get("havePermission"):
            missing.append(name)
    if missing:
        raise StartupCheckFailed(
            f"the Agent Identity lacks Jira project permissions: {', '.join(sorted(missing))}"
        )


def run_jira_startup_checks(
    site_client: JiraHttp,
    scoped_client: JiraHttp,
    *,
    site_url: str,
    cloud_id: str,
    project_key: str,
) -> JiraStartupResult:
    """Every non-mutating Jira check the Worker startup requires."""
    verify_site_and_cloud(
        site_client, scoped_client, site_url=site_url, cloud_id=cloud_id
    )
    identity = resolve_identity(scoped_client)
    project = resolve_project(scoped_client, project_key=project_key)
    check_project_permissions(scoped_client, project_key=project.key)
    return JiraStartupResult(
        identity=identity, project=project, site_url=site_url, cloud_id=cloud_id
    )


__all__ = [
    "REQUIRED_PERMISSIONS",
    "JiraHttp",
    "JiraIdentity",
    "JiraProject",
    "JiraStartupResult",
    "StartupCheckFailed",
    "check_project_permissions",
    "resolve_identity",
    "resolve_project",
    "run_jira_startup_checks",
    "scoped_base",
    "verify_site_and_cloud",
]
