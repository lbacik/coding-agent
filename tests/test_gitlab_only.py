"""Run a GitLab-only project from Workflow Configuration v5 (issue #883).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.11 (the
tracker / Code Host seam: a ``gitlab`` Code Host with an omitted or
explicit ``{kind: gitlab}`` tracker is the GitLab-only arrangement,
sharing one repository, credential and Agent Identity) and §18
(non-mutating startup checks), plus ADR 0038. Covers ``config validate``
(every supported and refused pairing, the excluded options on this
pairing), startup without any Jira variable (one credential registered
for redaction before use and withheld from project processes, no
writes, role/issue gates, merge-close notices), the pinned v5 bindings
and their recovery refusal, and the operator diagnostics reading
GitLab issues. The end-to-end run lives in
:mod:`tests.test_gitlab_only_e2e`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from support.effective_config import TEST_PIN, TEST_PRICES
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    HUMAN_ID,
    HUMAN_LOGIN,
    FakeGitLabClient,
    make_gitlab_code_host,
    make_gitlab_tracker,
    seeded_gitlab_client,
    user_payload,
)
from support.run_inputs import make_run_inputs
from support.scripted_model import ScriptedModel
from support.workflow_config import load_config
from test_jira_gitlab_startup import (
    _AGENT_WORK,
    _OPEN_PR_STEPS,
    _PULL_REQUEST_AGENT_WORK,
    _one_workflow,
)
from worker_fakes import WorkerFakes, make_worker_ports

from coding_agent.gitlab.startup import (
    StartupCheckFailed,
    check_issue_access,
    merge_close_notices,
    resolve_project,
    run_gitlab_startup_checks,
)
from coding_agent.inputs.claim import ClaimConfig
from coding_agent.inputs.queue import list_eligible_inputs
from coding_agent.ledger.store import RunLedger
from coding_agent.operator import listener as operator_listener
from coding_agent.operator.live import LiveView
from coding_agent.operator.store import OperatorStore
from coding_agent.worker.run import (
    BindingMismatchRefused,
    recover_unfinished_step_attempts,
)
from coding_agent.worker.startup import (
    SkillDeploymentCheck,
    StartupRefused,
    _is_gitlab_only_arrangement,
    _listener_code_host_for,
    _listener_queue_inputs_for,
    _listener_tracker_for,
    _startup_phase_archive_repair,
    _startup_phase_configuration,
    _startup_phase_credentials,
    _startup_phase_finalize_ready,
    _startup_phase_finalize_ready_assemble,
    _startup_phase_github_checks,
    _startup_phase_operator_store,
    _startup_phase_project_profile,
    _startup_phase_project_profile_deferred,
    _startup_phase_provider_capability,
    _startup_phase_redaction_registry,
    _startup_phase_run_ledger,
    _startup_phase_skill_bundle,
    _startup_phase_startup_recovery,
    _startup_phase_toolchain_matrix,
    _startup_phase_volume_lock,
    _StartupState,
)
from coding_agent.workflow.configuration import LoadedWorkflowConfiguration
from coding_agent.workflow.effective import (
    build_effective_configuration,
    build_verified_gitlab_bindings,
    build_verified_jira_gitlab_bindings,
    effective_bindings,
    find_binding_mismatch,
)
from coding_agent.workflow.schema import TargetCodeHost, TargetV5, WorkflowConfiguration

INSTANCE = "https://gitlab.example.com"
GITLAB_PATH = "group/subgroup/project"
PROJECT_ID = 42
LABEL = "agent:implement"
NUMBER = 30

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


def _gitlab_only_target(
    *,
    tracker: str = "omitted",
    code_kind: str = "gitlab",
    token_env: str = "GITLAB_TOKEN",
) -> str:
    """A v5 target block; ``tracker`` is omitted, gitlab, github or jira."""
    lines = [
        "target:",
        "  code-host:",
        f"    kind: {code_kind}",
        f"    repository: {GITLAB_PATH if code_kind == 'gitlab' else 'OWNER/REPO'}",
        f"    token-env: {token_env}",
    ]
    if code_kind == "gitlab":
        lines.append(f"    instance-url: {INSTANCE}")
    if tracker == "gitlab":
        lines.append("  tracker: {kind: gitlab}")
    elif tracker == "github":
        if code_kind == "gitlab":
            lines.append("  tracker: {kind: github}")
    elif tracker == "jira":
        lines += [
            "  tracker:",
            "    kind: jira",
            "    site-url: https://example.atlassian.net",
            '    cloud-id: "00000000-0000-0000-0000-000000000000"',
            "    project-key: PROJ",
            "    email-env: JIRA_EMAIL",
            "    token-env: JIRA_TOKEN",
        ]
    lines.append("  base-branch: main")
    return "\n".join(lines) + "\n"


def _write(
    tmp_path: Path, target_yaml: str, *, workflows: str | None = None
) -> Path:
    text = "version: 5\n" + target_yaml + _MODELS + (workflows or _ISSUE_WORKFLOWS)
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _without_jira_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("JIRA_TOKEN", "JIRA_EMAIL", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "unused")
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITLAB_TOKEN", "gitlab-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")


# --- config validate: pairings ----------------------------------------------


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_tracker_spellings_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """Omitted and explicit ``{kind: gitlab}`` trackers both validate."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(_write(tmp_path, _gitlab_only_target(tracker=tracker)))
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    assert isinstance(cfg.target, TargetV5)
    assert cfg.target.code_host.kind == "gitlab"
    if tracker == "omitted":
        assert cfg.target.tracker is None
    else:
        assert cfg.target.tracker is not None
        assert cfg.target.tracker.kind == "gitlab"


@pytest.mark.parametrize(
    ("code_kind", "tracker"),
    [("github", "jira"), ("github", "gitlab"), ("gitlab", "github")],
)
def test_refused_pairings_name_the_supported_pairings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_kind: str, tracker: str
) -> None:
    """GitHub+Jira, GitHub+GitLab and GitLab+GitHub refuse, naming pairings."""
    _without_jira_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    target = _gitlab_only_target(tracker=tracker, code_kind=code_kind)
    cfg, faults = load_config(_write(tmp_path, target))
    assert cfg is None
    tracker_faults = [f for f in faults if "tracker" in f.path]
    assert tracker_faults, [(f.path, f.detail) for f in faults]
    detail = " ".join(f.detail for f in tracker_faults)
    assert "supported pairings" in detail
    assert "'github' code-host" in detail
    assert "'gitlab' code-host" in detail
    assert "'jira' tracker" in detail


