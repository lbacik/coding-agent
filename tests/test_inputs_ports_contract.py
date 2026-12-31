"""The port boundary contract: AgentIdentityPort / InputPort / IssueTrackerPort / CodeHostPort.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (Workflow
Inputs and selection), §6 (the Claim), §7 (Gates and the base-branch tip),
§10.5 (the pull-request-to-issue link line), §10.4 (the workflows path
authorship refusal), §14 (Effect Intent receipts and the neutral failure
taxonomy) and §18 (per-port identity; the two structural abstentions: no
port applies a Selection Label and none edits an input's title or body).

Row ids: INP-1 … INP-20, OP-14 (with S7b), REC-22.

This suite pins the boundary the split established, not the flows the
step-tracker contract suite already covers over fake and recorded GitHub
fixtures: the exact operation set of each port, the ``pull_requests``
facet, ``delivery_reference`` and the ``CodeHostProfile`` facts, the
neutral-error translation at the adapter boundary, and the two
no-leak rules (no ``coding_agent.github`` import and no ``GitHubClient``
type outside the adapter modules; no GitHub host literal in core
runtime code). There is no combined port: the runtime threads the narrow
port each call site needs, and one production object serves them all.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import requests
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    PROJECT_ID,
    PROJECT_PATH,
    FakeGitLabClient,
    FakeGitLabResponse,
    make_gitlab_code_host,
    seeded_gitlab_client,
)
from support.fake_step_tracker import FakeStepTracker

from coding_agent.github.client import DEFAULT_BASE_URL, GitHubClient
from coding_agent.gitlab.client import GitLabClient
from coding_agent.inputs import github as github_adapter
from coding_agent.inputs import gitlab_tracker as gitlab_tracker_adapter
from coding_agent.inputs import jira as jira_adapter
from coding_agent.inputs.claim import claim_marker_for
from coding_agent.inputs.errors import (
    CredentialFailure,
    InputError,
    InputNotFound,
    PermissionRefusal,
    StepTrackerError,
)
from coding_agent.inputs.github import GitHubStepTracker
from coding_agent.inputs.gitlab_host import (
    GitLabCodeHost,
    MergeRequestDependenciesWarningState,
)
from coding_agent.inputs.gitlab_tracker import GitLabTracker
from coding_agent.inputs.jira import JiraTracker
from coding_agent.inputs.port import (
    AgentIdentityPort,
    CiActionsJob,
    CiCommitStatus,
    CodeHostPort,
    InputPort,
    IssueTrackerPort,
    TrackedInput,
)
from coding_agent.inputs.profile import (
    GITHUB_PROFILE,
    WORKFLOWS_PATH_PREFIX,
    WORKFLOWS_PATH_ROOT,
    CodeHostProfile,
)
from coding_agent.inputs.selection import exclusion_reason
from coding_agent.jira.client import JiraClient

TEST_BASE_URL = "https://api.github.test"


AGENT_IDENTITY_PORT_OPS = frozenset(
    {
        "target_repo",
        "agent_login",
        "agent_id",
        "fetch_agent_identity",
        "fetch_repository_owner_id",
    }
)
"""The Agent Identity every port carries (§2.1, §14, §18)."""

INPUT_PORT_OPS = frozenset(
    {
        "target_repo",
        "agent_login",
        "agent_id",
        "fetch_agent_identity",
        "fetch_repository_owner_id",
        "fetch_input",
        "list_issue_candidates",
        "list_pull_request_candidates",
        "read_labeled_event",
        "has_open_blocker",
        "assign_input",
        "unassign_input",
        "format_marker",
        "handoff_record_version",
        "post_claim_comment",
        "list_comments",
        "find_comment_by_marker",
        "find_comments_by_body_marker",
        "delete_comment",
        "post_comment",
        "remove_label",
        "add_labels",
    }
)
"""Every operation ``InputPort`` expresses (INP-1 … INP-13, INP-19, INP-20)."""

ISSUE_TRACKER_PORT_OPS = frozenset(INPUT_PORT_OPS | {"delivery_reference"})
"""``InputPort`` plus the pull-request-to-issue link line (INP-14)."""

CODE_HOST_PORT_OPS = frozenset(
    ISSUE_TRACKER_PORT_OPS
    | {
        "profile",
        "pull_requests",
        "fetch_base_tip",
        "list_closing_issue_references",
        "list_open_pull_requests",
        "publish_review",
        "list_reviews",
        "find_review_by_marker",
        "open_pull_request",
        "find_pull_request",
        "fetch_pull_request",
        "find_delivery_pull_request",
        "fetch_auto_merge",
        "enable_auto_merge",
        "auto_merge_disabled_by_other",
        "fetch_base_conflict",
        "list_ci_actions_jobs",
        "list_ci_commit_statuses",
        "fetch_ci_job_log",
    }
)
"""``IssueTrackerPort`` plus the repository-host delivery operations (INP-15 … INP-18, INP-22, OP-14, OP-27 … OP-31, REC-22)."""

FORBIDDEN_PORT_OPS = frozenset(
    {
        "apply_selection_label",
        "add_selection_label",
        "remove_selection_label",
        "set_title",
        "update_title",
        "edit_title",
        "set_body",
        "update_body",
        "edit_body",
    }
)
"""Writes the §18 structural abstentions forbid: no port may express them."""


def _port_ops(port: type) -> frozenset[str]:
    """The public operation names a port Protocol declares."""
    return frozenset(name for name in dir(port) if not name.startswith("_"))


def _make_adapter() -> GitHubStepTracker:
    """The GitHub adapter over no network: the constructor performs no I/O."""
    return GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient("github_pat_testtoken", base_url=TEST_BASE_URL),
        agent_login="coding-agent",
        agent_id=1001,
    )


def test_agent_identity_port_exposes_only_the_agent_identity() -> None:
    """§2.1, §14, §18: ``AgentIdentityPort`` is exactly its 5 operations."""
    assert _port_ops(AgentIdentityPort) == AGENT_IDENTITY_PORT_OPS


def test_input_port_exposes_exactly_the_claimable_input_operations() -> None:
    """INP-1 … INP-13, INP-19, INP-20: ``InputPort`` is exactly its 22 operations."""
    assert _port_ops(InputPort) == INPUT_PORT_OPS
    assert AgentIdentityPort in InputPort.__mro__


def test_issue_tracker_port_adds_only_the_delivery_reference() -> None:
    """INP-14: ``IssueTrackerPort`` is ``InputPort`` plus ``delivery_reference``."""
    assert _port_ops(IssueTrackerPort) == ISSUE_TRACKER_PORT_OPS
    assert InputPort in IssueTrackerPort.__mro__


def test_code_host_port_adds_only_the_repository_operations() -> None:
    """INP-15 … INP-18, INP-22, OP-14, OP-27 … OP-31, REC-22: ``CodeHostPort`` is the tracker port plus delivery."""
    assert _port_ops(CodeHostPort) == CODE_HOST_PORT_OPS
    assert IssueTrackerPort in CodeHostPort.__mro__


def test_no_port_can_apply_a_selection_label_or_edit_title_or_body() -> None:
    """§18: the abstentions hold structurally, on every port."""
    for port in (AgentIdentityPort, InputPort, IssueTrackerPort, CodeHostPort):
        assert _port_ops(port).isdisjoint(FORBIDDEN_PORT_OPS)


PORT_PROPERTIES = frozenset(
    {
        "target_repo",
        "agent_login",
        "agent_id",
        "profile",
        "pull_requests",
        "handoff_record_version",
    }
)
"""Port members exposed as properties rather than methods."""


def _assert_serves_all_ports(servant: object) -> None:
    """Every port operation is present: methods callable, properties readable."""
    for operation in CODE_HOST_PORT_OPS:
        assert hasattr(servant, operation), operation
        if operation not in PORT_PROPERTIES:
            assert callable(getattr(servant, operation, None)), operation


def test_fake_serves_every_port() -> None:
    """The fake implements every operation of every port (INP-1 … INP-22, OP-14, OP-27 … OP-31)."""
    fake = FakeStepTracker()
    _assert_serves_all_ports(fake)
    assert _port_ops(type(fake)).isdisjoint(FORBIDDEN_PORT_OPS)
    assert isinstance(fake.profile, CodeHostProfile)


def test_adapter_serves_every_port() -> None:
    """The GitHub adapter implements every operation of every port."""
    adapter = _make_adapter()
    _assert_serves_all_ports(adapter)
    for operation in FORBIDDEN_PORT_OPS:
        assert not hasattr(adapter, operation), operation
    assert isinstance(adapter.profile, CodeHostProfile)


def test_pull_requests_facet_is_the_input_port_for_pull_request_workflows() -> None:
    """``CodeHostPort.pull_requests`` reuses ``InputPort`` (§5, pull-request Workflows)."""
    fake = FakeStepTracker()
    assert fake.pull_requests is fake
    adapter = _make_adapter()
    assert adapter.pull_requests is adapter
    for facet in (fake.pull_requests, adapter.pull_requests):
        for operation in INPUT_PORT_OPS:
            assert hasattr(facet, operation), operation
            if operation not in PORT_PROPERTIES:
                assert callable(getattr(facet, operation, None)), operation


def test_github_profile_carries_todays_host_facts() -> None:
    """The profile value holds every fact runtime code used to hard-code."""
    assert GITHUB_PROFILE.host_label == "GitHub"
    assert GITHUB_PROFILE.base_url == "https://github.com"
    assert GITHUB_PROFILE.max_body_chars == 65_536
    assert GITHUB_PROFILE.workflows_path_prefix == ".github/workflows/"
    assert GITHUB_PROFILE.workflows_path_root == ".github/workflows"
    assert GITHUB_PROFILE.closing_keyword == "Closes"
    assert GITHUB_PROFILE.non_closing_keyword == "Part of"
    assert GITHUB_PROFILE.marker_fence_open == "<!--"
    assert GITHUB_PROFILE.marker_fence_close == "-->"


def test_delivery_reference_renders_through_the_profile() -> None:
    """INP-14: core passes the semantic reference; the profile formats the line."""
    assert GITHUB_PROFILE.delivery_reference("30") == "Closes #30"
    assert GITHUB_PROFILE.delivery_reference("30", draft=True) == "Part of #30"


def test_fake_and_adapter_agree_on_the_delivery_reference() -> None:
    """INP-14: both sides compose the link line through the same profile."""
    fake = FakeStepTracker()
    adapter = _make_adapter()
    assert fake.profile is GITHUB_PROFILE
    assert adapter.profile is GITHUB_PROFILE
    assert fake.delivery_reference("30") == "Closes #30"
    assert adapter.delivery_reference("30") == "Closes #30"
    assert fake.delivery_reference("30", draft=True) == "Part of #30"
    assert adapter.delivery_reference("30", draft=True) == "Part of #30"


def test_second_vendor_is_a_second_profile_value() -> None:
    """A second vendor is a second value: the keyword lives in the profile."""
    other = CodeHostProfile(
        host_label="Example",
        base_url="https://example.test",
        max_body_chars=1024,
        workflows_path_prefix=".workflows/",
        workflows_path_root=".workflows",
        closing_keyword="Fixes",
        non_closing_keyword="Refs",
    )
    assert other.delivery_reference("30") == "Fixes #30"
    assert other.delivery_reference("30", draft=True) == "Refs #30"
    fake = FakeStepTracker(profile=other)
    assert fake.delivery_reference("30") == "Fixes #30"


def test_profile_repository_url_and_workflows_predicate() -> None:
    """The clone URL and the §10.4 authorship scan read the profile, not literals."""
    assert GITHUB_PROFILE.repository_url("octocat", "sandbox") == (
        "https://github.com/octocat/sandbox.git"
    )
    assert GITHUB_PROFILE.is_workflows_path(".github/workflows")
    assert GITHUB_PROFILE.is_workflows_path(".github/workflows/ci.yaml")
    assert not GITHUB_PROFILE.is_workflows_path("src/coding_agent/runtime/git.py")


def test_production_factory_hides_the_concrete_client_type() -> None:
    """Core startup passes the token; only the adapter names ``GitHubClient``."""
    tracker = github_adapter.make_step_tracker(
        owner="octocat",
        repo="sandbox",
        token="github_pat_testtoken",
        agent_login="coding-agent",
        agent_id=1001,
        base_url=TEST_BASE_URL,
    )
    assert tracker.target_repo == "octocat/sandbox"
    assert tracker.agent_login == "coding-agent"
    assert tracker.profile is GITHUB_PROFILE


def test_adapter_failures_are_neutral_types_by_inheritance() -> None:
    """§14.4: adapter errors subclass the inputs taxonomy, so core catches neutrally."""
    from coding_agent.github.errors import (
        CredentialFailure as GitHubCredentialFailure,
    )
    from coding_agent.github.errors import (
        GitHubFailure,
    )
    from coding_agent.github.errors import (
        PermissionRefusal as GitHubPermissionRefusal,
    )
    from coding_agent.github.errors import (
        RateLimitExhausted as GitHubRateLimitExhausted,
    )
    from coding_agent.inputs.errors import (
        RateLimitExhausted as NeutralRateLimitExhausted,
    )
    from coding_agent.inputs.github import StepTrackerError

    assert issubclass(GitHubFailure, InputError)
    assert issubclass(GitHubCredentialFailure, CredentialFailure)
    assert issubclass(GitHubPermissionRefusal, PermissionRefusal)
    assert issubclass(GitHubRateLimitExhausted, NeutralRateLimitExhausted)
    assert issubclass(StepTrackerError, InputError)


def test_adapter_permission_refusal_is_caught_as_the_neutral_type(
    requests_mock: Any,
) -> None:
    """A 403 the rate headers do not explain raises neutral ``PermissionRefusal``."""
    adapter = _make_adapter()
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/30",
        status_code=403,
        headers={"x-ratelimit-remaining": "10"},
        json={"message": "refused"},
    )
    with pytest.raises(PermissionRefusal):
        adapter.fetch_input(30, "issue")
    with pytest.raises(InputError):
        adapter.fetch_input(30, "issue")


def test_adapter_transient_write_failure_is_caught_as_neutral_input_error(
    requests_mock: Any,
) -> None:
    """§14.4: a 5xx comment write raises a transient neutral ``InputError``."""
    adapter = _make_adapter()
    requests_mock.post(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/30/comments",
        status_code=500,
        json={"message": "boom"},
    )
    with pytest.raises(InputError) as exc_info:
        adapter.post_claim_comment(
            30, "issue", "a body", claim_marker_for("implement#30/1")
        )
    assert exc_info.value.transient is True
    assert exc_info.value.failure_class == "github"


def test_adapter_absent_profile_read_is_neutral_not_found(
    requests_mock: Any,
) -> None:
    """The deferred profile read reports absence as neutral ``InputNotFound``."""
    requests_mock.get(
        f"{DEFAULT_BASE_URL}/repos/octocat/sandbox/contents/profile.md?ref=main",
        status_code=404,
        json={"message": "Not Found"},
    )
    with pytest.raises(InputNotFound):
        github_adapter.read_text_at_revision(
            token="github_pat_testtoken",
            owner="octocat",
            repo="sandbox",
            path="profile.md",
            ref="main",
        )


_SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "coding_agent"
"""The packaged source this boundary test walks."""

_ADAPTER_FILES = frozenset(
    {
        _SRC_ROOT / "github" / "__init__.py",
        _SRC_ROOT / "github" / "client.py",
        _SRC_ROOT / "github" / "errors.py",
        _SRC_ROOT / "github" / "issues.py",
        _SRC_ROOT / "inputs" / "github.py",
        _SRC_ROOT / "jira" / "__init__.py",
        _SRC_ROOT / "jira" / "client.py",
        _SRC_ROOT / "jira" / "errors.py",
        _SRC_ROOT / "inputs" / "jira.py",
    }
)
"""Every module allowed to name the GitHub/Jira client, errors or API modules."""

_GITHUB_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+coding_agent\.github\b|import\s+coding_agent\.github\b)"
)
_JIRA_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+coding_agent\.jira\b|import\s+coding_agent\.jira\b)"
)
_CLIENT_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+\S+\s+import\s+[^\n]*|import\s+[^\n]*)\bGitHubClient\b"
)
_JIRA_CLIENT_IMPORT_RE = re.compile(
    r"^\s*(?:from\s+\S+\s+import\s+[^\n]*|import\s+[^\n]*)\bJiraClient\b"
)
_HOST_LITERAL_RE = re.compile(r"atlassian", re.IGNORECASE)


def _python_files() -> list[Path]:
    return sorted(_SRC_ROOT.rglob("*.py"))


def test_no_module_outside_the_adapters_imports_the_github_modules() -> None:
    """The port boundary: core never imports ``coding_agent.github``."""
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path not in _ADAPTER_FILES
        and any(
            _GITHUB_IMPORT_RE.match(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert offenders == []


def test_core_startup_never_names_the_concrete_client_type() -> None:
    """Adapter-owned startup: only the adapters name ``GitHubClient``."""
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path not in _ADAPTER_FILES
        and any(
            _CLIENT_IMPORT_RE.match(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert offenders == []


def test_closing_keyword_literal_lives_only_in_the_profile() -> None:
    """Core never emits vendor link text: ``Closes #`` is a profile literal."""
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path != _SRC_ROOT / "inputs" / "profile.py"
        and "Closes #" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_marker_construction_lives_only_in_the_marker_module() -> None:
    """The Attempt Marker has one construction site: ``inputs/marker.py``.

    The vendor-neutral structured marker renders today's HTML comment line
    there, byte-identical to every receipt written before it; the GitHub
    adapter delegates through its own ``format_marker``. The bare
    ``coding-agent attempt=`` fragment in ``inputs/comments.py`` is the
    Claim-time read-back parse, which stays core-owned by design.
    """
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path != _SRC_ROOT / "inputs" / "marker.py"
        and "<!-- coding-agent attempt=" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
    adapter = (_SRC_ROOT / "inputs" / "github.py").read_text(encoding="utf-8")
    assert "from coding_agent.inputs.marker import format_attempt_marker" in adapter


