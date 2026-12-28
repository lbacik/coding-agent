"""Jira Cloud plus GitLab Self-Managed on the v5 startup path.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.11 (the
tracker / Code Host seam) and §18 (non-mutating provider checks), plus
ADR 0038. One Jira Cloud project is the Issue Tracker and one GitLab
Self-Managed project is the Code Host: distinct credentials, verified
targets pinned before the first Claim, recovery refusing changed bindings.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.workflow_config import load_config

from coding_agent.gitlab.client import GitLabClient
from coding_agent.gitlab.startup import (
    StartupCheckFailed as GitLabCheckFailed,
)
from coding_agent.gitlab.startup import (
    run_gitlab_startup_checks,
    verify_git_remote_against_instance,
)
from coding_agent.jira.client import JiraClient
from coding_agent.jira.startup import (
    StartupCheckFailed as JiraCheckFailed,
)
from coding_agent.jira.startup import run_jira_startup_checks, scoped_base
from coding_agent.runtime.redaction import SecretRegistry
from coding_agent.worker.startup import credential_env_vars
from coding_agent.workflow.effective import (
    build_verified_jira_gitlab_bindings,
    find_binding_mismatch,
)

SITE = "https://example.atlassian.net"
CLOUD = "00000000-0000-0000-0000-000000000000"
PROJECT_KEY = "PROJ"
INSTANCE = "https://gitlab.example.com"
GITLAB_PATH = "group/subgroup/project"

_MODELS = """\
models:
  sonnet:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000
"""

_ISSUE_WORKFLOWS = """\
workflows:
  implement:
    model: sonnet
    input: {type: issue, label: agent:implement}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {}
        routes: {done: {end: completed}}
"""


def _jira_gitlab_target(
    *,
    code_kind: str = "gitlab",
    tracker_kind: str = "jira",
    instance_line: str = "    instance-url: https://gitlab.example.com",
    extra_tracker: str = "",
    code_token: str = "GITLAB_TOKEN",
    tracker_token: str = "JIRA_TOKEN",
) -> str:
    tracker_block = ""
    if tracker_kind != "omitted":
        tracker_block = (
            "  tracker:\n"
            f"    kind: {tracker_kind}\n"
            "    site-url: https://example.atlassian.net\n"
            f'    cloud-id: "{CLOUD}"\n'
            "    project-key: PROJ\n"
            "    email-env: JIRA_EMAIL\n"
            f"    token-env: {tracker_token}\n"
            f"{extra_tracker}"
        )
    return (
        "target:\n"
        "  code-host:\n"
        f"    kind: {code_kind}\n"
        "    repository: group/subgroup/project\n"
        f"    token-env: {code_token}\n"
        f"{instance_line}\n"
        f"{tracker_block}"
        "  base-branch: main\n"
    )


def _write(tmp_path: Path, target_yaml: str, *, workflows: str | None = None) -> Path:
    text = "version: 5\n" + target_yaml + _MODELS + (workflows or _ISSUE_WORKFLOWS)
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITLAB_TOKEN",
        "JIRA_TOKEN",
        "JIRA_EMAIL",
        "GITHUB_TOKEN",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_valid_jira_gitlab_config_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The declared Jira tracker plus GitLab Code Host validates."""
    _without_env(monkeypatch)
    monkeypatch.setenv("GITLAB_TOKEN", "gitlab-secret")
    monkeypatch.setenv("JIRA_TOKEN", "jira-secret")
    monkeypatch.setenv("JIRA_EMAIL", "agent@example.com")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    config = _write(tmp_path, _jira_gitlab_target())
    cfg, faults = load_config(config)
    assert faults == []
    assert cfg is not None
    assert cfg.target.code_host.kind == "gitlab"  # type: ignore[union-attr]
    assert cfg.target.tracker is not None  # type: ignore[union-attr]
    assert cfg.target.tracker.kind == "jira"  # type: ignore[union-attr]