def test_gitlab_tracker_carries_only_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``{kind: gitlab}`` with another field is refused at target.tracker."""
    _without_jira_env(monkeypatch)
    target = _gitlab_only_target(tracker="gitlab").replace(
        "  tracker: {kind: gitlab}",
        "  tracker:\n    kind: gitlab\n    token-env: OTHER_TOKEN",
    )
    cfg, faults = load_config(_write(tmp_path, target))
    assert cfg is None
    assert any(f.path == "target.tracker" for f in faults), [
        (f.path, f.detail) for f in faults
    ]


def test_jira_with_gitlab_still_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Jira/GitLab arrangement is unchanged by the GitLab-only one."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(_write(tmp_path, _gitlab_only_target(tracker="jira")))
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    assert isinstance(cfg.target, TargetV5)
    assert cfg.target.tracker is not None
    assert cfg.target.tracker.kind == "jira"


def test_published_v5_schema_matches_the_generator() -> None:
    """The committed v5 schema carries the gitlab tracker kind."""
    from coding_agent.workflow.jsonschema import dump_workflow_v5_json_schema

    committed = Path("schemas/workflow-v5.schema.json").read_text(encoding="utf-8")
    assert committed == dump_workflow_v5_json_schema()
    schema = json.loads(committed)
    tracker_kind = schema["properties"]["target"]["properties"]["tracker"][
        "properties"
    ]["kind"]
    assert tracker_kind["enum"] == ["github", "gitlab", "jira"]


# --- config validate: excluded options on the GitLab-only pairing -----------


def _unsupported_cases() -> list[tuple[str, str, str]]:
    return [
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
            "draft delivery",
            _one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps=_OPEN_PR_STEPS.replace("draft: false", "draft: true"),
            ),
            "workflows.implement.steps.open-pr.with.draft",
        ),
    ]


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_refuses_each_excluded_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """Every excluded option refuses on GitLab-only, naming its YAML path."""
    _without_jira_env(monkeypatch)
    for name, workflows_yaml, expected_path in _unsupported_cases():
        config = _write(
            tmp_path,
            _gitlab_only_target(tracker=tracker),
            workflows=workflows_yaml,
        )
        cfg, faults = load_config(config)
        paths = [fault.path for fault in faults]
        assert cfg is None, name
        assert expected_path in paths, (
            name,
            [(fault.path, fault.detail) for fault in faults],
        )


def _round_handoff_and_inherited_work_yaml() -> str:
    """Enabled Round Handoff plus ``report-inherited-work: true`` (#995)."""
    return _one_workflow(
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
        with: {report-inherited-work: true}
        routes:
          pushed: {end: unfinished,
            round-handoff: {kind: ai-assisted, note: ai-note.handoff.note}}
          no-changes-with-handoff: open-pr
          no-changes: {end: unfinished, round-handoff: {kind: hard}}
          unavailable-revision: {end: blocked}
      open-pr:
        operation: open-pull-request
        with: {body: process.done.summary, draft: false}
        routes:
          opened: {end: completed}
          already-open: {end: completed}
          unavailable-revision: {end: blocked}
""",
    )


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_accepts_round_handoff_and_inherited_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """#995: both options validate on GitLab-only, omitted or explicit."""
    _without_jira_env(monkeypatch)
    config = _write(
        tmp_path,
        _gitlab_only_target(tracker=tracker),
        workflows=_round_handoff_and_inherited_work_yaml(),
    )
    cfg, faults = load_config(config)
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_accepts_skip_open_agent_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """#996: ``skip-open-agent-pr: true`` validates on GitLab-only (both spellings)."""
    _without_jira_env(monkeypatch)
    config = _write(
        tmp_path,
        _gitlab_only_target(tracker=tracker),
        workflows=_one_workflow(
            input_line=(
                "{type: issue, label: agent:implement,"
                " skip-open-agent-pr: true}"
            ),
            steps=_AGENT_WORK,
        ),
    )
    cfg, faults = load_config(config)
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    assert cfg.workflows["implement"].input.skip_open_agent_pr is True


_ENABLE_AUTO_MERGE_STEPS = """\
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
"""


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
@pytest.mark.parametrize("method", ["squash", "merge"])
def test_gitlab_only_accepts_issue_enable_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str, method: str
) -> None:
    """#998: GitLab-only `issue` + squash/merge validates."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker=tracker),
            workflows=_one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps=_ENABLE_AUTO_MERGE_STEPS.replace("method: squash", f"method: {method}"),
            ),
        )
    )
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    assert cfg.workflows["implement"].steps["auto-merge"].with_method == method


def test_gitlab_only_refuses_enable_auto_merge_on_pull_request_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#998: input-MR auto-merge stays refused (ADR 0042), at `.operation`."""
    _without_jira_env(monkeypatch)
    steps = """\
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: auto-merge}
      auto-merge:
        operation: enable-auto-merge
        with: {method: squash}
        routes: {enabled: {end: completed},
          already-enabled: {end: completed},
          unavailable: {end: completed}}
"""
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(),
            workflows=_one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                steps=steps,
            ),
        )
    )
    assert cfg is None
    assert "workflows.implement.steps.auto-merge.operation" in {
        f.path for f in faults
    }


def test_gitlab_only_refuses_rebase_method_at_with_method(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#998: `method: rebase` refuses at `.with.method` on GitLab-only."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(),
            workflows=_one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps=_ENABLE_AUTO_MERGE_STEPS.replace(
                    "method: squash", "method: rebase"
                ),
            ),
        )
    )
    assert cfg is None
    assert "workflows.implement.steps.auto-merge.with.method" in {
        f.path for f in faults
    }


def test_jira_gitlab_still_refuses_enable_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#998: Jira/GitLab keeps its refusal at `.operation`."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker="jira"),
            workflows=_one_workflow(
                input_line="{type: issue, label: agent:implement}",
                steps=_ENABLE_AUTO_MERGE_STEPS,
            ),
        )
    )
    assert cfg is None
    assert "workflows.implement.steps.auto-merge.operation" in {
        f.path for f in faults
    }