def test_workflows_paths_have_a_single_definition() -> None:
    """The duplicated ``.github/workflows/`` constants collapsed to the profile."""
    definitions = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if "WORKFLOWS_PATH_PREFIX = " in path.read_text(encoding="utf-8")
    ]
    assert definitions == ["src/coding_agent/inputs/profile.py"]
    from coding_agent.runtime import git as runtime_git
    from coding_agent.runtime import step_operations

    assert runtime_git.WORKFLOWS_PATH_PREFIX == WORKFLOWS_PATH_PREFIX
    assert runtime_git.WORKFLOWS_PATH_ROOT == WORKFLOWS_PATH_ROOT
    assert step_operations.WORKFLOWS_PATH_PREFIX == WORKFLOWS_PATH_PREFIX
    assert step_operations.WORKFLOWS_PATH_ROOT == WORKFLOWS_PATH_ROOT
    assert WORKFLOWS_PATH_PREFIX == GITHUB_PROFILE.workflows_path_prefix
    assert WORKFLOWS_PATH_ROOT == GITHUB_PROFILE.workflows_path_root


def test_body_limit_literal_lives_only_in_the_profile() -> None:
    """No second body-size literal: the alias reads the profile value."""
    from coding_agent.runtime.step_publication import GITHUB_BODY_CHAR_LIMIT

    assert GITHUB_BODY_CHAR_LIMIT == GITHUB_PROFILE.max_body_chars
    underscored = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path != _SRC_ROOT / "inputs" / "profile.py"
        and "65_536" in path.read_text(encoding="utf-8")
    ]
    assert underscored == []
    bare = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path
        not in {
            _SRC_ROOT / "inputs" / "profile.py",
            _SRC_ROOT / "operator" / "archive.py",
        }
        and "65536" in path.read_text(encoding="utf-8")
    ]
    assert bare == []