def test_rejects_invalid_env_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Credential references must be valid environment names."""
    _without_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    target = _jira_gitlab_target(code_token="bad-token!")
    config = _write(tmp_path, target)
    cfg, faults = load_config(config)
    assert cfg is None
    assert any("token-env" in fault.path for fault in faults)


def test_rejects_userinfo_query_fragment_and_non_https(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider URLs carry no userinfo, query or fragment and use https."""
    _without_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    for bad_url in (
        "https://user:pass@gitlab.example.com",
        "https://gitlab.example.com/path?x=1",
        "https://gitlab.example.com/path#frag",
        "http://gitlab.example.com",
    ):
        target = _jira_gitlab_target(
            instance_line=f"    instance-url: {bad_url}"
        )
        config = _write(tmp_path, target)
        cfg, faults = load_config(config)
        assert cfg is None, bad_url
        assert any("instance-url" in fault.path for fault in faults), bad_url
    bad_site = _jira_gitlab_target(
        extra_tracker="    site-url: https://user@example.atlassian.net\n"
    )
    # The extra site-url line duplicates the key; structural refusal still
    # names the tracker, which is what the operator needs.
    config = _write(tmp_path, bad_site)
    cfg, faults = load_config(config)
    assert cfg is None
    assert any("tracker" in fault.path for fault in faults)