def _resume_workflow_yaml() -> str:
    """The GitLab-only merge shape (#948/#949, repaired for #969).

    Pull-request input on the human Selection Label ``agent:merge`` with
    ``drafts: exclude`` and the ``[red, none]`` CI filter, ``ci-resume``
    entering at the ``read-base-conflict`` step, ``red`` routing to the
    ``resolve`` agent (which can edit files and receives the CI facts),
    and a ``confirm`` CI read on the pushed head. No Relay Label, no
    auto-merge, no review: the merge request stays open under its own
    merge policy.
    """
    return _one_workflow(
        input_line=(
            "{type: pull-request, label: agent:merge, drafts: exclude,"
            " ci-status: [red, none]}"
        ),
        start="conflict",
        extra=(
            "    ci-resume: {max-resumes: 2, label: 'ci:resume',"
            " entry: conflict}\n"
        ),
        steps="""\
      conflict:
        operation: read-base-conflict
        routes: {conflicting: sync, clear: ci, unknown: ci}
      sync:
        operation: update-from-base
        routes: {merged: resolve, conflicted: resolve, up-to-date: ci}
      ci:
        operation: read-ci-status
        routes: {red: resolve, green: {end: completed},
          pending: {end: unfinished}, none: {end: unfinished}}
      resolve:
        agent:
          tools: [workspace-read, workspace-write]
          inputs:
            - optional: ci.facts
            - optional: sync.facts
            - optional: conflict.facts
          results:
            fixed: {summary: document}
        routes: {fixed: push}
      push:
        operation: commit-and-push
        routes: {pushed: confirm, no-changes: confirm,
          stale-head: {end: failed}}
      confirm:
        operation: read-ci-status
        routes: {red: {end: failed}, green: {end: completed},
          pending: {end: unfinished}, none: {end: unfinished}}
""",
    )


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_accepts_pull_request_ci_resume_and_ci_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """#948/#949: the merge shape validates on GitLab-only, both trackers."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker=tracker),
            workflows=_resume_workflow_yaml(),
        )
    )
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    workflow = cfg.workflows["implement"]
    assert workflow.input.type == "pull-request"
    assert workflow.input.label == "agent:merge"
    assert workflow.input.drafts == "exclude"
    assert workflow.input.ci_status == ("red", "none")
    assert workflow.input.relay_label is None
    assert workflow.ci_resume is not None
    assert workflow.ci_resume.entry == "conflict"
    assert workflow.steps["confirm"].operation == "read-ci-status"
    assert workflow.steps["ci"].operation == "read-ci-status"
    assert workflow.steps["conflict"].operation == "read-base-conflict"
    assert workflow.steps["push"].operation == "commit-and-push"
    operations = {step.operation for step in workflow.steps.values()}
    assert "enable-auto-merge" not in operations
    assert "publish-review" not in operations


def test_gitlab_only_pull_request_without_ci_resume_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain pull-request Workflow validates on GitLab-only, no ci-resume."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(),
            workflows=_one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
        )
    )
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None


def test_jira_gitlab_still_refuses_pull_request_ci_resume_and_ci_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same #948/#949 shape still faults on Jira/GitLab, path by path."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker="jira"),
            workflows=_resume_workflow_yaml(),
        )
    )
    assert cfg is None
    paths = {fault.path for fault in faults}
    assert {
        "workflows.implement.input.type",
        "workflows.implement.input.drafts",
        "workflows.implement.input.ci-status",
        "workflows.implement.ci-resume",
        "workflows.implement.steps.ci.operation",
        "workflows.implement.steps.confirm.operation",
        "workflows.implement.steps.conflict.operation",
    } <= paths, [(fault.path, fault.detail) for fault in faults]


@pytest.mark.parametrize("drafts", ["include", "exclude"])
@pytest.mark.parametrize(
    "ci_status",
    ["[red]", "[green]", "[pending]", "[none]", "[red, none]",
     "[red, green, pending, none]"],
)
def test_gitlab_only_accepts_drafts_and_ci_status_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drafts: str, ci_status: str
) -> None:
    """#949: both drafts values and every admissible CI list validate."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(),
            workflows=_one_workflow(
                input_line=(
                    "{type: pull-request, label: agent:merge,"
                    f" drafts: {drafts}, ci-status: {ci_status}}}"
                ),
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
        )
    )
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None


@pytest.mark.parametrize("drafts", ["include", "exclude"])
@pytest.mark.parametrize("ci_status", ["[red]", "[none]"])
def test_jira_gitlab_refuses_drafts_and_ci_status_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drafts: str,
    ci_status: str,
) -> None:
    """#949: Jira/GitLab still refuses both options at their YAML paths."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker="jira"),
            workflows=_one_workflow(
                input_line=(
                    "{type: pull-request, label: agent:merge,"
                    f" drafts: {drafts}, ci-status: {ci_status}}}"
                ),
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
        )
    )
    assert cfg is None
    paths = {fault.path for fault in faults}
    assert "workflows.implement.input.drafts" in paths, [
        (fault.path, fault.detail) for fault in faults
    ]
    assert "workflows.implement.input.ci-status" in paths, [
        (fault.path, fault.detail) for fault in faults
    ]


def _ops_guide_merge_example() -> str:
    """The complete v5 merge example printed in the operator guide."""
    import re

    text = Path("docs/ops/workflow-configuration.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", text, flags=re.DOTALL)
    for block in blocks:
        if (
            "agent:merge" in block
            and "version: 5" in block
            and "ci-status: [red, none]" in block
        ):
            return cast(str, block)
    raise AssertionError("no GitLab-only merge example in the operator guide")


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_ops_guide_gitlab_only_merge_example_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """#949: the exact YAML printed in the ops guide validates as printed."""
    _without_jira_env(monkeypatch)
    example = _ops_guide_merge_example()
    if tracker == "gitlab":
        assert example.count("  base-branch: main") == 1, example
        example = example.replace(
            "  base-branch: main",
            "  tracker: {kind: gitlab}\n  base-branch: main",
            1,
        )
    path = tmp_path / "workflows.yaml"
    path.write_text(example, encoding="utf-8")
    cfg, faults = load_config(path)
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    workflow = cfg.workflows["merge"]
    assert workflow.input.label == "agent:merge"
    assert workflow.input.drafts == "exclude"
    assert workflow.input.ci_status == ("red", "none")
    assert workflow.input.relay_label is None
    assert workflow.ci_resume is not None
    assert workflow.ci_resume.entry == "conflict"
    assert workflow.ci_resume.label == "ci:resume"
    assert workflow.ci_resume.max_resumes == 2
    assert workflow.start == "conflict"
    assert workflow.steps["push"].operation == "commit-and-push"
    assert workflow.steps["conflict"].operation == "read-base-conflict"
    assert workflow.steps["conflict"].routes["conflicting"].step == "sync"
    assert workflow.steps["conflict"].routes["clear"].step == "ci"
    assert workflow.steps["conflict"].routes["unknown"].step == "ci"
    assert workflow.steps["sync"].operation == "update-from-base"
    assert workflow.steps["sync"].routes["merged"].step == "resolve"
    assert workflow.steps["sync"].routes["conflicted"].step == "resolve"
    assert workflow.steps["sync"].routes["up-to-date"].step == "ci"
    resolve = workflow.steps["resolve"]
    assert resolve.agent is not None
    assert resolve.agent.instructions == ()
    assert resolve.agent.tools == ("workspace-read", "workspace-write")
    assert [(ref.reference, ref.optional) for ref in resolve.agent.inputs] == [
        ("ci.facts", True),
        ("sync.facts", True),
        ("conflict.facts", True),
    ]
    assert resolve.agent.results == {"fixed": {"summary": "document"}}
    assert resolve.routes["fixed"].step == "push"
    assert workflow.steps["push"].routes["pushed"].step == "confirm"
    assert workflow.steps["push"].routes["no-changes"].step == "confirm"
    assert workflow.steps["push"].routes["stale-head"].end == "failed"
    ci = workflow.steps["ci"]
    assert ci.operation == "read-ci-status"
    assert ci.routes["red"].step == "resolve"
    assert ci.routes["red"].end is None
    assert ci.routes["green"].end == "completed"
    assert ci.routes["pending"].end == "unfinished"
    assert ci.routes["none"].end == "unfinished"
    confirm = workflow.steps["confirm"]
    assert confirm.operation == "read-ci-status"
    assert confirm.routes["red"].end == "failed"
    assert confirm.routes["green"].end == "completed"
    assert confirm.routes["pending"].end == "unfinished"
    assert confirm.routes["none"].end == "unfinished"