TEST_JIRA_BASE_URL = "https://jira.test"


def _make_jira_adapter() -> JiraTracker:
    """The Jira adapter over no network: the constructor performs no I/O."""
    return JiraTracker(
        project="PROJ",
        client=JiraClient("jira-token-secret", base_url=TEST_JIRA_BASE_URL),
        agent_login="Agent Display",
        account_id="agent-acct-1",
    )


def test_jira_adapter_serves_the_issue_tracker_port_only() -> None:
    """INP-14: the Jira adapter serves ``IssueTrackerPort``, never the code host."""
    adapter = _make_jira_adapter()
    assert isinstance(adapter, JiraTracker)
    for operation in ISSUE_TRACKER_PORT_OPS:
        assert hasattr(adapter, operation), operation
        if operation not in PORT_PROPERTIES:
            assert callable(getattr(adapter, operation, None)), operation
    for operation in CODE_HOST_PORT_OPS - ISSUE_TRACKER_PORT_OPS:
        assert not hasattr(adapter, operation), operation
    for operation in FORBIDDEN_PORT_OPS:
        assert not hasattr(adapter, operation), operation


def test_jira_delivery_reference_is_link_by_key_only(
    requests_mock: Any,
) -> None:
    """INP-14, ADR 0038: the Jira key link; draft ignored; delivery writes nothing."""
    adapter = _make_jira_adapter()
    assert adapter.delivery_reference("42") == "PROJ-42"
    assert adapter.delivery_reference("42", draft=True) == "PROJ-42"
    assert adapter.delivery_reference("PROJ-42") == "PROJ-42"
    assert requests_mock.request_history == []


def test_jira_format_marker_uses_no_github_html() -> None:
    """§14.1: the Jira marker line is human-readable, never the HTML fence."""
    from coding_agent.inputs.marker import AttemptMarker

    marker = AttemptMarker(
        attempt="implement#42/1",
        kind="post-comment",
        step="process",
        execution_number=1,
        ordinal=0,
    )
    rendered = _make_jira_adapter().format_marker(marker)
    assert "<!--" not in rendered
    assert "coding-agent attempt=" not in rendered
    assert "attempt=implement#42/1" in rendered


def test_jira_production_factory_hides_the_concrete_client_type() -> None:
    """Core startup passes the token; only the adapter names ``JiraClient``."""
    tracker = jira_adapter.make_issue_tracker(
        project="PROJ",
        base_url=TEST_JIRA_BASE_URL,
        email="agent@example.test",
        token="jira-token-secret",
        agent_login="Agent Display",
        account_id="agent-acct-1",
    )
    assert tracker.target_repo == "PROJ"
    assert tracker.agent_login == "Agent Display"


def test_jira_adapter_permission_refusal_is_caught_as_the_neutral_type(
    requests_mock: Any,
) -> None:
    """A permission-shaped 403 raises neutral ``PermissionRefusal`` (``jira``)."""
    adapter = _make_jira_adapter()
    requests_mock.get(
        f"{TEST_JIRA_BASE_URL}/rest/api/3/issue/PROJ-42",
        status_code=403,
        json={"errorMessages": ["Forbidden"]},
    )
    with pytest.raises(PermissionRefusal):
        adapter.fetch_input(42, "issue")
    with pytest.raises(InputError):
        adapter.fetch_input(42, "issue")


def test_jira_adapter_transient_write_failure_is_caught_as_neutral_input_error(
    requests_mock: Any,
) -> None:
    """§14.4: a 5xx comment write raises a transient neutral ``InputError`` (``jira``)."""
    adapter = _make_jira_adapter()
    requests_mock.post(
        f"{TEST_JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment",
        status_code=500,
        json={"errorMessages": ["boom"]},
    )
    with pytest.raises(InputError) as exc_info:
        adapter.post_claim_comment(
            42, "issue", "a body", claim_marker_for("implement#42/1")
        )
    assert exc_info.value.transient is True
    assert exc_info.value.failure_class == "jira"


TEST_GITLAB_BASE_URL = "https://gitlab.example.test/api/v4"


def _make_gitlab_adapter() -> GitLabTracker:
    """The GitLab tracker over its production client type (no network)."""
    return GitLabTracker(
        project_path="group/project",
        project_id=77,
        instance_url="https://gitlab.example.test",
        client=GitLabClient("gitlab-token-secret", base_url=TEST_GITLAB_BASE_URL),
        agent_login="coding-agent",
        agent_id=1001,
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
    )


def test_gitlab_adapter_serves_the_issue_tracker_port_only() -> None:
    """INP-14: the GitLab tracker serves ``IssueTrackerPort``, never the code host."""
    adapter = _make_gitlab_adapter()
    assert isinstance(adapter, GitLabTracker)
    for operation in ISSUE_TRACKER_PORT_OPS:
        assert hasattr(adapter, operation), operation
        if operation not in PORT_PROPERTIES:
            assert callable(getattr(adapter, operation, None)), operation
    for operation in CODE_HOST_PORT_OPS - ISSUE_TRACKER_PORT_OPS:
        assert not hasattr(adapter, operation), operation
    for operation in FORBIDDEN_PORT_OPS:
        assert not hasattr(adapter, operation), operation


def test_gitlab_delivery_reference_renders_through_the_profile() -> None:
    """INP-14: the closing link line renders through the host profile."""
    adapter = _make_gitlab_adapter()
    assert adapter.delivery_reference("42") == "Closes #42"
    assert adapter.delivery_reference("42", draft=True) == "Part of #42"


def test_gitlab_production_factory_hides_the_concrete_client_type() -> None:
    """Core startup passes the token; only the adapter names ``GitLabClient``."""
    tracker = gitlab_tracker_adapter.make_gitlab_tracker(
        project_path="group/project",
        project_id=77,
        instance_url="https://gitlab.example.test",
        token="gitlab-token-secret",
        agent_login="coding-agent",
        agent_id=1001,
    )
    assert tracker.target_repo == "group/project"
    assert tracker.agent_login == "coding-agent"


def test_gitlab_adapter_permission_refusal_is_caught_as_the_neutral_type(
    requests_mock: Any,
) -> None:
    """A permission-shaped 403 raises neutral ``PermissionRefusal`` (``gitlab``)."""
    adapter = _make_gitlab_adapter()
    requests_mock.get(
        f"{TEST_GITLAB_BASE_URL}/projects/77/issues/42",
        status_code=403,
        json={"message": "Forbidden"},
    )
    with pytest.raises(PermissionRefusal):
        adapter.fetch_input(42, "issue")
    with pytest.raises(InputError):
        adapter.fetch_input(42, "issue")


