"""The Base Conflict read: classification, operation, adapters and wiring (ADR 0043).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.1/§10.11
(the ``read-base-conflict`` catalog entry), §7.4 (a Base Conflict reaches
only ``read-base-conflict`` facts), §23 (a conflicting head settles a
waiting CI Resume offer).

Row ids: OP-34, CFG-49, INP-26 (new rows for #794).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent.github.client import GitHubClient
from coding_agent.inputs.github import GitHubStepTracker
from coding_agent.inputs.port import BaseConflictState
from coding_agent.ledger.store import RunLedger
from coding_agent.profile.toolchain import load_toolchain_matrix
from coding_agent.runtime.base_conflict import (
    BASE_CONFLICT_RESULTS,
    classify_base_conflict,
    read_base_conflict_result,
    run_read_base_conflict,
    workflow_uses_base_conflict,
)
from coding_agent.runtime.step_operations import LocalOperationRunner
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote
from coding_agent.validate.runner import CommandRunner, ExecutedCommand

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
TIP = "c" * 40
NUMBER = 7


def _state(
    head_sha: str | None = HEAD,
    state: str = "dirty",
    mergeable: bool | None = False,
) -> BaseConflictState:
    return BaseConflictState(
        mergeable=mergeable, mergeable_state=state, head_sha=head_sha, base_sha=TIP
    )


def _host(state: BaseConflictState | None = None) -> FakeStepTracker:
    fake = FakeStepTracker()
    if state is not None:
        fake.base_conflicts[NUMBER] = state
    return fake


# --- Classification ------------------------------------------------------------


@pytest.mark.parametrize(
    ("mergeable", "mergeable_state", "expected"),
    [
        (False, "dirty", "conflicting"),
        (True, "dirty", "conflicting"),
        (None, "dirty", "conflicting"),
        (False, " DIRTY ", "conflicting"),
        (None, "clean", "unknown"),
        (None, "unknown", "unknown"),
        (True, "", "unknown"),
        (False, "unknown", "unknown"),
        (True, "clean", "clear"),
        (False, "clean", "clear"),
        (True, "blocked", "clear"),
        (False, "behind", "clear"),
        (True, "unstable", "clear"),
    ],
)
def test_classify_base_conflict(
    mergeable: bool | None, mergeable_state: str, expected: str
) -> None:
    """§10.11: only ``dirty`` conflicts; an absent judgement is unknown."""
    assert classify_base_conflict(mergeable, mergeable_state) == expected


def test_base_conflict_results_cover_the_three_routes() -> None:
    assert BASE_CONFLICT_RESULTS == ("conflicting", "clear", "unknown")


# --- The read-base-conflict operation ------------------------------------------


def test_run_read_base_conflict_reports_dirty_with_head_facts() -> None:
    outcome = run_read_base_conflict(
        host=_host(_state()), number=NUMBER, expected_head=HEAD, pinned_base_tip=TIP
    )
    assert outcome.result == "conflicting"
    assert outcome.facts["revision"] == HEAD
    assert outcome.facts["mergeable_state"] == "dirty"
    assert outcome.facts["head_sha"] == HEAD
    assert outcome.facts["base_sha"] == TIP
    assert outcome.facts["base_tip"] == TIP
    assert outcome.payload["result"] == "conflicting"


def test_run_read_base_conflict_reports_clear_and_unknown() -> None:
    clear = run_read_base_conflict(
        host=_host(_state(state="clean", mergeable=True)),
        number=NUMBER,
        expected_head=HEAD,
        pinned_base_tip=TIP,
    )
    assert clear.result == "clear"
    unknown = run_read_base_conflict(
        host=_host(_state(state="unknown", mergeable=None)),
        number=NUMBER,
        expected_head=HEAD,
        pinned_base_tip=TIP,
    )
    assert unknown.result == "unknown"


def test_run_read_base_conflict_judging_another_head_is_an_error() -> None:
    outcome = run_read_base_conflict(
        host=_host(_state(head_sha=OTHER_HEAD)),
        number=NUMBER,
        expected_head=HEAD,
        pinned_base_tip=TIP,
    )
    assert outcome.result == "error"
    assert outcome.facts["revision"] == HEAD
    assert OTHER_HEAD in str(outcome.facts.get("error"))


# --- The Resume-lane read --------------------------------------------------------


def test_resume_lane_conflicting_is_eligible() -> None:
    conflicting, unavailable, state, head = read_base_conflict_result(
        host=_host(_state()), number=NUMBER, expected_head=HEAD
    )
    assert (conflicting, unavailable, state, head) == (True, False, "dirty", HEAD)


def test_resume_lane_unknown_counts_as_no_conflict() -> None:
    conflicting, unavailable, _, _ = read_base_conflict_result(
        host=_host(_state(state="unknown", mergeable=None)),
        number=NUMBER,
        expected_head=HEAD,
    )
    assert (conflicting, unavailable) == (False, False)


def test_resume_lane_failed_read_is_fail_closed() -> None:
    class _Broken:
        def fetch_base_conflict(self, number: int) -> BaseConflictState:
            raise RuntimeError("transport down")

    conflicting, unavailable, state, head = read_base_conflict_result(
        host=_Broken(), number=NUMBER, expected_head=HEAD
    )
    assert conflicting is None
    assert unavailable is True
    assert (state, head) == (None, None)


def test_resume_lane_judged_head_mismatch_is_fail_closed() -> None:
    conflicting, unavailable, _, judged = read_base_conflict_result(
        host=_host(_state(head_sha=OTHER_HEAD)), number=NUMBER, expected_head=HEAD
    )
    assert conflicting is None
    assert unavailable is True
    assert judged == OTHER_HEAD


def test_workflow_uses_base_conflict() -> None:
    workflow = SimpleNamespace(
        steps={
            "sync": SimpleNamespace(operation="read-base-conflict"),
            "work": SimpleNamespace(operation="check-readiness"),
        }
    )
    assert workflow_uses_base_conflict(workflow) is True
    assert (
        workflow_uses_base_conflict(SimpleNamespace(steps={"work": SimpleNamespace(operation="check-readiness")}))
        is False
    )


# --- The fake --------------------------------------------------------------------


def test_fake_reports_an_explicit_conflict() -> None:
    fake = _host(_state())
    state = fake.fetch_base_conflict(NUMBER)
    assert state.mergeable_state == "dirty"
    assert state.head_sha == HEAD
    assert "fetch_base_conflict" in fake.call_names()


def test_fake_defaults_to_a_clean_head() -> None:
    fake = FakeStepTracker()
    state = fake.fetch_base_conflict(NUMBER)
    assert state.mergeable_state == "clean"
    assert state.mergeable is True


def test_fake_failed_conflict_read_raises() -> None:
    fake = _host(_state())
    fake.fail_on = "fetch_base_conflict"
    with pytest.raises(RuntimeError):
        fake.fetch_base_conflict(NUMBER)


# --- The GitHub adapter ------------------------------------------------------------


def test_github_adapter_parses_a_conflicting_pull_request(requests_mock: Any) -> None:
    base_url = "https://api.github.test"
    requests_mock.get(
        f"{base_url}/repos/octocat/sandbox/pulls/{NUMBER}",
        json={
            "number": NUMBER,
            "mergeable": False,
            "mergeable_state": "dirty",
            "head": {"sha": HEAD, "ref": "feature"},
            "base": {"sha": TIP, "ref": "main"},
        },
    )
    tracker = GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient("github_pat_testtoken", base_url=base_url),
        agent_login="agent",
        agent_id=1,
    )
    state = tracker.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=False, mergeable_state="dirty", head_sha=HEAD, base_sha=TIP
    )


def test_github_adapter_unknown_mergeability_is_unknown(requests_mock: Any) -> None:
    base_url = "https://api.github.test"
    requests_mock.get(
        f"{base_url}/repos/octocat/sandbox/pulls/{NUMBER}",
        json={
            "number": NUMBER,
            "mergeable": None,
            "head": {"sha": HEAD, "ref": "feature"},
            "base": {"sha": TIP, "ref": "main"},
        },
    )
    tracker = GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient("github_pat_testtoken", base_url=base_url),
        agent_login="agent",
        agent_id=1,
    )
    state = tracker.fetch_base_conflict(NUMBER)
    assert state.mergeable is None
    assert state.mergeable_state == "unknown"
    assert classify_base_conflict(state.mergeable, state.mergeable_state) == "unknown"


# --- LocalOperationRunner wiring -----------------------------------------------------


def _git(cmd: str, *, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", cmd.split()[0], *cmd.split()[1:]],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", cwd=path)
    _git("config user.email agent@example.com", cwd=path)
    _git("config user.name agent", cwd=path)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add -A", cwd=path)
    _git("commit -qm initial", cwd=path)
    return _git("rev-parse HEAD", cwd=path)


class _Probe:
    def probe(self, host: str, port: int, *, timeout: float) -> bool:
        return True


class _Runner(CommandRunner):
    def run(
        self, command: str, *, cwd: Path, timeout_seconds: float | None = None
    ) -> ExecutedCommand:
        raise AssertionError("read-base-conflict performs no commands")


def _operation_runner(
    tmp_path: Path,
    *,
    input_type: str,
    expected_head: str | None,
    tracker: FakeStepTracker | None,
) -> tuple[LocalOperationRunner, RunLedger]:
    from coding_agent.runtime.step_operations import ValidationRegistry

    repo = tmp_path / "repo"
    head = _init_repo(repo)
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir(exist_ok=True)
    bare = tmp_path / "remote.git"
    if not bare.exists():
        subprocess.run(
            ["git", "init", "-q", "--bare", str(bare)],
            capture_output=True,
            text=True,
            check=True,
        )
    runner = LocalOperationRunner(
        git=AttemptWorkspaceGit(
            repo, "agent", "1+agent@users.noreply.github.com", BareRepoRemote(repo, bare)
        ),
        start_commit=head,
        matrix=load_toolchain_matrix(
            {
                "schema": 2,
                "toolchains": {
                    "python": {
                        "version": "3.13.9",
                        "package_managers": {"uv": {"version": "0.6.1"}},
                    },
                },
            }
        ),
        service_env={},
        prober=_Probe(),
        runner=_Runner(),
        evidence_dir=evidence_dir,
        attempt_branch="agent/review/9/1-slug",
        input_type=input_type,
        expected_head=expected_head,
        input_number=NUMBER,
        validation_registry=ValidationRegistry(),
        code_host=tracker,
    )
    return runner, RunLedger(tmp_path / "ledger.db")


def _operation_step(operation: str) -> Any:
    from coding_agent.workflow.schema import WorkflowStep

    return WorkflowStep(id="sync", operation=operation, routes={})


def test_local_runner_read_base_conflict_needs_pull_request(tmp_path: Path) -> None:
    """§10.1: ``read-base-conflict`` in an issue Workflow ends ``error``."""
    runner, ledger = _operation_runner(
        tmp_path, input_type="issue", expected_head=HEAD, tracker=_host(_state())
    )
    try:
        execution = runner.run(
            _operation_step("read-base-conflict"), 1, "implement#7/1", ledger
        )
    finally:
        ledger.close()
    assert execution.result == "error"
    assert (
        execution.facts.get("error")
        == "read-base-conflict is available only in pull-request Workflows"
    )


def test_local_runner_read_base_conflict_needs_a_head(tmp_path: Path) -> None:
    """§10.11: without an Input Head there is no revision to read."""
    runner, ledger = _operation_runner(
        tmp_path, input_type="pull-request", expected_head=None, tracker=_host(_state())
    )
    try:
        execution = runner.run(
            _operation_step("read-base-conflict"), 1, "review#9/1", ledger
        )
    finally:
        ledger.close()
    assert execution.result == "error"


def test_local_runner_read_base_conflict_reports_the_judgement(
    tmp_path: Path,
) -> None:
    """§10.11: the runner returns the Base Conflict for the pinned head."""
    runner, ledger = _operation_runner(
        tmp_path,
        input_type="pull-request",
        expected_head=HEAD,
        tracker=_host(_state()),
    )
    try:
        conflicting = runner.run(
            _operation_step("read-base-conflict"), 1, "review#9/1", ledger
        )
    finally:
        ledger.close()
    assert conflicting.result == "conflicting"
    assert conflicting.payload["revision"] == HEAD

    runner2, ledger2 = _operation_runner(
        tmp_path / "second",
        input_type="pull-request",
        expected_head=HEAD,
        tracker=_host(_state(state="clean", mergeable=True)),
    )
    try:
        clear = runner2.run(
            _operation_step("read-base-conflict"), 1, "review#9/1", ledger2
        )
    finally:
        ledger2.close()
    assert clear.result == "clear"


def test_local_runner_read_base_conflict_failed_read_is_an_error(
    tmp_path: Path,
) -> None:
    tracker = _host(_state())
    tracker.fail_on = "fetch_base_conflict"
    runner, ledger = _operation_runner(
        tmp_path, input_type="pull-request", expected_head=HEAD, tracker=tracker
    )
    try:
        execution = runner.run(
            _operation_step("read-base-conflict"), 1, "review#9/1", ledger
        )
    finally:
        ledger.close()
    assert execution.result == "error"


# --- Static validation (§3) -----------------------------------------------------


def _pr_config_text() -> str:
    return """version: 4
target:
  kind: github
  repository: OWNER/REPO
  base-branch: main
  token-env: GITHUB_TOKEN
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
workflows:
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: sync
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      sync:
        operation: read-base-conflict
        routes: {conflicting: {end: failed}, clear: {end: completed}, unknown: {end: completed}}
"""


def test_validate_refuses_read_base_conflict_in_issue_workflows(
    tmp_path: Path,
) -> None:
    """§3: ``read-base-conflict`` validates only in pull-request Workflows."""
    from support.workflow_config import load_config

    text = _pr_config_text().replace(
        "    input: {type: pull-request, label: agent:review}",
        "    input: {type: issue, label: agent:implement}",
    )
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    _, faults = load_config(path)
    assert faults
    assert any("read-base-conflict" in str(fault) for fault in faults)
