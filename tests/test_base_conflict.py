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
from coding_agent.gitlab.client import GitLabClient
from coding_agent.inputs.errors import StepTrackerError
from coding_agent.inputs.github import GitHubStepTracker
from coding_agent.inputs.gitlab_host import GitLabCodeHost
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


# --- The GitLab adapter ------------------------------------------------------------


_GITLAB_BASE_URL = "https://gitlab.example.com/api/v4"
_GITLAB_PROJECT_ID = 42


def _no_sleep(_seconds: float) -> None:
    return None


def _gitlab_host(requests_mock: Any, payload: Any) -> GitLabCodeHost:
    requests_mock.get(
        f"{_GITLAB_BASE_URL}/projects/{_GITLAB_PROJECT_ID}/merge_requests/{NUMBER}",
        json=payload,
    )
    return GitLabCodeHost(
        project_path="group/project",
        project_id=_GITLAB_PROJECT_ID,
        instance_url="https://gitlab.example.com",
        client=GitLabClient("gitlab_token", base_url=_GITLAB_BASE_URL),
        agent_login="agent",
        agent_id=1,
        sleep=_no_sleep,
    )


def _gitlab_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"detailed_merge_status": "mergeable", "sha": HEAD}
    payload.update(overrides)
    return payload


def test_gitlab_adapter_mergeable_is_clear_with_judged_head(requests_mock: Any) -> None:
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(
            has_conflicts=False,
            diff_refs={"base_sha": TIP, "head_sha": HEAD, "start_sha": "d" * 40},
        ),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=True, mergeable_state="clean", head_sha=HEAD, base_sha=None
    )
    assert classify_base_conflict(state.mergeable, state.mergeable_state) == "clear"
    outcome = run_read_base_conflict(
        host=host, number=NUMBER, expected_head=HEAD, pinned_base_tip=TIP
    )
    assert outcome.result == "clear"
    assert outcome.facts["head_sha"] == HEAD
    assert outcome.facts["base_sha"] is None
    assert outcome.facts["base_tip"] == TIP


def test_gitlab_adapter_conflict_is_conflicting_when_has_conflicts_true(
    requests_mock: Any,
) -> None:
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(detailed_merge_status="conflict", has_conflicts=True),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=False, mergeable_state="dirty", head_sha=HEAD, base_sha=None
    )
    assert classify_base_conflict(state.mergeable, state.mergeable_state) == "conflicting"


def test_gitlab_adapter_conflict_is_unknown_when_has_conflicts_false(
    requests_mock: Any,
) -> None:
    """#988: an unfinished check reads ``conflict`` with ``has_conflicts`` false."""
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(
            detailed_merge_status="conflict",
            has_conflicts=False,
            merge_status="cannot_be_merged_recheck",
        ),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=None, mergeable_state="unknown", head_sha=HEAD, base_sha=None
    )
    assert classify_base_conflict(state.mergeable, state.mergeable_state) == "unknown"
    outcome = run_read_base_conflict(
        host=host, number=NUMBER, expected_head=HEAD, pinned_base_tip=TIP
    )
    assert outcome.result == "unknown"


@pytest.mark.parametrize(
    "has_conflicts",
    [None, "true", 1, 0],
    ids=["null", "string-true", "int-one", "int-zero"],
)
def test_gitlab_adapter_conflict_is_unknown_when_has_conflicts_not_true(
    requests_mock: Any, has_conflicts: Any
) -> None:
    """#988: absent/malformed ``has_conflicts`` is ``unknown``, never an error."""
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(detailed_merge_status="conflict", has_conflicts=has_conflicts),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=None, mergeable_state="unknown", head_sha=HEAD, base_sha=None
    )
    assert classify_base_conflict(state.mergeable, state.mergeable_state) == "unknown"


def test_gitlab_adapter_conflict_is_unknown_when_has_conflicts_absent(
    requests_mock: Any,
) -> None:
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(detailed_merge_status="conflict"),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=None, mergeable_state="unknown", head_sha=HEAD, base_sha=None
    )