def test_gitlab_adapter_transient_write_failure_is_caught_as_neutral_input_error(
    requests_mock: Any,
) -> None:
    """§14.4: a 5xx note write raises a transient neutral ``InputError`` (``gitlab``)."""
    adapter = _make_gitlab_adapter()
    requests_mock.post(
        f"{TEST_GITLAB_BASE_URL}/projects/77/issues/42/notes",
        status_code=500,
        json={"message": "boom"},
    )
    with pytest.raises(InputError) as exc_info:
        adapter.post_claim_comment(
            42, "issue", "a body", claim_marker_for("implement#42/1")
        )
    assert exc_info.value.transient is True
    assert exc_info.value.failure_class == "gitlab"


def test_no_module_outside_the_adapters_imports_the_jira_modules() -> None:
    """The port boundary: core never imports ``coding_agent.jira``."""
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path not in _ADAPTER_FILES
        and any(
            _JIRA_IMPORT_RE.match(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert offenders == []


def test_core_startup_never_names_the_jira_client_type() -> None:
    """Adapter-owned transport: only the adapters name ``JiraClient``."""
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path not in _ADAPTER_FILES
        and any(
            _JIRA_CLIENT_IMPORT_RE.match(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert offenders == []


def test_jira_host_literal_lives_only_in_the_adapter() -> None:
    """Core never names the Jira host: no ``atlassian`` literal outside the adapter."""
    offenders = [
        str(path.relative_to(_SRC_ROOT.parent.parent))
        for path in _python_files()
        if path
        not in {
            _SRC_ROOT / "jira" / "__init__.py",
            _SRC_ROOT / "jira" / "client.py",
            _SRC_ROOT / "jira" / "errors.py",
            _SRC_ROOT / "jira" / "startup.py",
            _SRC_ROOT / "inputs" / "jira.py",
        }
        and _HOST_LITERAL_RE.search(path.read_text(encoding="utf-8")) is not None
    ]
    assert offenders == []


# --- GitLab Code Host CI Status adapter (ADR 0050) ------------------------------

GL_HEAD = "a" * 40
GL_OTHER_HEAD = "b" * 40


def _make_gitlab_code_host() -> GitLabCodeHost:
    """The GitLab Code Host over its production client type (no network)."""
    return GitLabCodeHost(
        project_path="group/project",
        project_id=77,
        instance_url="https://gitlab.example.test",
        client=GitLabClient("gitlab-token-secret", base_url=TEST_GITLAB_BASE_URL),
        agent_login="coding-agent",
        agent_id=1001,
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
    )


def _ci_pipeline(pipeline_id: int, *, sha: str = GL_HEAD) -> dict[str, Any]:
    return {
        "id": pipeline_id,
        "sha": sha,
        "ref": "main",
        "source": "push",
        "status": "success",
        "web_url": f"https://gitlab.example.test/pipelines/{pipeline_id}",
    }


def _ci_job(
    job_id: int,
    name: str,
    status: str,
    pipeline_id: int,
    *,
    allow_failure: bool = False,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "status": status,
        "allow_failure": allow_failure,
        "web_url": f"https://gitlab.example.test/jobs/{job_id}",
        "pipeline": {"id": pipeline_id},
        "commit": {"id": GL_HEAD},
    }


def _ci_status(
    status_id: int,
    name: str,
    status: str,
    *,
    allow_failure: bool = False,
    sha: str = GL_HEAD,
) -> dict[str, Any]:
    return {
        "id": status_id,
        "name": name,
        "status": status,
        "allow_failure": allow_failure,
        "sha": sha,
        "target_url": f"https://gitlab.example.test/statuses/{status_id}",
        "description": "external",
    }


def _install_gitlab_ci(
    requests_mock: Any,
    *,
    pipelines: list[dict[str, Any]] | None = None,
    child_pipelines: list[dict[str, Any]] | None = None,
    jobs: dict[int, list[dict[str, Any]]] | None = None,
    bridges: dict[int, list[dict[str, Any]]] | None = None,
    statuses: list[dict[str, Any]] | None = None,
    traces: dict[int, str | bytes] | None = None,
) -> None:
    """Register the GitLab CI endpoints for one adapter read (single page)."""
    pipelines = pipelines or []
    child_pipelines = child_pipelines or []
    jobs = jobs or {}
    bridges = bridges or {}
    traces = traces or {}

    def pipelines_callback(request: Any, context: Any) -> str:
        _ = context
        items = (
            child_pipelines
            if request.qs.get("source", [""])[0] == "parent_pipeline"
            else pipelines
        )
        return json.dumps(items)

    def jobs_callback(request: Any, context: Any) -> str:
        _ = context
        pipeline_id = int(request.path.rstrip("/").rsplit("/", 2)[-2])
        return json.dumps(jobs.get(pipeline_id, []))

    def bridges_callback(request: Any, context: Any) -> str:
        _ = context
        pipeline_id = int(request.path.rstrip("/").rsplit("/", 2)[-2])
        return json.dumps(bridges.get(pipeline_id, []))

    def trace_callback(request: Any, context: Any) -> bytes:
        context.headers["Content-Type"] = "text/plain"
        job_id = int(request.path.rstrip("/").rsplit("/", 2)[-2])
        if job_id not in traces:
            context.status_code = 404
            return b""
        trace = traces[job_id]
        return trace if isinstance(trace, bytes) else trace.encode("utf-8")

    base = f"{TEST_GITLAB_BASE_URL}/projects/77"
    requests_mock.get(f"{base}/pipelines", text=pipelines_callback)
    requests_mock.get(re.compile(rf"{re.escape(base)}/pipelines/\d+/jobs"), text=jobs_callback)
    requests_mock.get(re.compile(rf"{re.escape(base)}/pipelines/\d+/bridges"), text=bridges_callback)
    requests_mock.get(
        f"{base}/repository/commits/{GL_HEAD}/statuses", json=statuses or []
    )
    requests_mock.get(re.compile(rf"{re.escape(base)}/jobs/\d+/trace"), content=trace_callback)


def test_gitlab_ci_port_facts_default_raw_status_and_allow_failure() -> None:
    """ADR 0050: the port additions default, so the GitHub adapter is unchanged."""
    job = CiActionsJob(
        job_id=1,
        run_id=2,
        workflow_name="",
        job_name="test",
        status="completed",
        conclusion="success",
        head_sha=GL_HEAD,
        details_url="",
    )
    status = CiCommitStatus(
        context="ext",
        state="success",
        description=None,
        target_url="",
        head_sha=GL_HEAD,
    )
    assert job.raw_status is None and job.allow_failure is None
    assert status.raw_status is None and status.allow_failure is None


def test_gitlab_code_host_jobs_normalise_states_and_latest_attempt(
    requests_mock: Any,
) -> None:
    """ADR 0050: GitLab statuses normalise into the shared classifier vocabulary."""
    _install_gitlab_ci(
        requests_mock,
        pipelines=[_ci_pipeline(5)],
        jobs={
            5: [
                _ci_job(10, "test", "failed", 5),
                _ci_job(11, "test", "success", 5),
                _ci_job(12, "blocked-manual", "manual", 5),
                _ci_job(13, "optional-manual", "manual", 5, allow_failure=True),
                _ci_job(14, "optional-failed", "failed", 5, allow_failure=True),
            ]
        },
    )
    jobs = _make_gitlab_code_host().list_ci_actions_jobs(GL_HEAD)
    by_name = {job.job_name: job for job in jobs}
    assert by_name["test"].job_id == 11
    assert by_name["test"].conclusion == "success"
    assert by_name["test"].status == "completed"
    assert by_name["test"].raw_status == "success"
    assert by_name["test"].allow_failure is False
    assert by_name["test"].workflow_name == ""
    assert by_name["test"].run_id == 5
    assert by_name["blocked-manual"].status == "waiting"
    assert by_name["blocked-manual"].conclusion is None
    assert by_name["blocked-manual"].raw_status == "manual"
    assert by_name["optional-manual"].conclusion == "neutral"
    assert by_name["optional-manual"].allow_failure is True
    assert by_name["optional-failed"].conclusion == "failure"


def test_gitlab_code_host_jobs_latest_pipeline_wins_child_excluded(
    requests_mock: Any,
) -> None:
    """ADR 0050: highest pipeline id wins per job name; child-pipeline jobs never list."""
    _install_gitlab_ci(
        requests_mock,
        pipelines=[_ci_pipeline(5), _ci_pipeline(9)],
        child_pipelines=[_ci_pipeline(6)],
        jobs={
            5: [_ci_job(50, "test", "failed", 5)],
            9: [_ci_job(90, "test", "success", 9)],
            6: [_ci_job(60, "child", "failed", 6)],
        },
    )
    jobs = _make_gitlab_code_host().list_ci_actions_jobs(GL_HEAD)
    assert [(job.job_name, job.job_id) for job in jobs] == [("test", 90)]


def test_gitlab_code_host_statuses_suppress_job_rows_by_identity(
    requests_mock: Any,
) -> None:
    """ADR 0050: same id+name suppresses (incl. child rows); distinct ids count."""
    _install_gitlab_ci(
        requests_mock,
        pipelines=[_ci_pipeline(5)],
        child_pipelines=[_ci_pipeline(6)],
        jobs={
            5: [_ci_job(50, "test", "success", 5)],
            6: [_ci_job(60, "childjob", "success", 6)],
        },
        statuses=[
            _ci_status(50, "test", "failed"),
            _ci_status(60, "childjob", "failed"),
            _ci_status(61, "childjob", "failed"),
            _ci_status(99, "test", "error"),
        ],
    )
    statuses = _make_gitlab_code_host().list_ci_commit_statuses(GL_HEAD)
    by_context = {status.context: status for status in statuses}
    assert set(by_context) == {"test", "childjob"}
    assert by_context["test"].status_id == 99
    assert by_context["test"].state == "error"
    assert by_context["test"].raw_status == "error"
    assert by_context["childjob"].status_id == 61
    assert by_context["childjob"].state == "failure"


def test_gitlab_code_host_status_same_id_different_name_raises(
    requests_mock: Any,
) -> None:
    """ADR 0050: an id match with a different name is malformed, never suppressed."""
    _install_gitlab_ci(
        requests_mock,
        pipelines=[_ci_pipeline(5)],
        jobs={5: [_ci_job(50, "test", "success", 5)]},
        statuses=[_ci_status(50, "other", "failed")],
    )
    with pytest.raises(StepTrackerError):
        _make_gitlab_code_host().list_ci_commit_statuses(GL_HEAD)


def test_gitlab_code_host_status_other_sha_excluded(requests_mock: Any) -> None:
    """ADR 0050: a commit status for another SHA cannot determine this head."""
    _install_gitlab_ci(
        requests_mock,
        statuses=[_ci_status(20, "ext", "failed", sha=GL_OTHER_HEAD)],
    )
    assert _make_gitlab_code_host().list_ci_commit_statuses(GL_HEAD) == []


def test_gitlab_code_host_job_missing_allow_failure_raises(requests_mock: Any) -> None:
    """ADR 0050: a job without a boolean ``allow_failure`` is malformed."""
    job = _ci_job(50, "test", "failed", 5)
    del job["allow_failure"]
    _install_gitlab_ci(
        requests_mock, pipelines=[_ci_pipeline(5)], jobs={5: [job]}
    )
    with pytest.raises(StepTrackerError):
        _make_gitlab_code_host().list_ci_actions_jobs(GL_HEAD)


def test_gitlab_code_host_job_pipeline_mismatch_raises(requests_mock: Any) -> None:
    """ADR 0050: a job whose ``pipeline.id`` is not the requested pipeline is malformed."""
    _install_gitlab_ci(
        requests_mock,
        pipelines=[_ci_pipeline(5)],
        jobs={5: [_ci_job(50, "test", "failed", 999)]},
    )
    with pytest.raises(StepTrackerError):
        _make_gitlab_code_host().list_ci_actions_jobs(GL_HEAD)


def test_gitlab_code_host_non_list_pipelines_body_raises(requests_mock: Any) -> None:
    """ADR 0050: a non-list pipelines body fails closed."""
    requests_mock.get(
        f"{TEST_GITLAB_BASE_URL}/projects/77/pipelines", json={"not": "a list"}
    )
    with pytest.raises(StepTrackerError):
        _make_gitlab_code_host().list_ci_actions_jobs(GL_HEAD)


def test_gitlab_code_host_trace_text_and_404_raises(requests_mock: Any) -> None:
    """ADR 0050: a 200 trace is the log text; a 404 raises (the runtime keeps ``red``)."""
    _install_gitlab_ci(requests_mock, traces={7: "line\n"})
    host = _make_gitlab_code_host()
    assert host.fetch_ci_job_log(7) == "line\n"
    with pytest.raises(StepTrackerError):
        host.fetch_ci_job_log(8)


def test_gitlab_code_host_bridge_from_bridges_endpoint_suppresses_its_status_row(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: a bridge read from ``/bridges`` counts; its status row is suppressed by identity."""
    bridge = _ci_job(51, "deploy", "failed", 5)
    bridge["downstream_pipeline"] = {"id": 999, "status": "failed"}
    _install_gitlab_ci(
        requests_mock,
        pipelines=[_ci_pipeline(5)],
        bridges={5: [bridge]},
        statuses=[_ci_status(51, "deploy", "failed"), _ci_status(52, "deploy", "success")],
    )
    host = _make_gitlab_code_host()
    jobs = host.list_ci_actions_jobs(GL_HEAD)
    assert [(j.job_id, j.job_name, j.conclusion) for j in jobs] == [
        (51, "deploy", "failure")
    ]
    statuses = host.list_ci_commit_statuses(GL_HEAD)
    assert [(s.status_id, s.context, s.state) for s in statuses] == [
        (52, "deploy", "success")
    ]


def test_gitlab_code_host_trace_decoded_utf8_with_replacement(requests_mock: Any) -> None:
    """ADR 0050/#968: traces decode as UTF-8 ignoring charset; invalid bytes are replaced."""
    _install_gitlab_ci(
        requests_mock,
        traces={7: "✗ błąd\n".encode(), 8: b"bad \xff byte\n"},
    )
    host = _make_gitlab_code_host()
    assert host.fetch_ci_job_log(7) == "✗ błąd\n"
    assert host.fetch_ci_job_log(8) == "bad � byte\n"


# --- GitLab merge-request intake (#943) ---

_GITLAB_FOREIGN_MARKER = f"{PROJECT_PATH}#gitlab-foreign-or-unverifiable"


def _gitlab_mr_payload(
    iid: int,
    *,
    labels: tuple[str, ...] = ("agent:review",),
    created_at: str = "2026-10-02T00:00:00Z",
    draft: bool = False,
) -> dict[str, Any]:
    """One opened GitLab merge-request payload (same-project by default)."""
    return {
        "iid": iid,
        "id": 3000 + iid,
        "project_id": PROJECT_ID,
        "source_project_id": PROJECT_ID,
        "target_project_id": PROJECT_ID,
        "source_branch": "feature",
        "target_branch": "main",
        "title": f"mr {iid}",
        "description": "body",
        "state": "opened",
        "author": {"id": 7, "username": "human"},
        "sha": "h" * 40,
        "created_at": created_at,
        "labels": list(labels),
        "assignees": [],
        "draft": draft,
        "work_in_progress": False,
    }


class _MalformedJsonResponse(FakeGitLabResponse):
    """A response whose JSON body cannot be parsed."""

    def json(self) -> Any:
        raise ValueError("not json")


@dataclass
class _OnePerPageGitLabClient(FakeGitLabClient):
    """Fake serving the MR list one entry per page, with scripted headers."""

    page_headers: dict[int, dict[str, str]] = field(default_factory=dict)
    page_overrides: dict[int, FakeGitLabResponse | BaseException] = field(
        default_factory=dict
    )

    def request(self, method: str, path: str, **kwargs: Any) -> FakeGitLabResponse:
        _ = kwargs
        if method == "GET" and "/merge_requests?" in path:
            self.calls.append(f"{method} {path}")
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(path).query))
            page = int(query.get("page", "1"))
            override = self.page_overrides.get(page)
            if isinstance(override, BaseException):
                raise override
            if override is not None:
                return override
            entries = [
                dict(mr)
                for mr in self.merge_requests.values()
                if mr.get("state") == "opened"
            ]
            return FakeGitLabResponse(
                200,
                entries[page - 1 : page],
                headers=dict(self.page_headers.get(page, {})),
            )
        return super().request(method, path, **kwargs)


@dataclass
class _ScriptedBlocksClient(FakeGitLabClient):
    """Fake with scripted ``/blocks`` pages and scripted single-MR GETs (#965)."""

    blocks_response: FakeGitLabResponse | BaseException | None = None
    blocks_page_responses: dict[int, FakeGitLabResponse | BaseException] = field(
        default_factory=dict
    )
    mr_get_responses: list[FakeGitLabResponse | BaseException] = field(
        default_factory=list
    )

    def request(self, method: str, path: str, **kwargs: Any) -> FakeGitLabResponse:
        _ = kwargs
        if method == "GET" and "/merge_requests/31/blocks" in path:
            self.calls.append(f"{method} {path}")
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(path).query))
            page = int(query.get("page", "1"))
            chosen: FakeGitLabResponse | BaseException | None = (
                self.blocks_page_responses.get(page)
                if page in self.blocks_page_responses
                else (self.blocks_response if page == 1 else None)
            )
            if isinstance(chosen, BaseException):
                raise chosen
            if chosen is not None:
                return chosen
            return super().request(method, path, **kwargs)
        if (
            method == "GET"
            and path == f"/projects/{PROJECT_ID}/merge_requests/31"
            and self.mr_get_responses
        ):
            self.calls.append(f"{method} {path}")
            chosen_mr = self.mr_get_responses.pop(0)
            if isinstance(chosen_mr, BaseException):
                raise chosen_mr
            return chosen_mr
        return super().request(method, path, **kwargs)


def _seeded_scripted_blocks_client() -> _ScriptedBlocksClient:
    """A scripted client seeded like ``seeded_gitlab_client`` (MR 31 present)."""
    seeded = seeded_gitlab_client()
    client = _ScriptedBlocksClient(
        project_id=seeded.project_id,
        project_path=seeded.project_path,
        instance_url=seeded.instance_url,
        users=seeded.users,
        issues=seeded.issues,
        notes=seeded.notes,
        mr_notes=seeded.mr_notes,
        label_events=seeded.label_events,
        mr_label_events=seeded.mr_label_events,
        links=seeded.links,
        merge_requests=seeded.merge_requests,
        mr_blocks=seeded.mr_blocks,
        pipelines=seeded.pipelines,
        pipeline_jobs=seeded.pipeline_jobs,
        commit_statuses=seeded.commit_statuses,
        branches=seeded.branches,
    )
    return client


def _missing_endpoint_warnings(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "coding_agent.inputs.gitlab_host"
        and "merge request dependencies" in record.getMessage()
    ]


def _gitlab_mr_exclusion(
    candidate: TrackedInput, *, drafts: str = "exclude", blocker_open: bool = False
) -> str | None:
    """The shared selection guard over a GitLab candidate (#943)."""
    return exclusion_reason(
        candidate,
        selection_label="agent:review",
        label_authorised=True,
        blocker_open=blocker_open,
        claim_in_force=False,
        target_repo=PROJECT_PATH,
        drafts=drafts,
    )


def test_gitlab_mr_candidates_read_second_page_of_a_full_headerless_page() -> None:
    """#943: labelled MR on page 2 appears; open list reads all pages in order."""
    client = seeded_gitlab_client()
    client.merge_requests = {
        iid: _gitlab_mr_payload(iid, labels=())
        for iid in range(1, 101)
    }
    client.merge_requests[101] = _gitlab_mr_payload(
        101, created_at="2026-10-03T00:00:00Z"
    )
    host = make_gitlab_code_host(client)

    candidates = host.list_pull_request_candidates("agent:review")

    assert [candidate.number for candidate in candidates] == [101]
    assert any("page=2" in call for call in client.calls)
    open_mrs = host.list_open_pull_requests()
    assert [mr.number for mr in open_mrs] == list(range(1, 102))


@pytest.mark.parametrize(
    "page_one_headers",
    [
        {"x-next-page": "2"},
        {
            "Link": (
                '<https://gitlab.example.test/api/v4/projects/77/merge_requests'
                '?page=2&per_page=100>; rel="next"'
            )
        },
        {
            "x-next-page": "2",
            "Link": (
                '<https://gitlab.example.test/api/v4/projects/77/merge_requests'
                '?page=2&per_page=100>; rel="next", '
                '<https://gitlab.example.test/api/v4/projects/77/merge_requests'
                '?page=2&per_page=100>; rel="last"'
            ),
        },
    ],
)
def test_gitlab_mr_list_follows_next_indicator_on_short_page_without_total(
    page_one_headers: dict[str, str],
) -> None:
    """#943: a short page with a next indicator (and no x-total) is followed."""
    client = _OnePerPageGitLabClient()
    client.merge_requests = {
        41: _gitlab_mr_payload(41, created_at="2026-10-02T00:00:00Z"),
        42: _gitlab_mr_payload(42, created_at="2026-10-03T00:00:00Z"),
    }
    client.page_headers = {1: page_one_headers}
    host = make_gitlab_code_host(client)

    candidates = host.list_pull_request_candidates("agent:review")

    assert [candidate.number for candidate in candidates] == [41, 42]
    assert [mr.number for mr in host.list_open_pull_requests()] == [41, 42]


def test_gitlab_mr_list_empty_next_page_header_ends_a_short_page() -> None:
    """#943: an empty x-next-page is no indicator, so a short page ends the list."""
    client = _OnePerPageGitLabClient()
    client.merge_requests = {
        41: _gitlab_mr_payload(41),
        42: _gitlab_mr_payload(42, created_at="2026-10-03T00:00:00Z"),
    }
    client.page_headers = {1: {"x-next-page": ""}}
    host = make_gitlab_code_host(client)

    candidates = host.list_pull_request_candidates("agent:review")

    assert [candidate.number for candidate in candidates] == [41]


@pytest.mark.parametrize(
    "page_one_headers",
    [
        {"x-next-page": "3"},
        {"x-next-page": "1"},
        {
            "x-next-page": "2",
            "Link": (
                '<https://gitlab.example.test/api/v4/projects/77/merge_requests'
                '?page=3&per_page=100>; rel="next"'
            ),
        },
        {"x-next-page": "soon"},
    ],
)
def test_gitlab_mr_list_conflicting_next_page_indicators_raise(
    page_one_headers: dict[str, str],
) -> None:
    """#943: next-page indicators must agree and advance by exactly one page."""
    client = _OnePerPageGitLabClient()
    client.merge_requests = {41: _gitlab_mr_payload(41)}
    client.page_headers = {1: page_one_headers}
    host = make_gitlab_code_host(client)

    with pytest.raises(StepTrackerError) as exc_info:
        host.list_pull_request_candidates("agent:review")
    assert exc_info.value.failure_class == "gitlab"


@pytest.mark.parametrize(
    "page_two",
    [
        FakeGitLabResponse(404, {"message": "gone"}),
        _MalformedJsonResponse(200, None),
        FakeGitLabResponse(200, {"not": "a list"}),
        FakeGitLabResponse(200, ["not-a-mapping"]),
    ],
)
def test_gitlab_mr_list_failed_later_page_raises_without_partial_result(
    page_two: FakeGitLabResponse,
) -> None:
    """#943: a failed/malformed later page fails the whole read."""
    client = _OnePerPageGitLabClient()
    client.merge_requests = {
        41: _gitlab_mr_payload(41),
        42: _gitlab_mr_payload(42, created_at="2026-10-03T00:00:00Z"),
    }
    client.page_headers = {1: {"x-next-page": "2"}}
    client.page_overrides = {2: page_two}
    host = make_gitlab_code_host(client)

    with pytest.raises(StepTrackerError):
        host.list_pull_request_candidates("agent:review")
    with pytest.raises(StepTrackerError):
        host.list_open_pull_requests()


def _open_mr_host_with(payload: dict[str, Any]) -> Any:
    """A host whose MR list page is exactly ``payload`` (no state filtering)."""
    client = _OnePerPageGitLabClient()
    client.merge_requests = {41: payload}
    client.page_overrides = {1: FakeGitLabResponse(200, [dict(payload)])}
    return make_gitlab_code_host(client)


@pytest.mark.parametrize(
    "mutate",
    [
        "bool-iid",
        "string-iid",
        "missing-state",
        "non-string-state",
        "unknown-state",
        "missing-description",
        "non-string-description",
        "missing-author",
        "non-dict-author",
        "missing-author-id",
        "bool-author-id",
        "string-author-id",
        "missing-username",
        "non-string-username",
        "missing-source-project",
        "bool-source-project",
        "string-target-project",
        "missing-target-project",
    ],
)
def test_gitlab_open_mr_list_malformed_entry_raises_whole_read(
    mutate: str,
) -> None:
    """#996: a malformed open-MR entry fails the whole read, never a partial list."""
    payload = _gitlab_mr_payload(41)
    if mutate == "bool-iid":
        payload["iid"] = True
    elif mutate == "string-iid":
        payload["iid"] = "41"
    elif mutate == "missing-state":
        del payload["state"]
    elif mutate == "non-string-state":
        payload["state"] = 42
    elif mutate == "unknown-state":
        payload["state"] = "reopened"
    elif mutate == "missing-description":
        del payload["description"]
    elif mutate == "non-string-description":
        payload["description"] = 42
    elif mutate == "missing-author":
        del payload["author"]
    elif mutate == "non-dict-author":
        payload["author"] = "human"
    elif mutate == "missing-author-id":
        payload["author"] = {"username": "human"}
    elif mutate == "bool-author-id":
        payload["author"] = {"id": True, "username": "human"}
    elif mutate == "string-author-id":
        payload["author"] = {"id": "7", "username": "human"}
    elif mutate == "missing-username":
        payload["author"] = {"id": 7}
    elif mutate == "non-string-username":
        payload["author"] = {"id": 7, "username": 7}
    elif mutate == "missing-source-project":
        del payload["source_project_id"]
    elif mutate == "bool-source-project":
        payload["source_project_id"] = True
    elif mutate == "string-target-project":
        payload["target_project_id"] = "77"
    elif mutate == "missing-target-project":
        del payload["target_project_id"]
    host = _open_mr_host_with(payload)

    with pytest.raises(StepTrackerError) as exc_info:
        host.list_open_pull_requests()

    assert exc_info.value.failure_class == "gitlab"


@pytest.mark.parametrize("state", ["opened", "closed", "merged"])
def test_gitlab_open_mr_list_accepts_valid_states_and_null_description(
    state: str,
) -> None:
    """#996: explicit null description normalises; closed/merged are valid."""
    payload = _gitlab_mr_payload(41)
    payload["state"] = state
    payload["description"] = None
    host = _open_mr_host_with(payload)

    (tracked,) = host.list_open_pull_requests()

    assert tracked.body == ""
    assert tracked.is_open is (state == "opened")
    assert tracked.merged is (state == "merged")


def test_gitlab_open_mr_lookup_matches_on_the_second_page() -> None:
    """#996: a matching MR beyond a 100-entry first page still skips."""
    from coding_agent.inputs.selection import open_agent_pr_for_issue

    client = seeded_gitlab_client()
    client.merge_requests = {
        iid: _gitlab_mr_payload(iid, labels=()) for iid in range(1, 101)
    }
    matching = _gitlab_mr_payload(101, labels=())
    matching["author"] = {"id": AGENT_ID, "username": AGENT_LOGIN}
    matching["description"] = "<!-- coding-agent attempt=implement#30/1 -->"
    client.merge_requests[101] = matching
    host = make_gitlab_code_host(client)

    found = open_agent_pr_for_issue(
        host.list_open_pull_requests(),
        30,
        workflow_id="implement",
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        target_repo=PROJECT_PATH,
    )

    assert found is not None
    assert found.number == 101


def test_gitlab_open_mr_list_proven_fork_is_not_an_error() -> None:
    """#996: a proven fork converts with the foreign head marker, not an error."""
    payload = _gitlab_mr_payload(41)
    payload["source_project_id"] = 9
    host = _open_mr_host_with(payload)

    (tracked,) = host.list_open_pull_requests()

    assert tracked.head_repo == _GITLAB_FOREIGN_MARKER


def test_gitlab_open_mr_list_candidates_stay_permissive_for_fork_fields() -> None:
    """#996/#943: candidate reads keep the permissive fork-marker behaviour."""
    client = seeded_gitlab_client()
    payload = _gitlab_mr_payload(41)
    del payload["source_project_id"]
    client.merge_requests = {41: payload}
    host = make_gitlab_code_host(client)

    (candidate,) = host.list_pull_request_candidates("agent:review")

    assert candidate.head_repo == _GITLAB_FOREIGN_MARKER
    assert _gitlab_mr_exclusion(candidate) == "fork"


@pytest.mark.parametrize(
    "page_two",
    [
        FakeGitLabResponse(500, {"message": "boom"}),
        requests.Timeout("slow page"),
        requests.ConnectionError("connection dropped"),
    ],
)
def test_gitlab_mr_list_transient_later_page_failure_raises_without_partial(
    page_two: FakeGitLabResponse | BaseException,
) -> None:
    """#943: a slow/failed later page raises via the transport retry bound."""
    client = _OnePerPageGitLabClient()
    client.merge_requests = {
        41: _gitlab_mr_payload(41),
        42: _gitlab_mr_payload(42, created_at="2026-10-03T00:00:00Z"),
    }
    client.page_headers = {1: {"x-next-page": "2"}}
    client.page_overrides = {2: page_two}
    host = make_gitlab_code_host(client)

    with pytest.raises(InputError):
        host.list_pull_request_candidates("agent:review")


def test_gitlab_same_project_mr_is_selectable() -> None:
    """#943: a same-project MR reports the project as head_repo and passes."""
    client = seeded_gitlab_client()
    host = make_gitlab_code_host(client)

    (candidate,) = host.list_pull_request_candidates("agent:review")

    assert candidate.number == 31
    assert candidate.head_repo == PROJECT_PATH
    assert _gitlab_mr_exclusion(candidate) is None


@pytest.mark.parametrize(
    "mutate",
    [
        "fork-source",
        "missing-source",
        "missing-target",
        "missing-both",
        "bool-source",
        "bool-target",
        "string-source",
        "target-mismatch",
    ],
)
def test_gitlab_fork_or_unverifiable_mr_is_excluded_as_fork(mutate: str) -> None:
    """#943: fork/unverifiable project IDs report the marker and exclude as fork."""
    client = seeded_gitlab_client()
    payload = _gitlab_mr_payload(31)
    if mutate == "fork-source":
        payload["source_project_id"] = 9
    elif mutate == "missing-source":
        del payload["source_project_id"]
    elif mutate == "missing-target":
        del payload["target_project_id"]
    elif mutate == "missing-both":
        del payload["source_project_id"]
        del payload["target_project_id"]
    elif mutate == "bool-source":
        payload["source_project_id"] = True
    elif mutate == "bool-target":
        payload["target_project_id"] = False
    elif mutate == "string-source":
        payload["source_project_id"] = str(PROJECT_ID)
    elif mutate == "target-mismatch":
        payload["target_project_id"] = 9
    client.merge_requests = {31: payload}
    host = make_gitlab_code_host(client)

    (candidate,) = host.list_pull_request_candidates("agent:review")

    assert candidate.head_repo == _GITLAB_FOREIGN_MARKER
    assert _gitlab_mr_exclusion(candidate) == "fork"


def test_gitlab_fresh_fetch_of_fork_mr_cannot_start_a_claim() -> None:
    """#943: a fresh fetch_input differing from the list still excludes as fork."""
    client = seeded_gitlab_client()
    host = make_gitlab_code_host(client)
    (listed,) = host.list_pull_request_candidates("agent:review")
    assert _gitlab_mr_exclusion(listed) is None

    forked = dict(client.merge_requests[31])
    forked["source_project_id"] = 9
    client.merge_requests[31] = forked

    fetched = host.fetch_input(31, "pull-request")
    assert fetched.head_repo == _GITLAB_FOREIGN_MARKER
    assert _gitlab_mr_exclusion(fetched) == "fork"


def test_gitlab_draft_mr_excluded_only_when_drafts_exclude_declared() -> None:
    """#943: draft MRs are excluded under drafts=exclude, selectable under include."""
    client = seeded_gitlab_client()
    payload = _gitlab_mr_payload(31, draft=True)
    client.merge_requests = {31: payload}
    host = make_gitlab_code_host(client)

    (candidate,) = host.list_pull_request_candidates("agent:review")

    assert candidate.draft is True
    assert _gitlab_mr_exclusion(candidate, drafts="exclude") == "draft"
    assert _gitlab_mr_exclusion(candidate, drafts="include") is None


def _gitlab_host_with_blocks(blocks: list[Any]) -> Any:
    """A GitLab host over the seeded client with the given MR blocks."""
    client = seeded_gitlab_client()
    client.mr_blocks = {31: blocks}
    return make_gitlab_code_host(client)


@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        ([{"id": 1, "blocking_merge_request": {"iid": 12, "state": "opened"}}], True),
        ([{"id": 1, "blocking_merge_request": {"iid": 12, "state": "closed"}}], False),
        ([{"id": 1, "blocking_merge_request": {"iid": 12, "state": "merged"}}], False),
        ([{"id": 1}], True),
        ([], False),
    ],
)
def test_gitlab_mr_open_blocker_states(blocks: list[Any], expected: bool) -> None:
    """#943: an opened (or inaccessible) blocking MR is open; closed/merged are not."""
    host = _gitlab_host_with_blocks(blocks)

    assert host.has_open_blocker(31, "pull-request") is expected