def test_rejects_unsupported_pairings_missing_tracker_and_shared_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Jira pairs only with GitLab; GitLab-only is valid (#883); secrets differ."""
    _without_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    # Jira tracker with a GitHub code host is unsupported.
    config = _write(
        tmp_path,
        _jira_gitlab_target(code_kind="github", instance_line=""),
    )
    cfg, faults = load_config(config)
    assert cfg is None
    assert any("tracker" in fault.path for fault in faults)
    # GitLab with an omitted tracker is the GitLab-only arrangement and
    # validates (#883); a GitHub tracker on GitLab is refused instead.
    config = _write(tmp_path, _jira_gitlab_target(tracker_kind="omitted"))
    cfg, faults = load_config(config)
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    config = _write(tmp_path, _jira_gitlab_target(tracker_kind="github"))
    cfg, faults = load_config(config)
    assert cfg is None
    assert any("tracker" in fault.path for fault in faults)
    # Shared credential references are refused.
    config = _write(
        tmp_path,
        _jira_gitlab_target(code_token="SAME_TOKEN", tracker_token="SAME_TOKEN"),
    )
    cfg, faults = load_config(config)
    assert cfg is None
    assert any("tracker" in fault.path for fault in faults)


def _jira_gitlab_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_env(monkeypatch)
    monkeypatch.setenv("GITLAB_TOKEN", "gitlab-secret")
    monkeypatch.setenv("JIRA_TOKEN", "jira-secret")
    monkeypatch.setenv("JIRA_EMAIL", "agent@example.com")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")


def _github_target() -> str:
    return (
        "target:\n"
        "  code-host: {kind: github, repository: OWNER/REPO,"
        " token-env: GITHUB_TOKEN}\n"
        "  base-branch: main\n"
    )


def _one_workflow(
    *,
    input_line: str,
    steps: str,
    start: str = "work",
    extra: str = "",
) -> str:
    return (
        "workflows:\n"
        "  implement:\n"
        "    model: sonnet\n"
        f"    input: {input_line}\n"
        "    limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}\n"
        f"{extra}"
        f"    start: {start}\n"
        "    defaults:\n"
        "      max-executions: 1\n"
        "      routes: {error: {end: failed},"
        " limit-exceeded: {end: unfinished}}\n"
        "    steps:\n"
        f"{steps}"
    )


_AGENT_WORK = """\
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: {end: completed}}
"""

_PULL_REQUEST_AGENT_WORK = """\
      work:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {body: document}
        routes: {reviewed: {end: completed}}
"""

_OPEN_PR_STEPS = """\
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: push}
      push:
        operation: commit-and-push
        routes: {pushed: open-pr, no-changes: {end: completed}}
      open-pr:
        operation: open-pull-request
        with: {body: work.done.summary, draft: false}
        routes: {opened: {end: completed},
          already-open: {end: completed},
          unavailable-revision: {end: blocked}}
"""


def test_jira_gitlab_refuses_unsupported_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pilot-refused option is refused on Jira/GitLab, naming its path."""
    _jira_gitlab_env(monkeypatch)
    cases: list[tuple[str, str, str]] = [
        (
            "pull-request input",
            _one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
            "workflows.implement.input.type",
        ),
        (
            "drafts input",
            _one_workflow(
                input_line=(
                    "{type: pull-request, label: agent:review,"
                    " drafts: include}"
                ),
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
            "workflows.implement.input.drafts",
        ),
        (
            "ci-status filter",
            _one_workflow(
                input_line=(
                    "{type: pull-request, label: agent:review,"
                    " ci-status: [green]}"
                ),
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
            "workflows.implement.input.ci-status",
        ),
        (
            "ci-resume",
            _one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                extra=(
                    "    ci-resume: {max-resumes: 2, label: 'ci:resume',"
                    " entry: ci}\n"
                ),
                steps="""\
      work:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {body: document}
        routes: {reviewed: ci}
      ci:
        operation: read-ci-status
        routes: {red: {end: failed}, green: {end: completed},
          pending: {end: unfinished}, none: {end: unfinished}}
""",
            ),
            "workflows.implement.ci-resume",
        ),
        (
            "publish-review",
            _one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                steps="""\
      work:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {body: document}
        routes: {reviewed: publish}
      publish:
        operation: publish-review
        with: {body: work.reviewed.body}
        routes: {published: {end: completed}, stale-head: {end: failed}}
""",
            ),
            "workflows.implement.steps.publish.operation",
        ),
        (
            "read-ci-status",
            _one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                steps="""\
      work:
        operation: read-ci-status
        routes: {red: {end: failed}, green: {end: completed},
          pending: {end: unfinished}, none: {end: completed}}
""",
                start="work",
            ),
            "workflows.implement.steps.work.operation",
        ),
        (
            "read-base-conflict",
            _one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                steps="""\
      work:
        operation: read-base-conflict
        routes: {conflicting: {end: failed}, clear: {end: completed},
          unknown: {end: unfinished}}
""",
            ),
            "workflows.implement.steps.work.operation",
        ),
        (
            "skip-open-agent-pr",
            _one_workflow(
                input_line=(
                    "{type: issue, label: agent:implement,"
                    " skip-open-agent-pr: true}"
                ),
                steps=_AGENT_WORK,
            ),
            "workflows.implement.input.skip-open-agent-pr",
        ),
        (
            "draft delivery",
            _one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps=_OPEN_PR_STEPS.replace("draft: false", "draft: true"),
            ),
            "workflows.implement.steps.open-pr.with.draft",
        ),
        (
            "enable-auto-merge",
            _one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps="""\
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: push}
      push:
        operation: commit-and-push
        routes: {pushed: open-pr, no-changes: {end: completed}}
      open-pr:
        operation: open-pull-request
        with: {body: work.done.summary, draft: false}
        routes: {opened: auto-merge, already-open: auto-merge,
          unavailable-revision: {end: blocked}}
      auto-merge:
        operation: enable-auto-merge
        with: {method: squash}
        routes: {enabled: {end: completed},
          already-enabled: {end: completed},
          unavailable: {end: completed}}