@pytest.mark.parametrize(
    "status",
    [
        "checking",
        "unchecked",
        "ci_must_pass",
        "discussions_not_resolved",
        "not_open",
        "preparing",
        "some_future_blocker",
    ],
)
def test_gitlab_adapter_other_valid_statuses_are_unknown(
    requests_mock: Any, status: str
) -> None:
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(detailed_merge_status=status, has_conflicts=False),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=None, mergeable_state="unknown", head_sha=HEAD, base_sha=None
    )
    assert classify_base_conflict(state.mergeable, state.mergeable_state) == "unknown"
    outcome = run_read_base_conflict(
        host=host, number=NUMBER, expected_head=HEAD, pinned_base_tip=TIP
    )
    assert outcome.result == "unknown"
    conflicting, unavailable, _, judged = read_base_conflict_result(
        host=host, number=NUMBER, expected_head=HEAD
    )
    assert (conflicting, unavailable, judged) == (False, False, HEAD)


def test_gitlab_adapter_mergeable_is_clear_even_when_has_conflicts_true(
    requests_mock: Any,
) -> None:
    host = _gitlab_host(
        requests_mock, _gitlab_payload(has_conflicts=True, merge_status="cannot_be_merged")
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=True, mergeable_state="clean", head_sha=HEAD, base_sha=None
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"sha": HEAD, "has_conflicts": True, "merge_status": "cannot_be_merged"},
        {"detailed_merge_status": "", "sha": HEAD},
        {"detailed_merge_status": None, "sha": HEAD},
        {"detailed_merge_status": 123, "sha": HEAD},
        {"detailed_merge_status": True, "sha": HEAD},
        {"detailed_merge_status": "MERGEABLE", "sha": HEAD},
        {"detailed_merge_status": " mergeable", "sha": HEAD},
        {"detailed_merge_status": "mergeable ", "sha": HEAD},
        {"detailed_merge_status": "mergeable!", "sha": HEAD},
        {"detailed_merge_status": "mergeable"},
        {"detailed_merge_status": "mergeable", "sha": None},
        {"detailed_merge_status": "mergeable", "sha": 123},
        {"detailed_merge_status": "mergeable", "sha": "a" * 39},
        {"detailed_merge_status": "mergeable", "sha": "a" * 41},
        {"detailed_merge_status": "mergeable", "sha": "g" * 40},
        {"detailed_merge_status": "mergeable", "sha": HEAD, "diff_refs": []},
        {"detailed_merge_status": "mergeable", "sha": HEAD, "diff_refs": "x"},
        {
            "detailed_merge_status": "mergeable",
            "sha": HEAD,
            "diff_refs": {"base_sha": "zz"},
        },
        {
            "detailed_merge_status": "mergeable",
            "sha": HEAD,
            "diff_refs": {"head_sha": 123},
        },
        {
            "detailed_merge_status": "mergeable",
            "sha": HEAD,
            "diff_refs": {"start_sha": "a" * 39},
        },
        {
            "detailed_merge_status": "mergeable",
            "sha": HEAD,
            "diff_refs": {"head_sha": OTHER_HEAD},
        },
    ],
)
def test_gitlab_adapter_malformed_status_or_sha_fails_closed(
    requests_mock: Any, payload: dict[str, Any]
) -> None:
    host = _gitlab_host(requests_mock, payload)
    with pytest.raises(StepTrackerError) as excinfo:
        host.fetch_base_conflict(NUMBER)
    assert excinfo.value.failure_class == "gitlab"


@pytest.mark.parametrize("diff_refs", [None, {}, {"base_sha": None, "head_sha": "", "start_sha": None}])
def test_gitlab_adapter_absent_diff_refs_values_are_allowed(
    requests_mock: Any, diff_refs: Any
) -> None:
    host = _gitlab_host(requests_mock, _gitlab_payload(diff_refs=diff_refs))
    state = host.fetch_base_conflict(NUMBER)
    assert state == BaseConflictState(
        mergeable=True, mergeable_state="clean", head_sha=HEAD, base_sha=None
    )