def test_gitlab_mr_open_blocker_excludes_at_selection() -> None:
    """#943: an opened blocking dependency excludes the MR as a blocker."""
    client = seeded_gitlab_client()
    client.mr_blocks = {
        31: [{"id": 1, "blocking_merge_request": {"iid": 12, "state": "opened"}}]
    }
    host = make_gitlab_code_host(client)
    (candidate,) = host.list_pull_request_candidates("agent:review")

    blocker_open = host.has_open_blocker(31, "pull-request")

    assert _gitlab_mr_exclusion(candidate, blocker_open=blocker_open) == "blocker"


@pytest.mark.parametrize(
    "blocks",
    [
        ["not-a-mapping"],
        [{"blocking_merge_request": "not-a-mapping"}],
        [{"blocking_merge_request": {"iid": 12}}],
        [{"blocking_merge_request": {"iid": 12, "state": 42}}],
        [
            {"blocking_merge_request": {"iid": 12, "state": "opened"}},
            {"blocking_merge_request": {"iid": 13}},
        ],
    ],
)
def test_gitlab_mr_malformed_blocker_entries_raise_even_after_open_blocker(
    blocks: list[Any],
) -> None:
    """#943: every blocks entry is validated, even after an open blocker is seen."""
    host = _gitlab_host_with_blocks(blocks)

    with pytest.raises(StepTrackerError) as exc_info:
        host.has_open_blocker(31, "pull-request")
    assert exc_info.value.failure_class == "gitlab"