_ISSUE_TO_PR_RELAY_WORKFLOWS = """\
workflows:
  implement:
    model: sonnet
    input: {type: issue, label: ready-for-agent}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      completed: {labels: [agent-pr-open], relay: merge}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: open-pr}
      open-pr:
        operation: open-pull-request
        with: {body: work.done.summary, draft: false}
        routes: {opened: {end: completed}, already-open: {end: completed}, unavailable-revision: {end: failed}}
  merge:
    model: sonnet
    input: {type: pull-request, label: agent:merge, relay-label: relay:merge, ci-status: [red, none]}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        operation: read-ci-status
        routes: {red: {end: completed}, green: {end: completed}, pending: {end: unfinished}, none: {end: completed}}
"""


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_accepts_issue_to_pull_request_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """#997: relay-label on a PR Workflow and an issue sender relay validate."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker=tracker),
            workflows=_ISSUE_TO_PR_RELAY_WORKFLOWS,
        )
    )
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    assert cfg.workflows["implement"].relays == {"completed": "merge"}
    assert cfg.workflows["merge"].input.relay_label == "relay:merge"


def test_gitlab_only_still_refuses_pull_request_sender_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#997: pull-request -> pull-request Relay stays refused, by YAML path."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(),
            workflows=_one_workflow(
                input_line="{type: pull-request, label: agent:review}",
                extra=(
                    "    outcomes:\n"
                    "      completed: {labels: [reviewed], relay: implement}\n"
                ),
                steps=_PULL_REQUEST_AGENT_WORK,
            ),
        )
    )
    assert cfg is None
    assert "workflows.implement.outcomes.completed.relay" in [
        fault.path for fault in faults
    ]


def test_jira_gitlab_issue_to_pull_request_relay_faults_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#997: the Jira/GitLab pairing keeps its refusals, with no relay paths."""
    _without_jira_env(monkeypatch)
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker="jira"),
            workflows=_ISSUE_TO_PR_RELAY_WORKFLOWS,
        )
    )
    assert cfg is None
    paths = [fault.path for fault in faults]
    assert "workflows.merge.input.type" in paths
    assert "workflows.merge.input.relay-label" not in paths
    assert "workflows.implement.outcomes.completed.relay" not in paths


def test_gitlab_only_issue_to_issue_relay_still_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#948 narrows only the pull-request Relay refusal; issue Relay stays."""
    _without_jira_env(monkeypatch)
    workflows = """\
workflows:
  triage:
    model: sonnet
    input: {type: issue, label: agent:triage}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      completed: {labels: [triage-done], relay: implement}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        operation: check-readiness
        routes: {ready: {end: completed}, not-ready: {end: blocked}}
  implement:
    model: sonnet
    input: {type: issue, label: ready-for-agent, relay-label: triaged}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        operation: check-readiness
        routes: {ready: {end: completed}, not-ready: {end: blocked}}
"""
    cfg, faults = load_config(
        _write(tmp_path, _gitlab_only_target(), workflows=workflows)
    )
    assert faults == [], [(fault.path, fault.detail) for fault in faults]
    assert cfg is not None
    assert cfg.workflows["triage"].relays == {"completed": "implement"}


def test_excluded_options_still_refused_with_jira_and_allowed_with_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One excluded option: refused with Jira (as before), allowed on GitHub."""
    _without_jira_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    workflows_yaml = _one_workflow(
        input_line=(
            "{type: issue, label: agent:implement, skip-open-agent-pr: true}"
        ),
        steps=_AGENT_WORK,
    )
    cfg, faults = load_config(
        _write(tmp_path, _gitlab_only_target(tracker="jira"), workflows=workflows_yaml)
    )
    assert cfg is None
    assert "workflows.implement.input.skip-open-agent-pr" in [
        f.path for f in faults
    ]
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker="omitted", code_kind="github"),
            workflows=workflows_yaml,
        )
    )
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_description_blockers_validates_on_the_gitlab_only_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str
) -> None:
    """§5.3 (#939): the setting is accepted on the GitLab tracker."""
    _without_jira_env(monkeypatch)
    workflows_yaml = _one_workflow(
        input_line=(
            "{type: issue, label: agent:implement, description-blockers: true}"
        ),
        steps=_AGENT_WORK,
    )
    cfg, faults = load_config(
        _write(tmp_path, _gitlab_only_target(tracker=tracker), workflows=workflows_yaml)
    )
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    assert cfg.workflows["implement"].input.description_blockers is True


@pytest.mark.parametrize(
    ("tracker", "code_kind"),
    [("jira", "gitlab"), ("omitted", "github")],
    ids=["jira-tracker", "github"],
)
def test_description_blockers_refused_off_the_gitlab_tracker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str, code_kind: str
) -> None:
    """§5.3 (#939): off GitLab the setting refuses, naming its YAML path."""
    _without_jira_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    workflows_yaml = _one_workflow(
        input_line=(
            "{type: issue, label: agent:implement, description-blockers: true}"
        ),
        steps=_AGENT_WORK,
    )
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker=tracker, code_kind=code_kind),
            workflows=workflows_yaml,
        )
    )
    assert cfg is None
    assert "workflows.implement.input.description-blockers" in [
        f.path for f in faults
    ]