def test_gitlab_adapter_preserves_sha_case_and_allows_64_char_sha(
    requests_mock: Any,
) -> None:
    sha64 = "A" * 64
    host = _gitlab_host(
        requests_mock,
        _gitlab_payload(sha=sha64, diff_refs={"head_sha": "a" * 64}),
    )
    state = host.fetch_base_conflict(NUMBER)
    assert state.head_sha == sha64
    assert state.base_sha is None


def test_gitlab_adapter_non_dict_body_fails_closed(requests_mock: Any) -> None:
    host = _gitlab_host(requests_mock, ["not-a-dict"])
    with pytest.raises(StepTrackerError) as excinfo:
        host.fetch_base_conflict(NUMBER)
    assert excinfo.value.failure_class == "gitlab"


def test_gitlab_adapter_malformed_json_fails_closed_without_body(
    requests_mock: Any,
) -> None:
    requests_mock.get(
        f"{_GITLAB_BASE_URL}/projects/{_GITLAB_PROJECT_ID}/merge_requests/{NUMBER}",
        text="not-json-body",
        status_code=200,
    )
    host = GitLabCodeHost(
        project_path="group/project",
        project_id=_GITLAB_PROJECT_ID,
        instance_url="https://gitlab.example.com",
        client=GitLabClient("gitlab_token", base_url=_GITLAB_BASE_URL),
        agent_login="agent",
        agent_id=1,
        sleep=_no_sleep,
    )
    with pytest.raises(StepTrackerError) as excinfo:
        host.fetch_base_conflict(NUMBER)
    assert excinfo.value.failure_class == "gitlab"
    assert excinfo.value.method == "GET"
    assert excinfo.value.status_code == 200
    assert "not-json-body" not in str(excinfo.value)


def test_gitlab_adapter_non_200_fails_closed(requests_mock: Any) -> None:
    requests_mock.get(
        f"{_GITLAB_BASE_URL}/projects/{_GITLAB_PROJECT_ID}/merge_requests/{NUMBER}",
        json={"message": "boom"},
        status_code=404,
    )
    host = GitLabCodeHost(
        project_path="group/project",
        project_id=_GITLAB_PROJECT_ID,
        instance_url="https://gitlab.example.com",
        client=GitLabClient("gitlab_token", base_url=_GITLAB_BASE_URL),
        agent_login="agent",
        agent_id=1,
        sleep=_no_sleep,
    )
    with pytest.raises(StepTrackerError) as excinfo:
        host.fetch_base_conflict(NUMBER)
    assert excinfo.value.failure_class == "gitlab"


def test_gitlab_adapter_judged_other_head_is_error_and_resume_unavailable(
    requests_mock: Any,
) -> None:
    host = _gitlab_host(requests_mock, _gitlab_payload(sha=OTHER_HEAD))
    outcome = run_read_base_conflict(
        host=host, number=NUMBER, expected_head=HEAD, pinned_base_tip=TIP
    )
    assert outcome.result == "error"
    assert outcome.facts["head_sha"] == OTHER_HEAD
    assert outcome.facts["base_sha"] is None
    assert outcome.facts["base_tip"] == TIP
    conflicting, unavailable, _, judged = read_base_conflict_result(
        host=host, number=NUMBER, expected_head=HEAD
    )
    assert conflicting is None
    assert unavailable is True
    assert judged == OTHER_HEAD


def test_gitlab_adapter_malformed_read_is_resume_unavailable(requests_mock: Any) -> None:
    host = _gitlab_host(requests_mock, _gitlab_payload(detailed_merge_status="MERGEABLE"))
    conflicting, unavailable, state, head = read_base_conflict_result(
        host=host, number=NUMBER, expected_head=HEAD
    )
    assert conflicting is None
    assert unavailable is True
    assert (state, head) == (None, None)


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