def test_gitlab_mr_blocker_validation_covers_later_pages() -> None:
    """#943: a malformed blocker on page 2 raises despite an open blocker on page 1."""
    blocks: list[Any] = [
        {"blocking_merge_request": {"iid": 12, "state": "opened"}}
    ] * 100
    blocks.append({"blocking_merge_request": {"iid": 13}})
    host = _gitlab_host_with_blocks(blocks)

    with pytest.raises(StepTrackerError):
        host.has_open_blocker(31, "pull-request")


@pytest.mark.parametrize("status", [404, 422])
def test_gitlab_mr_blocker_unavailable_read_raises(status: int) -> None:
    """#943: a failed dependency read (e.g. endpoint unavailable) cannot pass."""
    client = seeded_gitlab_client()
    client.forced[("GET", f"/projects/{PROJECT_ID}/merge_requests/31/blocks")] = (
        status,
        {},
    )
    host = make_gitlab_code_host(client)

    with pytest.raises(StepTrackerError):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_mr_blocker_permission_refusal_raises() -> None:
    """#943: a 403 dependency read raises via the transport classification."""
    client = seeded_gitlab_client()
    client.forced[("GET", f"/projects/{PROJECT_ID}/merge_requests/31/blocks")] = (
        403,
        {},
    )
    host = make_gitlab_code_host(client)

    with pytest.raises(InputError):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_issue_open_blocker_behaviour_unchanged() -> None:
    """#943: the issue path of has_open_blocker is untouched."""
    host = make_gitlab_code_host(seeded_gitlab_client())

    assert host.has_open_blocker(30, "issue") is False