def test_description_blockers_refused_on_a_pull_request_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§5.3 (#939): the setting applies to issue inputs only."""
    _without_jira_env(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    workflows_yaml = _one_workflow(
        input_line=(
            "{type: pull-request, label: agent:review,"
            " description-blockers: true}"
        ),
        steps=_PULL_REQUEST_AGENT_WORK,
    )
    cfg, faults = load_config(
        _write(
            tmp_path,
            _gitlab_only_target(tracker="omitted", code_kind="github"),
            workflows=workflows_yaml,
        )
    )
    assert cfg is None
    assert "workflows.implement.input.description-blockers" in [
        f.path for f in faults
    ]


def test_gitlab_only_issue_ready_merge_request_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue input with ready (non-draft) MR delivery validates."""
    _without_jira_env(monkeypatch)
    workflows_yaml = _one_workflow(
        input_line="{type: issue, label: agent:implement}",
        steps=_OPEN_PR_STEPS,
    )
    cfg, faults = load_config(
        _write(tmp_path, _gitlab_only_target(), workflows=workflows_yaml)
    )
    assert faults == [], [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None


# --- GitLab startup probes (require_issues) ---------------------------------


def _claimable_client() -> FakeGitLabClient:
    """The project at PROJECT_ID with issue 30 claimable and readable."""
    client = seeded_gitlab_client()
    client.users[8] = user_payload(8, "human-two")
    issue = client.issues[NUMBER]
    issue["assignees"] = []
    issue["labels"] = [LABEL]
    client.notes[NUMBER] = []
    client.links[NUMBER] = []
    client.label_events[NUMBER] = [
        {
            "id": 1,
            "action": "add",
            "label": {"name": LABEL},
            "user": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
            "created_at": "2026-10-01T00:00:00Z",
        }
    ]
    client.calls.clear()
    return client


def test_gitlab_only_probes_verify_identity_project_and_issue_reads() -> None:
    """Numeric identity, project, role, issues and facets read; no writes."""
    client = _claimable_client()
    result = run_gitlab_startup_checks(
        client,  # type: ignore[arg-type]
        instance_url=client.instance_url,
        project_path=client.project_path,
        base_branch="main",
        require_issues=True,
    )
    assert result.identity.account_id == AGENT_ID
    assert result.identity.username == AGENT_LOGIN
    assert result.project.project_id == client.project_id
    assert result.project.issues_enabled is True
    assert result.project.project_access_level is not None
    assert result.project.project_access_level >= 30
    assert all(call.startswith("GET ") for call in client.calls)
    assert any(call.endswith("/issues/30") for call in client.calls)
    assert any("/issues/30/resource_label_events" in call for call in client.calls)
    assert any("/issues/30/links" in call for call in client.calls)
    assert any("/issues/30/notes" in call for call in client.calls)


def test_gitlab_only_probes_pass_with_no_issue_to_read() -> None:
    """The facet reads are skipped where no issue exists to read."""
    client = _claimable_client()
    client.issues = {}
    assert check_issue_access(client, client.project_id) is None  # type: ignore[arg-type]


def test_gitlab_only_probes_refuse_disabled_issues_and_low_role() -> None:
    """Issues off, or below Developer, refuses naming role and category."""
    client = _claimable_client()
    client.issues_enabled = False
    with pytest.raises(StartupCheckFailed) as excinfo:
        run_gitlab_startup_checks(
            client,  # type: ignore[arg-type]
            instance_url=client.instance_url,
            project_path=client.project_path,
            base_branch="main",
            require_issues=True,
        )
    assert excinfo.value.category == "configuration"
    assert excinfo.value.role == "tracker"
    assert "issues_enabled" in str(excinfo.value)
    assert "gitlab" in str(excinfo.value)

    client = _claimable_client()
    client.project_access_level = 20
    with pytest.raises(StartupCheckFailed) as excinfo:
        run_gitlab_startup_checks(
            client,  # type: ignore[arg-type]
            instance_url=client.instance_url,
            project_path=client.project_path,
            base_branch="main",
            require_issues=True,
        )
    assert excinfo.value.category == "permission-refusal"
    assert "Developer" in str(excinfo.value)


def test_gitlab_only_probes_refuse_unreadable_issue_facet() -> None:
    """An unreadable notes facet refuses naming the field and category."""
    client = _claimable_client()
    client.forced[("GET", f"/projects/{client.project_id}/issues/30/notes")] = (
        403,
        {},
    )
    with pytest.raises(StartupCheckFailed) as excinfo:
        run_gitlab_startup_checks(
            client,  # type: ignore[arg-type]
            instance_url=client.instance_url,
            project_path=client.project_path,
            base_branch="main",
            require_issues=True,
        )
    assert excinfo.value.category == "read-failure"
    assert "notes" in str(excinfo.value)
    assert "30" in str(excinfo.value)


def test_jira_arrangement_probes_do_not_require_gitlab_issues() -> None:
    """Without ``require_issues`` a project may keep GitLab issues off."""
    client = _claimable_client()
    client.issues_enabled = False
    client.project_access_level = 20
    result = run_gitlab_startup_checks(
        client,  # type: ignore[arg-type]
        instance_url=client.instance_url,
        project_path=client.project_path,
        base_branch="main",
    )
    assert result.project.project_id == client.project_id


def test_merge_close_notices_name_each_nonclosing_condition() -> None:
    """Non-default base and automatic closing off each notice; default none."""
    client = _claimable_client()
    project = run_gitlab_startup_checks(
        client,  # type: ignore[arg-type]
        instance_url=client.instance_url,
        project_path=client.project_path,
        base_branch="main",
        require_issues=True,
    ).project
    assert merge_close_notices(project, "main") == ()
    assert len(merge_close_notices(project, "develop")) == 1
    assert "default branch" in merge_close_notices(project, "develop")[0]
    client.autoclose_referenced_issues = False
    project = run_gitlab_startup_checks(
        client,  # type: ignore[arg-type]
        instance_url=client.instance_url,
        project_path=client.project_path,
        base_branch="main",
        require_issues=True,
    ).project
    notices = merge_close_notices(project, "main")
    assert len(notices) == 1
    assert "automatic closing" in notices[0]


def test_recorded_project_payload_gives_the_automatic_closing_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live CE payload (#884) carries the field names startup reads."""
    recorded = json.loads(
        (
            Path(__file__).parent / "fixtures/gitlab/project_autoclose_off_200.json"
        ).read_text()
    )
    client = _claimable_client()
    client.project_path = recorded["path_with_namespace"]
    monkeypatch.setattr(client, "project_payload", lambda: recorded)
    project, _ = resolve_project(client, client.project_path)  # type: ignore[arg-type]
    assert project.default_branch == "main"
    assert project.issues_enabled is True
    assert project.project_access_level == 30
    notices = merge_close_notices(project, "main")
    assert len(notices) == 1
    assert "automatic closing" in notices[0]


# --- bindings ---------------------------------------------------------------


def _gitlab_bindings(**overrides: Any) -> dict[str, dict[str, object]]:
    kwargs: dict[str, Any] = {
        "endpoint": INSTANCE,
        "repository": GITLAB_PATH,
        "repository_id": PROJECT_ID,
        "account_id": 7,
        "account_login": "agent-bot",
        "base_branch": "main",
        "token_env": "GITLAB_TOKEN",
        "tracker_write_address": f"{INSTANCE}/api/v4/projects/{PROJECT_ID}/issues",
        "code_host_write_address": f"{INSTANCE}/{GITLAB_PATH}.git",
    }
    kwargs.update(overrides)
    return build_verified_gitlab_bindings(**kwargs)


def test_gitlab_only_bindings_pin_both_roles() -> None:
    """Both roles pin provider gitlab, endpoint, path/id, identity, writes."""
    bindings = _gitlab_bindings()
    for role in ("tracker", "code_host"):
        assert bindings[role]["provider"] == "gitlab"
        assert bindings[role]["endpoint"] == INSTANCE
        assert bindings[role]["repository"] == GITLAB_PATH
        assert bindings[role]["repository_id"] == PROJECT_ID
        assert bindings[role]["account_id"] == 7
        assert bindings[role]["account_login"] == "agent-bot"
    assert str(bindings["tracker"]["write_address"]).endswith("/issues")
    assert str(bindings["code_host"]["write_address"]).endswith(".git")
    # A rotated token proving the same bot user recovers: the secret value
    # is never pinned, so identical verified facts agree.
    assert find_binding_mismatch(bindings, _gitlab_bindings()) is None
    changed_project = _gitlab_bindings(repository_id=99)
    mismatch = find_binding_mismatch(bindings, changed_project)
    assert mismatch is not None
    assert mismatch[0] == "tracker" and mismatch[1] == "repository_id"
    changed_account = _gitlab_bindings(account_id=8)
    mismatch = find_binding_mismatch(bindings, changed_account)
    assert mismatch is not None and mismatch[1] == "account_id"
    changed_instance = _gitlab_bindings(endpoint="https://other.example.com")
    mismatch = find_binding_mismatch(bindings, changed_instance)
    assert mismatch is not None and mismatch[1] == "endpoint"


def test_switch_from_jira_arrangement_refuses_before_recovery_reads(
    tmp_path: Path,
) -> None:
    """Archived Jira bindings vs current GitLab-only refuse before any read."""
    client = _claimable_client()
    client.project_id = PROJECT_ID
    from support.fake_gitlab import make_gitlab_tracker

    tracker = make_gitlab_tracker(client)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        cfg, faults = load_config(_write(tmp_path, _gitlab_only_target()))
        assert faults == [] and cfg is not None
        workflow = cfg.workflows["implement"]
        jira_bindings = build_verified_jira_gitlab_bindings(
            tracker_endpoint="https://example.atlassian.net",
            tracker_project_key="PROJ",
            tracker_project_id="10001",
            tracker_cloud_id="00000000-0000-0000-0000-000000000000",
            tracker_account_id="opaque-id",
            tracker_account_login="Agent",
            tracker_token_env="JIRA_TOKEN",
            tracker_write_address="https://example.atlassian.net/rest/api/3/issue",
            code_host_endpoint=INSTANCE,
            code_host_repository=GITLAB_PATH,
            code_host_repository_id=PROJECT_ID,
            code_host_account_id=7,
            code_host_account_login="agent-bot",
            code_host_token_env="GITLAB_TOKEN",
            code_host_write_address=f"{INSTANCE}/{GITLAB_PATH}.git",
            base_branch="main",
        )
        loaded = LoadedWorkflowConfiguration(
            path=Path("workflows.yaml"), raw=b"", config=cfg
        )
        record = build_effective_configuration(
            make_run_inputs(loaded),
            workflow=workflow,
            pin=TEST_PIN,
            prices=TEST_PRICES,
            bindings=jira_bindings,
        )
        ledger.open_attempt("implement#30/1", effective_configuration=record)
        calls_before = list(client.calls)
        with pytest.raises(BindingMismatchRefused) as excinfo:
            recover_unfinished_step_attempts(
                inputs=tracker,
                code_host=tracker,
                ledger=ledger,
                workflow=workflow,
                current_bindings=_gitlab_bindings(),
            )
        assert "implement#30/1" in str(excinfo.value)
        assert "tracker" in str(excinfo.value)
        assert "provider" in str(excinfo.value)
        # No recovery read or write reached the tracker.
        assert client.calls == calls_before
        assert ledger.get_attempt("implement#30/1").state == "open"
    finally:
        ledger.close()


# --- worker startup phases ---------------------------------------------------


def _deployment(tmp_path: Path) -> SkillDeploymentCheck:
    return SkillDeploymentCheck(
        policy=tmp_path / "skill-policy.json",
        bundle_dir=tmp_path / "bundle",
        home=tmp_path / "home",
    )


def _write_matrix(tmp_path: Path) -> Path:
    path = tmp_path / "toolchain-matrix.json"
    path.write_text(
        json.dumps(
            {
                "schema": 2,
                "toolchains": {
                    "python": {
                        "version": "3.13.9",
                        "package_managers": {"uv": {"version": "0.12.8"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


@contextmanager
def _open_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tracker: str = "omitted",
) -> Iterator[tuple[_StartupState, WorkerFakes, Path]]:
    """A fresh startup state for a GitLab-only config, Jira vars absent."""
    _without_jira_env(monkeypatch)
    config = _write(tmp_path, _gitlab_only_target(tracker=tracker))
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    fakes = make_worker_ports(model=ScriptedModel([]))
    stack = ExitStack()
    try:
        state = _StartupState(
            config=config,
            workflow="implement",
            state_dir=state_dir,
            skill_deployment=_deployment(tmp_path),
            toolchain_matrix_path=None,
            ports=fakes.ports,
            stack=stack,
        )
        state.startup_started = time.monotonic()
        yield state, fakes, config
    finally:
        stack.close()


def _mock_gitlab_api(
    requests_mock: Any,
    *,
    issues_enabled: bool = True,
    access_level: int = 40,
    default_branch: str = "main",
    auto_close: bool = True,
    with_issue: bool = True,
) -> None:
    api = f"{INSTANCE}/api/v4"
    encoded = "group%2Fsubgroup%2Fproject"
    requests_mock.get(f"{api}/user", json={"id": 7, "username": "agent-bot"})
    payload = {
        "id": PROJECT_ID,
        "path_with_namespace": GITLAB_PATH,
        "http_url_to_repo": f"{INSTANCE}/{GITLAB_PATH}.git",
        "default_branch": default_branch,
        "issues_enabled": issues_enabled,
        "autoclose_referenced_issues": auto_close,
        "permissions": {
            "project_access": {"access_level": access_level},
            "group_access": None,
        },
    }
    requests_mock.get(f"{api}/projects/{encoded}", json=payload)
    requests_mock.get(f"{api}/projects/{PROJECT_ID}", json=payload)
    requests_mock.get(
        f"{api}/projects/{PROJECT_ID}/merge_requests?state=opened&per_page=1",
        json=[],
    )
    requests_mock.get(
        f"{api}/projects/{PROJECT_ID}/repository/branches/main", json={"name": "main"}
    )
    issues = [{"iid": NUMBER, "title": "a title"}] if with_issue else []
    requests_mock.get(
        f"{api}/projects/{PROJECT_ID}/issues?per_page=1", json=issues
    )
    if with_issue:
        requests_mock.get(
            f"{api}/projects/{PROJECT_ID}/issues/{NUMBER}",
            json={"iid": NUMBER, "title": "a title"},
        )
        for suffix in ("resource_label_events", "links", "notes"):
            requests_mock.get(
                f"{api}/projects/{PROJECT_ID}/issues/{NUMBER}/{suffix}?per_page=1",
                json=[],
            )


def _run_prefix_through_checks(
    state: _StartupState, config: Path, tmp_path: Path
) -> None:
    _startup_phase_configuration(state, config=config, workflow="implement")
    _startup_phase_redaction_registry(state, config=config)
    _startup_phase_volume_lock(state, state_dir=state.state_dir, stack=state.stack)
    _startup_phase_operator_store(
        state, state_dir=state.state_dir, stack=state.stack
    )
    _startup_phase_toolchain_matrix(
        state, toolchain_matrix_path=_write_matrix(tmp_path)
    )
    _startup_phase_project_profile(state, config=config)
    _startup_phase_skill_bundle(
        state, skill_deployment=state.skill_deployment, ports=state.ports
    )
    _startup_phase_credentials(state, config=config)
    _startup_phase_github_checks(state, config=config, ports=state.ports)


@pytest.mark.parametrize("tracker", ["omitted", "gitlab"])
def test_gitlab_only_startup_phases_pin_bindings_and_need_no_jira(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests_mock: Any, tracker: str
) -> None:
    """Full startup: one credential, GitLab tracker, pinned v5 bindings."""
    with _open_state(tmp_path, monkeypatch, tracker=tracker) as (state, _fakes, config):
        _mock_gitlab_api(requests_mock)
        _run_prefix_through_checks(state, config, tmp_path)
        assert _is_gitlab_only_arrangement(state)
        # The one credential was registered for redaction before use.
        assert state.early_registry is not None
        assert "GITLAB_TOKEN" in state.early_registry.names
        assert state.tracker_token_env is None
        assert state.tracker_email_env is None
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        _startup_phase_provider_capability(state, config=config, ports=state.ports)
        _startup_phase_run_ledger(state, state_dir=state.state_dir, stack=state.stack)
        assert state.pinned_configuration is not None
        bindings = effective_bindings(state.pinned_configuration)
        assert bindings is not None
        assert bindings["tracker"]["provider"] == "gitlab"
        assert bindings["code_host"]["provider"] == "gitlab"
        assert bindings["tracker"]["repository"] == GITLAB_PATH
        assert bindings["tracker"]["repository_id"] == PROJECT_ID
        assert bindings["tracker"]["account_id"] == 7
        assert bindings["tracker"]["endpoint"] == INSTANCE
        assert str(bindings["tracker"]["write_address"]).endswith(
            f"/projects/{PROJECT_ID}/issues"
        )
        assert bindings["code_host"]["write_address"] == (
            f"{INSTANCE}/{GITLAB_PATH}.git"
        )
        _startup_phase_archive_repair(state, state_dir=state.state_dir)
        _startup_phase_startup_recovery(state)
        _startup_phase_finalize_ready_assemble(
            state, state_dir=state.state_dir, ports=state.ports, stack=state.stack
        )
        ready = _startup_phase_finalize_ready(
            state, state_dir=state.state_dir, ports=state.ports, stack=state.stack
        )
        assert getattr(ready.tracker, "is_gitlab_tracker", False) is True
        assert getattr(ready.code_host, "is_gitlab_code_host", False) is True
        assert ready.identity.account_id == 7
        assert ready.claim_config.agent_id == 7
        assert ready.claim_config.agent_login == "agent-bot"
        # The credential is withheld from project processes.
        ran = ready.command_runner.run(
            "echo token=[$GITLAB_TOKEN]", cwd=tmp_path, timeout_seconds=10
        )
        assert "gitlab-secret-value" not in ran.stdout
        # Startup made no writes: every provider call was a GET.
        assert requests_mock.request_history
        assert all(r.method == "GET" for r in requests_mock.request_history)


def test_gitlab_only_startup_both_spellings_pin_the_same_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Omitted and explicit gitlab trackers resolve to identical bindings."""
    pinned: list[Any] = []
    for index, tracker in enumerate(("omitted", "gitlab")):
        sub = tmp_path / str(index)
        sub.mkdir()
        with _open_state(sub, monkeypatch, tracker=tracker) as (state, _f, config):
            _mock_gitlab_api(requests_mock)
            _run_prefix_through_checks(state, config, sub)
            _startup_phase_project_profile_deferred(state, ports=state.ports)
            _startup_phase_provider_capability(
                state, config=config, ports=state.ports
            )
            _startup_phase_run_ledger(
                state, state_dir=state.state_dir, stack=state.stack
            )
            assert state.pinned_configuration is not None
            pinned.append(effective_bindings(state.pinned_configuration))
    assert pinned[0] is not None and pinned[0] == pinned[1]


def test_gitlab_only_startup_refusals_name_role_provider_and_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """Disabled issues refuse at startup naming role, provider, category."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _mock_gitlab_api(requests_mock, issues_enabled=False)
        with pytest.raises(StartupRefused) as excinfo:
            _run_prefix_through_checks(state, config, tmp_path)
        message = str(excinfo.value)
        assert "role tracker" in message
        assert "provider gitlab" in message
        assert "issues_enabled" in message
        assert "category configuration" in message


def test_gitlab_only_startup_refuses_reporter_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests_mock: Any
) -> None:
    """A reported role below Developer refuses naming the category."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _mock_gitlab_api(requests_mock, access_level=20)
        with pytest.raises(StartupRefused) as excinfo:
            _run_prefix_through_checks(state, config, tmp_path)
        message = str(excinfo.value)
        assert "Developer" in message
        assert "category permission-refusal" in message


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"default_branch": "develop"}, "not the project's default branch"),
        ({"auto_close": False}, "automatic closing is turned off"),
    ],
)
def test_gitlab_only_startup_notices_when_merge_will_not_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    requests_mock: Any,
    capsys: pytest.CaptureFixture[str],
    kwargs: dict[str, Any],
    needle: str,
) -> None:
    """A non-closing merge prints a notice, never a refusal."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _mock_gitlab_api(requests_mock, **kwargs)
        _run_prefix_through_checks(state, config, tmp_path)
        captured = capsys.readouterr()
        assert needle in captured.err
        assert "notice" in captured.err


# --- operator diagnostics ----------------------------------------------------


def _started_at() -> datetime:
    return datetime(2026, 11, 6, 8, 0, 0, tzinfo=UTC)


def test_operator_diagnostics_read_gitlab_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``next issue`` commits and ``queue`` lists from GitLab issues."""
    _without_jira_env(monkeypatch)
    client = _claimable_client()
    from support.fake_gitlab import make_gitlab_tracker

    tracker = make_gitlab_tracker(client)
    ledger_path = tmp_path / "run-ledger.sqlite3"
    ledger = RunLedger(ledger_path)
    store = OperatorStore(ledger_path)
    store.write_instance_metadata(
        target_repository=client.project_path, process_started_at=_started_at()
    )
    try:
        config = ClaimConfig(
            workflow_id="implement",
            input_type="issue",
            selection_label=LABEL,
            base_branch="main",
            agent_login=tracker.agent_login,
            agent_id=tracker.agent_id,
            effective_configuration={"workflow": "implement"},
        )
        # The listener tracker for a GitLab-only state is its GitLab tracker.
        with _open_state(tmp_path / "state2", monkeypatch) as (state, fakes, _c):
            _startup_phase_configuration(
                state, config=state.config, workflow="implement"
            )
            assert _is_gitlab_only_arrangement(state)
            state.tracker = tracker
            assert _listener_tracker_for(state, fakes.ports) is tracker

        def factory() -> Any:
            return tracker

        live = LiveView(process_started_at=_started_at())
        live.set_ready()
        next_request = (
            json.dumps(
                {
                    "op": "next",
                    "request_id": "req-gitlab-1",
                    "expect_repo": client.project_path,
                    "issue": NUMBER,
                }
            )
            + "\n"
        ).encode()
        reply = operator_listener._handle_one(
            next_request,
            ledger_path=ledger.path,
            live=live,
            claim_config=config,
            tracker_factory=factory,
            ledger=ledger,
            identity_mode="dedicated",
        )
        assert reply is not None
        assert reply.get("replayed") is False
        assert reply["command"]["arguments"] == {"issue": NUMBER}

        queue_reply = operator_listener._handle_one(
            b'{"op": "queue"}\n',
            ledger_path=ledger.path,
            live=live,
            claim_config=config,
            tracker_factory=factory,
            ledger=ledger,
            identity_mode="dedicated",
        )
        assert queue_reply is not None and "queue" in queue_reply
        items = queue_reply["queue"]["items"]
        assert [(item["number"], item["lane"]) for item in items] == [
            (NUMBER, "selection")
        ]
        enumeration = list_eligible_inputs(
            tracker, tracker, ledger, config, identity_mode="dedicated"
        )
        assert tuple(entry.number for entry in enumeration.entries) == (NUMBER,)
    finally:
        store.close()
        ledger.close()


def test_attempt_inputs_route_pull_request_attempts_to_the_mr_port() -> None:
    """#948: a PR Attempt publishes through code_host.pull_requests."""
    from coding_agent.worker.attempt_run import _attempt_inputs

    mr_port = object()
    tracker_port = object()
    code_host = SimpleNamespace(pull_requests=mr_port)

    def ready_for(input_type: str) -> Any:
        return SimpleNamespace(
            workflow=SimpleNamespace(input=SimpleNamespace(type=input_type)),
            code_host=code_host,
            tracker=tracker_port,
        )

    assert _attempt_inputs(cast(Any, ready_for("pull-request"))) is mr_port
    assert _attempt_inputs(cast(Any, ready_for("issue"))) is tracker_port


def test_gitlab_only_pull_request_queue_builds_a_fresh_mr_port_per_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#948: the queue factory is a fresh GitLab MR port, never the Worker's."""
    from coding_agent.inputs.gitlab_host import GitLabCodeHost

    with _open_state(tmp_path / "state", monkeypatch) as (state, fakes, _c):
        _startup_phase_configuration(
            state, config=state.config, workflow="implement"
        )
        assert _is_gitlab_only_arrangement(state)
        tracker = make_gitlab_tracker(seeded_gitlab_client())
        state.tracker = tracker
        state.code_host = tracker
        state.gitlab_token = "gitlab-secret-value"
        state.instance_url = INSTANCE
        state.gitlab_project = SimpleNamespace(
            path_with_namespace=GITLAB_PATH, project_id=PROJECT_ID
        )
        state.gitlab_identity = SimpleNamespace(
            username=AGENT_LOGIN, account_id=AGENT_ID
        )
        state.canonical_remote = f"{INSTANCE}/{GITLAB_PATH}.git"
        # The issue Workflow keeps the tracker for queue reads.
        assert _listener_queue_inputs_for(state, fakes.ports) is tracker
        # A pull-request Workflow queues through a fresh MR port per read.
        state.selected = replace(
            state.selected,
            input=replace(state.selected.input, type="pull-request"),
        )
        first = _listener_queue_inputs_for(state, fakes.ports)
        second = _listener_queue_inputs_for(state, fakes.ports)
        assert isinstance(first, GitLabCodeHost)
        assert isinstance(second, GitLabCodeHost)
        assert first is not second
        assert first is not state.code_host
        assert first.pull_requests is first
        # #965: the fresh queue host shares the Worker's /blocks warning
        # state, so the missing-endpoint warning fires once per start total.
        from coding_agent.inputs.gitlab_host import (
            MergeRequestDependenciesWarningState,
        )

        shared_state = MergeRequestDependenciesWarningState()
        state.code_host = make_gitlab_code_host(
            seeded_gitlab_client(), mr_dependencies_warning_state=shared_state
        )
        queued = _listener_queue_inputs_for(state, fakes.ports)
        assert queued.mr_dependencies_warning_state is shared_state
        # #996: the listener's separate code-host factory is a fresh GitLab
        # host per read (issue guards keep the tracker above), sharing the
        # same /blocks warning state and never the Worker's instance.
        first_host = _listener_code_host_for(state, fakes.ports)
        second_host = _listener_code_host_for(state, fakes.ports)
        assert isinstance(first_host, GitLabCodeHost)
        assert isinstance(second_host, GitLabCodeHost)
        assert first_host is not second_host
        assert first_host is not state.code_host
        assert first_host.mr_dependencies_warning_state is shared_state
        assert first_host.pull_requests is first_host


def test_gitlab_only_target_object_shape() -> None:
    """The dataclass shape the omitted/explicit spellings share."""
    target = TargetV5(
        code_host=TargetCodeHost(
            kind="gitlab",
            repository=GITLAB_PATH,
            token_env="GITLAB_TOKEN",
            instance_url=INSTANCE,
        ),
        tracker=None,
        base_branch="main",
    )
    assert target.code_host.kind == "gitlab"
    assert WorkflowConfiguration is not None
