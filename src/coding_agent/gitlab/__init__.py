"""The GitLab Self-Managed Code Host surface."""

from coding_agent.gitlab.client import GitLabClient
from coding_agent.gitlab.startup import (
    GitLabIdentity,
    GitLabProject,
    GitLabStartupResult,
    canonical_gitlab_instance_url,
    check_issue_access,
    merge_close_notices,
    resolve_gitlab_instance_url,
    run_gitlab_startup_checks,
    verify_git_remote_against_instance,
)

__all__ = [
    "GitLabClient",
    "GitLabIdentity",
    "GitLabProject",
    "GitLabStartupResult",
    "canonical_gitlab_instance_url",
    "check_issue_access",
    "merge_close_notices",
    "resolve_gitlab_instance_url",
    "run_gitlab_startup_checks",
    "verify_git_remote_against_instance",
]