# --- #965: missing /blocks endpoint on GitLab CE -------------------------------


def test_gitlab_mr_missing_blocks_endpoint_is_no_blocker_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#965: CE-shaped 404 after successful MR reads passes, warning once."""
    client = seeded_gitlab_client()
    client.mr_blocks_enabled = False
    host = make_gitlab_code_host(client)

    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_host"):
        assert host.has_open_blocker(31, "pull-request") is False
        assert host.has_open_blocker(31, "pull-request") is False

    warnings = _missing_endpoint_warnings(caplog)
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "merge request dependencies" in message
    assert "blocks" in message
    assert "no native blockers" in message


def test_gitlab_mr_missing_blocks_endpoint_recognised_with_extra_keys() -> None:
    """#965: a recognised 404 body with extra keys still passes."""
    client = _seeded_scripted_blocks_client()
    client.blocks_response = FakeGitLabResponse(
        404, {"error": "404 Not Found", "extra": "ignored"}
    )
    host = make_gitlab_code_host(client)

    assert host.has_open_blocker(31, "pull-request") is False


def test_gitlab_mr_missing_blocks_warning_dedup_across_hosts_and_threads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#965: one shared state warns once across hosts/threads; fresh warns again."""
    client = seeded_gitlab_client()
    client.mr_blocks_enabled = False
    state = MergeRequestDependenciesWarningState()
    host_a = make_gitlab_code_host(client, mr_dependencies_warning_state=state)
    host_b = make_gitlab_code_host(client, mr_dependencies_warning_state=state)
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def probe(host: Any) -> None:
        barrier.wait(timeout=10)
        results.append(host.has_open_blocker(31, "pull-request"))

    threads = [
        threading.Thread(target=probe, args=(host_a,)),
        threading.Thread(target=probe, args=(host_b,)),
    ]
    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_host"):
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert sorted(results) == [False, False]
        assert len(_missing_endpoint_warnings(caplog)) == 1
        # A fresh state (a new Worker start) warns again.
        caplog.clear()
        fresh = make_gitlab_code_host(client)
        assert fresh.has_open_blocker(31, "pull-request") is False
        assert len(_missing_endpoint_warnings(caplog)) == 1