""",
            ),
            "workflows.implement.steps.auto-merge.operation",
        ),
        (
            "report-inherited-work",
            _one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps="""\
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: push}
      push:
        operation: commit-and-push
        with: {report-inherited-work: true}
        routes: {pushed: open-pr, no-changes: {end: completed},
          no-changes-with-handoff: open-pr,
          unavailable-revision: {end: blocked}}
      open-pr:
        operation: open-pull-request
        with: {body: work.done.summary, draft: false}
        routes: {opened: {end: completed},
          already-open: {end: completed},
          unavailable-revision: {end: blocked}}
""",
            ),
            "workflows.implement.steps.push.with.report-inherited-work",
        ),
        (
            "enabled round handoff",
            _one_workflow(
                input_line="{type: issue, label: agent:implement}",
                extra=(
                    "    round-handoff: {max-automatic-pickups: 2}\n"
                    "    outcomes:\n"
                    "      unfinished: {labels: [needs-followup]}\n"
                ),
                start="preflight",
                steps="""\
      preflight:
        operation: check-readiness
        routes: {ready: process, not-ready: {end: blocked}}
      process:
        agent:
          tools: [workspace-read]
          inputs: [{optional: round-handoff.note}]
          results:
            done: {summary: document}
        routes: {done: ai-note}
      ai-note:
        agent:
          tools: [workspace-read]
          inputs: [process.facts]
          results:
            handoff: {note: document}
        routes: {handoff: handoff-push}
      handoff-push:
        operation: commit-and-push
        routes:
          pushed: {end: unfinished,
            round-handoff: {kind: ai-assisted, note: ai-note.handoff.note}}
          no-changes: {end: unfinished, round-handoff: {kind: hard}}
""",
            ),
            "workflows.implement.round-handoff",
        ),
    ]
    for name, workflows_yaml, expected_path in cases:
        config = _write(
            tmp_path, _jira_gitlab_target(), workflows=workflows_yaml
        )
        cfg, faults = load_config(config)
        paths = [fault.path for fault in faults]
        assert cfg is None, name
        assert expected_path in paths, (
            name,
            [(fault.path, fault.detail) for fault in faults],
        )


def test_jira_gitlab_issue_ready_merge_request_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue input with ready (non-draft) MR delivery still validates."""
    _jira_gitlab_env(monkeypatch)
    workflows_yaml = _one_workflow(
        input_line=(
            "{type: issue, label: agent:implement,"
            " skip-open-agent-pr: false}"
        ),
        steps=_OPEN_PR_STEPS.replace(
            "routes: {pushed: open-pr,",
            "with: {report-inherited-work: false}\n"
            "        routes: {pushed: open-pr,",
        ),
    )
    config = _write(tmp_path, _jira_gitlab_target(), workflows=workflows_yaml)
    cfg, faults = load_config(config)
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    assert cfg.workflows["implement"].steps["open-pr"].with_draft is False


_GITHUB_PULL_REQUEST_WORKFLOWS = """\
workflows:
  implement:
    model: sonnet
    input: {type: issue, label: agent:implement, skip-open-agent-pr: true}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: push}
      push:
        operation: commit-and-push
        with: {report-inherited-work: true}
        routes: {pushed: open-pr, no-changes: {end: completed}, no-changes-with-handoff: open-pr, unavailable-revision: {end: blocked}}
      open-pr:
        operation: open-pull-request
        with: {body: work.done.summary, draft: false}
        routes: {opened: auto-merge, already-open: auto-merge, unavailable-revision: {end: blocked}}
      auto-merge:
        operation: enable-auto-merge
        with: {method: squash}
        routes: {enabled: {end: completed}, already-enabled: {end: completed}, unavailable: {end: completed}}
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review, drafts: include}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: look
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      look:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {body: document}
        routes: {reviewed: publish}
      publish:
        operation: publish-review
        with: {body: look.reviewed.body}
        routes: {published: ci, stale-head: {end: failed}}
      ci:
        operation: read-ci-status
        routes: {red: {end: failed}, green: conflict, pending: {end: unfinished}, none: conflict}
      conflict:
        operation: read-base-conflict
        routes: {conflicting: {end: failed}, clear: {end: completed}, unknown: {end: unfinished}}
"""


def test_github_v5_pull_request_options_still_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub preserves the options refused on Jira/GitLab (#885)."""
    _without_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    config = _write(
        tmp_path,
        _github_target(),
        workflows=_GITHUB_PULL_REQUEST_WORKFLOWS,
    )
    cfg, faults = load_config(config)
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    assert (
        cfg.workflows["implement"].steps["push"].with_report_inherited_work
        is True
    )


def test_jira_probes_verify_site_cloud_identity_project_permissions(
    requests_mock: Any,
) -> None:
    """Site/cloud, /myself, canonical key/id and permission checks run scoped."""
    scoped = scoped_base(CLOUD)
    requests_mock.get(f"{SITE}/rest/api/3/serverInfo", json={"baseUrl": SITE})
    requests_mock.get(
        f"{scoped}/rest/api/3/serverInfo", json={"baseUrl": SITE}
    )
    requests_mock.get(
        f"{scoped}/rest/api/3/myself",
        json={"accountId": "opaque-id", "displayName": "Agent"},
    )
    requests_mock.get(
        f"{scoped}/rest/api/3/project/PROJ",
        json={"key": "PROJ", "id": "10001", "name": "Project"},
    )
    perms = {
        name: {"havePermission": True}
        for name in (
            "BROWSE_PROJECTS",
            "EDIT_ISSUES",
            "ASSIGN_ISSUES",
            "ADD_COMMENTS",
            "DELETE_OWN_COMMENTS",
            "EDIT_OWN_COMMENTS",
        )
    }
    requests_mock.get(
        f"{scoped}/rest/api/3/mypermissions?projectKey=PROJ",
        json={"permissions": perms},
    )
    site_client = JiraClient("jira-secret", base_url=SITE, email="a@example.com")
    scoped_client = JiraClient("jira-secret", base_url=scoped, email="a@example.com")
    result = run_jira_startup_checks(
        site_client,
        scoped_client,
        site_url=SITE,
        cloud_id=CLOUD,
        project_key="PROJ",
    )
    assert result.identity.account_id == "opaque-id"
    assert result.project.key == "PROJ"
    assert result.project.project_id == "10001"


def test_jira_probe_refuses_missing_permission(requests_mock: Any) -> None:
    """A permission gap (Claim cleanup included) refuses startup."""
    scoped = scoped_base(CLOUD)
    requests_mock.get(f"{SITE}/rest/api/3/serverInfo", json={"baseUrl": SITE})
    requests_mock.get(
        f"{scoped}/rest/api/3/serverInfo", json={"baseUrl": SITE}
    )
    requests_mock.get(
        f"{scoped}/rest/api/3/myself",
        json={"accountId": "opaque-id", "displayName": "Agent"},
    )
    requests_mock.get(
        f"{scoped}/rest/api/3/project/PROJ",
        json={"key": "PROJ", "id": "10001", "name": "Project"},
    )
    requests_mock.get(
        f"{scoped}/rest/api/3/mypermissions?projectKey=PROJ",
        json={"permissions": {"BROWSE_PROJECTS": {"havePermission": True}}},
    )
    site_client = JiraClient("jira-secret", base_url=SITE, email="a@example.com")
    scoped_client = JiraClient("jira-secret", base_url=scoped, email="a@example.com")
    with pytest.raises(JiraCheckFailed):
        run_jira_startup_checks(
            site_client,
            scoped_client,
            site_url=SITE,
            cloud_id=CLOUD,
            project_key="PROJ",
        )


def test_gitlab_probes_resolve_identity_project_and_remote(
    requests_mock: Any,
) -> None:
    """User lookup, encoded path, MR/base checks and remote verification."""
    instance = "https://gitlab.example.com/prefix"
    api_base = f"{instance}/api/v4"
    requests_mock.get(f"{api_base}/user", json={"id": 7, "username": "agent"})
    requests_mock.get(
        f"{api_base}/projects/group%2Fsubgroup%2Fproject",
        json={
            "id": 42,
            "path_with_namespace": GITLAB_PATH,
            "http_url_to_repo": f"{instance}/{GITLAB_PATH}.git",
            "default_branch": "main",
            "permissions": {
                "project_access": {"access_level": 30},
                "group_access": None,
            },
        },
    )
    requests_mock.get(
        f"{api_base}/projects/42", json={"id": 42, "visibility": "private"}
    )
    requests_mock.get(
        f"{api_base}/projects/42/merge_requests?per_page=1&state=opened",
        json=[],
    )
    requests_mock.get(
        f"{api_base}/projects/42/repository/branches/main",
        json={"name": "main", "commit": {"id": "abc"}},
    )
    client = GitLabClient("gitlab-secret", base_url=api_base)
    result = run_gitlab_startup_checks(
        client,
        instance_url=instance,
        project_path=GITLAB_PATH,
        base_branch="main",
    )
    assert result.identity.account_id == 7
    assert result.project.project_id == 42
    assert result.project.http_url_to_repo == f"{instance}/{GITLAB_PATH}.git"


def test_gitlab_remote_verification_refuses_foreign_host() -> None:
    """The API-returned remote must match the configured instance."""
    with pytest.raises(GitLabCheckFailed):
        verify_git_remote_against_instance(
            http_url_to_repo="https://evil.example.com/group/project.git",
            instance_url=INSTANCE,
            project_path="group/project",
        )


def test_verified_bindings_pin_and_recovery_refuses_changed_project() -> None:
    """Bindings pin both identities; a new project id refuses recovery."""
    current = build_verified_jira_gitlab_bindings(
        tracker_endpoint=SITE,
        tracker_project_key=PROJECT_KEY,
        tracker_project_id="10001",
        tracker_cloud_id=CLOUD,
        tracker_account_id="opaque-id",
        tracker_account_login="Agent",
        tracker_token_env="JIRA_TOKEN",
        tracker_write_address=f"{SITE}/rest/api/3/issue",
        code_host_endpoint=INSTANCE,
        code_host_repository=GITLAB_PATH,
        code_host_repository_id=42,
        code_host_account_id=7,
        code_host_account_login="agent",
        code_host_token_env="GITLAB_TOKEN",
        code_host_write_address=f"{INSTANCE}/{GITLAB_PATH}.git",
        base_branch="main",
    )
    assert current["tracker"]["repository"] == PROJECT_KEY
    assert current["tracker"]["endpoint"] == SITE
    assert current["code_host"]["repository"] == GITLAB_PATH
    rotated = build_verified_jira_gitlab_bindings(
        tracker_endpoint=SITE,
        tracker_project_key=PROJECT_KEY,
        tracker_project_id="10001",
        tracker_cloud_id=CLOUD,
        tracker_account_id="opaque-id",
        tracker_account_login="Agent",
        tracker_token_env="JIRA_TOKEN_ROTATED",
        tracker_write_address=f"{SITE}/rest/api/3/issue",
        code_host_endpoint=INSTANCE,
        code_host_repository=GITLAB_PATH,
        code_host_repository_id=42,
        code_host_account_id=7,
        code_host_account_login="agent",
        code_host_token_env="GITLAB_TOKEN_ROTATED",
        code_host_write_address=f"{INSTANCE}/{GITLAB_PATH}.git",
        base_branch="main",
    )
    # Same binding on rotated names still agrees: only env names differ and
    # the env-name change is itself the rotation signal, so compare the
    # binding apart from credential references.
    same_binding = {
        role: {k: v for k, v in section.items() if k != "token_env"}
        for role, section in rotated.items()
    }
    archived_same = {
        role: {k: v for k, v in section.items() if k != "token_env"}
        for role, section in current.items()
    }
    assert find_binding_mismatch(archived_same, same_binding) is None
    # A GitLab path resolving to a different numeric project id refuses.
    changed = dict(current["code_host"])
    changed["repository_id"] = 43
    mismatch = find_binding_mismatch(
        current, {"tracker": current["tracker"], "code_host": changed}
    )
    assert mismatch is not None
    assert mismatch[0] == "code_host"
    assert mismatch[1] == "repository_id"


def test_distinct_credentials_registered_for_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both token values plus the Jira email redact; env names differ."""
    monkeypatch.setenv("GITLAB_TOKEN", "gitlab-secret-value")
    monkeypatch.setenv("JIRA_TOKEN", "jira-secret-value")
    monkeypatch.setenv("JIRA_EMAIL", "agent@example.com")
    names = credential_env_vars("GITLAB_TOKEN", "JIRA_TOKEN", "JIRA_EMAIL")
    assert "GITLAB_TOKEN" in names
    assert "JIRA_TOKEN" in names
    assert "JIRA_EMAIL" in names
    registry = SecretRegistry.from_environment(names)
    redacted = registry.redact(
        "gitlab-secret-value jira-secret-value agent@example.com"
    )
    assert "gitlab-secret-value" not in redacted
    assert "jira-secret-value" not in redacted
    assert "agent@example.com" not in redacted


def test_gitlab_code_host_port_hides_secret() -> None:
    """The Code Host port carries no secret value in its records."""
    from coding_agent.inputs.gitlab_host import make_gitlab_code_host as _make_host

    host = _make_host(
        project_path=GITLAB_PATH,
        project_id=42,
        instance_url=INSTANCE,
        token="gitlab-secret-value",
        agent_login="agent",
        agent_id=7,
        base_branch="main",
        canonical_remote=f"{INSTANCE}/{GITLAB_PATH}.git",
    )
    assert host.target_repo == GITLAB_PATH
    assert "gitlab-secret-value" not in repr(host)


def test_git_credential_helper_scoped_to_verified_remote() -> None:
    """The helper store entry carries the verified remote host, not github."""
    from coding_agent.runtime.redaction import (
        credential_host_for_remote,
        temporary_git_credential_helper,
    )

    assert (
        credential_host_for_remote("https://gitlab.example.com/group/proj.git")
        == "gitlab.example.com"
    )
    assert (
        credential_host_for_remote("https://gitlab.example.com:8443/group/proj.git")
        == "gitlab.example.com:8443"
    )
    remote = "https://gitlab.example.com/group/subgroup/project.git"
    with temporary_git_credential_helper(
        "gitlab-secret-value", remote_url=remote
    ) as helper:
        store_text = helper.store_file.read_text(encoding="utf-8")
    assert "gitlab.example.com" in store_text
    assert "github.com" not in store_text
    assert "gitlab-secret-value" in store_text


def test_gitlab_code_host_carries_instance_profile() -> None:
    """The production Code Host scopes git auth to the instance host."""
    from coding_agent.inputs.gitlab_host import gitlab_profile_for_instance
    from coding_agent.inputs.gitlab_host import make_gitlab_code_host as _make_host

    profile = gitlab_profile_for_instance("https://gitlab.example.com:8443/prefix")
    assert profile.host == "gitlab.example.com:8443"
    assert profile.redaction_hosts == ("gitlab.example.com:8443",)
    host = _make_host(
        project_path=GITLAB_PATH,
        project_id=42,
        instance_url="https://gitlab.example.com:8443/prefix",
        token="gitlab-secret-value",
        agent_login="agent",
        agent_id=7,
        base_branch="main",
        canonical_remote=(
            "https://gitlab.example.com:8443/prefix/" + GITLAB_PATH + ".git"
        ),
    )
    assert host.profile.host == "gitlab.example.com:8443"
    assert "gitlab-secret-value" not in repr(host)