def test_gitlab_mr_missing_blocks_mr_404_on_pre_read_raises_input_not_found() -> None:
    """#965: a 404 for the merge request itself still stops selection."""
    client = seeded_gitlab_client()
    client.mr_blocks_enabled = False
    client.merge_requests = {}
    host = make_gitlab_code_host(client)

    with pytest.raises(InputNotFound):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_mr_missing_blocks_deleted_between_reads_no_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#965: MR gone at the second read propagates InputNotFound, zero warnings."""
    client = _seeded_scripted_blocks_client()
    payload = dict(client.merge_requests[31])
    client.mr_get_responses = [
        FakeGitLabResponse(200, payload),
        FakeGitLabResponse(404, {"message": "404 MR Not Found"}),
    ]
    client.blocks_response = FakeGitLabResponse(404, {"error": "404 Not Found"})
    host = make_gitlab_code_host(client)

    with (
        caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_host"),
        pytest.raises(InputNotFound),
    ):
        host.has_open_blocker(31, "pull-request")
    assert _missing_endpoint_warnings(caplog) == []


@pytest.mark.parametrize(
    "blocks_response",
    [
        FakeGitLabResponse(404, {"message": "forced"}),
        FakeGitLabResponse(404, {"error": "something else"}),
        FakeGitLabResponse(404, ["not-a-mapping"]),
        FakeGitLabResponse(404, "not-a-mapping"),
        _MalformedJsonResponse(404, {"ignored": True}),
    ],
)
def test_gitlab_mr_unrecognised_blocks_404_raises(
    blocks_response: FakeGitLabResponse,
) -> None:
    """#965: an unrecognised 404 body fails closed as today."""
    client = _seeded_scripted_blocks_client()
    client.blocks_response = blocks_response
    host = make_gitlab_code_host(client)

    with pytest.raises(StepTrackerError) as exc_info:
        host.has_open_blocker(31, "pull-request")
    assert exc_info.value.status_code == 404
    assert exc_info.value.failure_class == "gitlab"


@pytest.mark.parametrize(
    "blocks_response",
    [
        FakeGitLabResponse(422, {"message": "unprocessable"}),
        FakeGitLabResponse(500, {"message": "boom"}),
        requests.Timeout("slow blocks"),
    ],
)
def test_gitlab_mr_blocks_other_failures_raise(
    blocks_response: FakeGitLabResponse | BaseException,
) -> None:
    """#965: 422/5xx/timeout on /blocks raise, never count as no blocker."""
    client = _seeded_scripted_blocks_client()
    client.blocks_response = blocks_response
    host = make_gitlab_code_host(client)

    with pytest.raises(InputError):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_mr_blocks_403_raises_permission_refusal() -> None:
    """#965: a 403 on /blocks is never converted to no-blocker."""
    client = seeded_gitlab_client()
    client.forced[("GET", f"/projects/{PROJECT_ID}/merge_requests/31/blocks")] = (
        403,
        {},
    )
    host = make_gitlab_code_host(client)

    with pytest.raises(InputError):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_mr_blocks_malformed_body_raises() -> None:
    """#965: a malformed (non-list) /blocks body raises via pagination validation."""
    client = seeded_gitlab_client()
    client.malformed_prefixes.add(
        f"/projects/{PROJECT_ID}/merge_requests/31/blocks"
    )
    host = make_gitlab_code_host(client)

    with pytest.raises(StepTrackerError):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_mr_blocks_later_page_404_raises() -> None:
    """#965: a page-2 404 raises; only a page-1 recognised 404 passes."""
    client = _seeded_scripted_blocks_client()
    page_one = [{"blocking_merge_request": {"iid": 12, "state": "closed"}}] * 100
    client.mr_blocks = {31: list(page_one)}
    client.blocks_page_responses = {
        2: FakeGitLabResponse(404, {"error": "404 Not Found"})
    }
    host = make_gitlab_code_host(client)

    with pytest.raises(StepTrackerError):
        host.has_open_blocker(31, "pull-request")


def test_gitlab_mr_blocks_absence_is_reprobed_every_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#965: no caching — re-enabled blockers and later 403s are seen at once."""
    client = seeded_gitlab_client()
    client.mr_blocks_enabled = False
    host = make_gitlab_code_host(client)

    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_host"):
        assert host.has_open_blocker(31, "pull-request") is False
        assert len(_missing_endpoint_warnings(caplog)) == 1
        client.mr_blocks_enabled = True
        client.mr_blocks = {
            31: [{"blocking_merge_request": {"iid": 12, "state": "opened"}}]
        }
        assert host.has_open_blocker(31, "pull-request") is True
        assert len(_missing_endpoint_warnings(caplog)) == 1
        client.forced[("GET", f"/projects/{PROJECT_ID}/merge_requests/31/blocks")] = (
            403,
            {},
        )
        with pytest.raises(InputError):
            host.has_open_blocker(31, "pull-request")
