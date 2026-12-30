"""CI Status as data: classification, operation, selection and startup (ADR 0040).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §3 (static
refusals), §5.3 (the ``ci-status`` selection filter), §7.3 (CI changes are
not Drift), §7.4 (CI Status is supplied only through ``read-ci-status``
facts), §10.1/§10.10 (the ``read-ci-status`` catalog entry), §4.1/§18 (the
conditional permission probe).

Row ids: INP-22, OP-29, OP-30, CFG-47 (new rows for #767).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import requests
from support.fake_step_tracker import FakeStepTracker
from support.workflow_config import load_config

from coding_agent.gitlab.client import GitLabClient
from coding_agent.gitlab.startup import StartupCheckFailed as GitLabStartupCheckFailed
from coding_agent.identity.startup import StartupCheckFailed
from coding_agent.inputs.ci_status import (
    CI_RESULTS,
    classify_conclusion,
    classify_status_state,
    overall_result,
    trim_log_tails,
)
from coding_agent.inputs.claim import ClaimConfig, attempt_claim
from coding_agent.inputs.errors import HostFailure, StepTrackerError
from coding_agent.inputs.github import probe_ci_status_permissions
from coding_agent.inputs.gitlab_host import (
    GitLabCodeHost,
    probe_code_host_ci_permissions,
)
from coding_agent.inputs.port import (
    CiActionsJob,
    CiCommitStatus,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.ledger.store import RunLedger
from coding_agent.profile.toolchain import load_toolchain_matrix
from coding_agent.runtime.ci_status import (
    config_uses_ci_status,
    read_ci_result,
    run_read_ci_status,
    workflow_uses_ci_status,
)
from coding_agent.runtime.step_operations import LocalOperationRunner
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote
from coding_agent.validate.runner import CommandRunner, ExecutedCommand
from coding_agent.workflow.effective import (
    effective_ci_exclude,
    effective_ci_status_filter,
)
from coding_agent.workflow.schema import InputDecl

HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def _job(
    name: str,
    *,
    conclusion: str | None = None,
    status: str = "completed",
    head_sha: str = HEAD,
    workflow: str = "check",
    job_id: int = 1,
) -> CiActionsJob:
    return CiActionsJob(
        job_id=job_id,
        run_id=10,
        workflow_name=workflow,
        job_name=name,
        status=status,
        conclusion=conclusion,
        head_sha=head_sha,
        details_url=f"https://example.test/{name}",
    )


def _status(
    context: str,
    state: str,
    *,
    head_sha: str = HEAD,
    description: str | None = None,
) -> CiCommitStatus:
    return CiCommitStatus(
        context=context,
        state=state,
        description=description,
        target_url=f"https://example.test/{context}",
        head_sha=head_sha,
        status_id=None,
    )


# --- Classification (OP-27) ----------------------------------------------------


@pytest.mark.parametrize(
    ("conclusion", "expected"),
    [
        ("success", "success"),
        ("neutral", "success"),
        ("skipped", "success"),
        ("failure", "failure"),
        ("cancelled", "failure"),
        ("timed_out", "failure"),
        ("action_required", "failure"),
        ("startup_failure", "failure"),
        ("stale", "failure"),
        ("queued", "pending"),
        ("in_progress", "pending"),
        ("waiting", "pending"),
        ("requested", "pending"),
        ("pending", "pending"),
        ("SUCCESS", "success"),
        (" FAILURE ", "failure"),
    ],
)
def test_classify_conclusion_maps_known_conclusions(
    conclusion: str, expected: str
) -> None:
    """§10.10: each Actions conclusion falls in its bucket."""
    assert classify_conclusion(conclusion) == expected


def test_classify_conclusion_missing_conclusion_falls_back_to_status() -> None:
    """§10.10: an in-flight job without a conclusion is pending."""
    assert classify_conclusion(None, "in_progress") == "pending"
    assert classify_conclusion(None, "queued") == "pending"
    assert classify_conclusion("", "completed") == "failure"


def test_classify_conclusion_unknown_is_fail_closed() -> None:
    """§10.10: an unknown conclusion or state is failure, never success."""
    assert classify_conclusion("mystery") == "failure"
    assert classify_conclusion(None, "mystery") == "failure"
    assert classify_status_state("mystery") == "failure"


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("success", "success"),
        ("failure", "failure"),
        ("error", "failure"),
        ("pending", "pending"),
    ],
)
def test_classify_status_state_maps_known_states(state: str, expected: str) -> None:
    """§10.10: each commit-status state falls in its bucket."""
    assert classify_status_state(state) == expected


def test_overall_result_pending_outranks_red() -> None:
    """§10.10: pending outranks red so a partial red never fixes early."""
    assert overall_result([]) == "none"
    assert overall_result(["success"]) == "green"
    assert overall_result(["success", "failure"]) == "red"
    assert overall_result(["failure", "pending"]) == "pending"
    assert overall_result(["success", "pending", "failure"]) == "pending"


def test_ci_results_cover_the_four_routes() -> None:
    """§10.10: the YAML vocabulary and the operation results agree."""
    assert tuple(sorted(CI_RESULTS)) == ("green", "none", "pending", "red")


# --- Log-tail caps (OP-28) ------------------------------------------------------


def test_trim_log_tails_caps_per_job_then_total_longest_first() -> None:
    """§10.10: 8k per job, 32k total, longest first, no job dropped whole."""
    tails = {
        "a": "x" * 10_000,
        "b": "y" * 10_000,
        "c": "z" * 10_000,
        "d": "w" * 10_000,
        "e": "v" * 10_000,
    }
    capped = trim_log_tails(tails)
    assert all(len(text) <= 8000 for text in capped.values())
    assert sum(len(text) for text in capped.values()) <= 32_000
    assert set(capped) == set(tails)
    # The longest tails were trimmed first: every survivor fits the total.
    assert sum(len(text) for text in capped.values()) == 32_000


def test_trim_log_tails_keeps_short_tails_whole() -> None:
    """§10.10: short tails pass through untouched."""
    tails = {"a": "short", "b": "x" * 100}
    assert trim_log_tails(tails) == tails


# --- Selection judgement: all-minus-exclude (INP-22) ----------------------------


def _host(
    jobs: list[CiActionsJob] | None = None,
    statuses: list[CiCommitStatus] | None = None,
) -> FakeStepTracker:
    fake = FakeStepTracker()
    fake.ci_jobs = list(jobs or [])
    fake.ci_statuses = list(statuses or [])
    return fake


def test_read_ci_result_counts_every_check_by_default() -> None:
    """§5.3: every check counts; green only when all succeed."""
    host = _host(jobs=[_job("lint", conclusion="success")], statuses=[_status("cov", "success")])
    result, sha = read_ci_result(host=host, head_sha=HEAD)
    assert (result, sha) == ("green", HEAD)


def test_read_ci_result_none_without_checks_for_the_head() -> None:
    """§5.3/§10.10: only the Input Head exactly; no fallback to older SHAs."""
    host = _host(jobs=[_job("lint", conclusion="success", head_sha=OTHER_HEAD)])
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "none"


def test_read_ci_result_exclude_matches_job_name_and_qualified_name() -> None:
    """§5.3: ``ci.exclude`` matches the job name or ``workflow/name`` exactly."""
    host = _host(
        jobs=[
            _job("lint", conclusion="success", workflow="check", job_id=1),
            _job("e2e", conclusion="failure", workflow="check", job_id=2),
        ]
    )
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("e2e",))[0] == "green"
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("check/e2e",))[0] == "green"
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("check",))[0] == "red"


def test_read_ci_result_status_exclude_matches_context() -> None:
    """§5.3: commit-status exclusion matches the status context exactly."""
    host = _host(statuses=[_status("codecov/patch", "failure")])
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "red"
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("codecov/patch",))[0] == "none"


# --- The read-ci-status operation (OP-29 … OP-31) --------------------------------


def test_run_read_ci_status_reports_red_with_failed_job_log_tail() -> None:
    """§10.10: a failed Actions job contributes its capped tail and digest."""
    host = _host(jobs=[_job("e2e", conclusion="failure", job_id=7)])
    host.ci_logs[7] = "boom\n" * 5000
    outcome = run_read_ci_status(host=host, head_sha=HEAD)
    assert outcome.result == "red"
    assert outcome.facts["revision"] == HEAD
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert entry["name"] == "e2e"
    assert entry["bucket"] == "failure"
    assert entry["head_sha"] == HEAD
    tail = entry["log_tail"]
    assert isinstance(tail, str) and tail.endswith("boom\n")
    assert len(tail) <= 8000
    assert "log_digest" in entry
    assert outcome.blobs
    assert outcome.payload["result"] == "red"


def test_run_read_ci_status_pending_facts_still_list_failed_checks() -> None:
    """§10.10: pending facts list the checks that already failed."""
    host = _host(
        jobs=[
            _job("fast", conclusion="failure", job_id=1),
            _job("slow", conclusion=None, status="in_progress", job_id=2),
        ]
    )
    host.ci_logs[1] = "traceback\n"
    outcome = run_read_ci_status(host=host, head_sha=HEAD)
    assert outcome.result == "pending"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 2
    by_name = {str(entry["name"]): entry for entry in checks if isinstance(entry, dict)}
    assert by_name["fast"]["bucket"] == "failure"
    assert "log_tail" in by_name["fast"]
    assert by_name["slow"]["bucket"] == "pending"


def test_run_read_ci_status_excluded_failure_stays_invisible() -> None:
    """§10.10/decision 5: an excluded failure contributes no facts and no logs."""
    host = _host(jobs=[_job("flaky", conclusion="failure", job_id=3)])
    host.ci_logs[3] = "noise"
    outcome = run_read_ci_status(host=host, head_sha=HEAD, exclude=("flaky",))
    assert outcome.result == "none"
    assert outcome.facts["checks"] == []
    assert outcome.blobs == {}


def test_run_read_ci_status_redacts_secrets_in_facts_and_archive(
    tmp_path: Path,
) -> None:
    """§9.7/§18: a registered secret in a job log reaches neither facts nor disk (#950)."""
    secret = "tok-0123456789abcdef"
    host = _host(
        jobs=[_job("e2e", conclusion="failure", job_id=9)],
        statuses=[_status("deploy", "failure", description=f"used {secret}")],
    )
    # The second occurrence straddles the 8,000-character cut of the tail.
    host.ci_logs[9] = f"{secret}\n{secret}" + "x" * 7990
    archive_dir = tmp_path / "archive"
    outcome = run_read_ci_status(
        host=host,
        head_sha=HEAD,
        archive_dir=archive_dir,
        redactions={"GITLAB_TOKEN": secret},
    )
    stored = [path.read_text() for path in (archive_dir / "content").iterdir()]
    assert len(stored) == 1
    assert stored[0].count("«redacted:GITLAB_TOKEN»") == 2
    facts = json.dumps(outcome.facts, ensure_ascii=False)
    assert "used «redacted:GITLAB_TOKEN»" in facts
    for text in (stored[0], facts):
        assert secret not in text
        assert secret[-10:] not in text
    digest = next(iter(outcome.blobs))
    assert hashlib.sha256(stored[0].encode()).hexdigest() == digest


def test_local_runner_read_ci_status_redacts_with_the_ledger_registry(
    tmp_path: Path,
) -> None:
    """§18: the CI read redacts with the Run Ledger's own registry (#950)."""
    host = _host(jobs=[_job("e2e", conclusion="failure", job_id=9)])
    host.ci_logs[9] = "token tok-0123456789abcdef"
    runner, ledger = _operation_runner(
        tmp_path, input_type="pull-request", expected_head=HEAD, tracker=host
    )
    ledger.close()
    ledger = RunLedger(
        tmp_path / "ledger.sqlite3", registry={"GITLAB_TOKEN": "tok-0123456789abcdef"}
    )
    try:
        execution = runner.run(_operation_step("read-ci-status"), 1, "review#9/1", ledger)
    finally:
        ledger.close()
    assert "tok-0123456789abcdef" not in json.dumps(execution.facts)


def test_run_read_ci_status_stores_full_logs_in_the_archive(tmp_path: Path) -> None:
    """§10.10: the full log is stored digest-addressed; the model sees the tail."""
    host = _host(jobs=[_job("e2e", conclusion="failure", job_id=9)])
    full = "line\n" * 9000
    host.ci_logs[9] = full
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    outcome = run_read_ci_status(host=host, head_sha=HEAD, archive_dir=archive_dir)
    assert outcome.result == "red"
    assert len(outcome.blobs) == 1
    digest, raw = next(iter(outcome.blobs.items()))
    assert raw == full.encode("utf-8")
    assert (archive_dir / "content" / digest).read_bytes() == raw
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert entry["log_digest"] == digest
    assert len(str(entry["log_tail"])) <= 8000


def test_run_read_ci_status_failed_read_raises_for_fail_closed_callers() -> None:
    """§5.3: a failed read raises so selection excludes fail-closed."""

    class _Broken:
        def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
            raise RuntimeError("transport down")

        def list_ci_commit_statuses(self, head_sha: str) -> list[CiCommitStatus]:
            return []

        def fetch_ci_job_log(self, job_id: int) -> str:
            return ""

    with pytest.raises(RuntimeError):
        read_ci_result(host=_Broken(), head_sha=HEAD)


# --- LocalOperationRunner wiring (OP-30) -----------------------------------------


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
        raise AssertionError("read-ci-status performs no commands")


def _operation_runner(
    tmp_path: Path,
    *,
    input_type: str,
    expected_head: str | None,
    tracker: FakeStepTracker | None,
    exclude: tuple[str, ...] = (),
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
        validation_registry=ValidationRegistry(),
        code_host=tracker,
        ci_exclude=exclude,
    )
    ledger = RunLedger(tmp_path / "ledger.sqlite3")
    return runner, ledger


def _operation_step(operation: str) -> Any:
    from coding_agent.workflow.schema import WorkflowStep

    return WorkflowStep(id="ci", operation=operation, routes={})


def test_local_runner_read_ci_status_needs_pull_request(tmp_path: Path) -> None:
    """§10.1: ``read-ci-status`` in an issue Workflow ends ``error``."""
    runner, ledger = _operation_runner(
        tmp_path, input_type="issue", expected_head=HEAD, tracker=_host()
    )
    try:
        execution = runner.run(_operation_step("read-ci-status"), 1, "implement#7/1", ledger)
    finally:
        ledger.close()
    assert execution.result == "error"
    assert execution.facts.get("error") == "read-ci-status is available only in pull-request Workflows"


def test_local_runner_read_ci_status_needs_a_head(tmp_path: Path) -> None:
    """§10.10: without an Input Head there is no revision to read."""
    runner, ledger = _operation_runner(
        tmp_path, input_type="pull-request", expected_head=None, tracker=_host()
    )
    try:
        execution = runner.run(_operation_step("read-ci-status"), 1, "review#9/1", ledger)
    finally:
        ledger.close()
    assert execution.result == "error"


def test_local_runner_read_ci_status_green_and_red(tmp_path: Path) -> None:
    """§10.10: the runner returns the judgement for the pinned head."""
    tracker = _host(jobs=[_job("lint", conclusion="success")])
    runner, ledger = _operation_runner(
        tmp_path, input_type="pull-request", expected_head=HEAD, tracker=tracker
    )
    try:
        green = runner.run(_operation_step("read-ci-status"), 1, "review#9/1", ledger)
    finally:
        ledger.close()
    assert green.result == "green"
    assert green.payload["revision"] == HEAD

    tracker2 = _host(jobs=[_job("lint", conclusion="failure", job_id=5)])
    tracker2.ci_logs[5] = "log"
    runner2, ledger2 = _operation_runner(
        tmp_path / "second",
        input_type="pull-request",
        expected_head=HEAD,
        tracker=tracker2,
    )
    try:
        red = runner2.run(_operation_step("read-ci-status"), 1, "review#9/1", ledger2)
    finally:
        ledger2.close()
    assert red.result == "red"


# --- Selection filter and Claim read-back (INP-22) --------------------------------


def _pull_request(
    *,
    number: int = 9,
    head_sha: str | None = HEAD,
    labels: tuple[str, ...] = ("agent:review",),
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="pull-request",
        title="Fix",
        body="body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=head_sha,
        base_branch="main",
        head_branch="fix",
    )


def _pull_request_config(tracker: FakeStepTracker, **overrides: object) -> ClaimConfig:
    fields: dict[str, object] = {
        "workflow_id": "review",
        "input_type": "pull-request",
        "selection_label": "agent:review",
        "base_branch": "main",
        "agent_login": tracker.agent_login,
        "agent_id": tracker.agent_id,
        "effective_configuration": {"workflow": "review"},
    }
    fields.update(overrides)
    return ClaimConfig(**fields)  # type: ignore[arg-type]


@pytest.fixture
def pr_ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "ledger.db")
    try:
        yield handle
    finally:
        handle.close()


def _seed_open_pr(tracker: FakeStepTracker, candidate: TrackedInput) -> None:
    tracker.inputs[candidate.number] = candidate
    tracker.labeled_events[(candidate.number, "agent:review")] = LabeledEvent(
        label="agent:review",
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )


def test_claim_guard_accepts_matching_ci_status(pr_ledger: RunLedger) -> None:
    """§5.3: a candidate whose CI Status is listed stays eligible."""
    tracker = _host(jobs=[_job("lint", conclusion="failure", job_id=1)])
    tracker.ci_logs[1] = "log"
    candidate = _pull_request()
    _seed_open_pr(tracker, candidate)
    from coding_agent.inputs.claim import _guard_reason

    reason = _guard_reason(
        tracker,
        tracker,
        pr_ledger,
        _pull_request_config(tracker, ci_status=("red",)),
        candidate,
        identity_mode="dedicated",
    )
    assert reason is None


def test_claim_guard_excludes_other_ci_status(pr_ledger: RunLedger) -> None:
    """§5.3: a candidate whose CI Status is not listed is excluded."""
    _ = pr_ledger
    tracker = _host(jobs=[_job("lint", conclusion="success")])
    candidate = _pull_request()
    _seed_open_pr(tracker, candidate)
    from coding_agent.inputs.claim import _guard_reason

    reason = _guard_reason(
        tracker,
        tracker,
        pr_ledger,
        _pull_request_config(tracker, ci_status=("red",)),
        candidate,
        identity_mode="dedicated",
    )
    assert reason == "ci-status"


def test_claim_guard_failed_read_excludes_fail_closed(tmp_path: Path) -> None:
    """§5.3: a failed CI read excludes the candidate for that poll."""
    tracker = FakeStepTracker()
    tracker.fail_on = "list_ci_actions_jobs"
    candidate = _pull_request()
    _seed_open_pr(tracker, candidate)
    from coding_agent.inputs.claim import _guard_reason

    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        reason = _guard_reason(
            tracker,
            tracker,
            ledger,
            _pull_request_config(tracker, ci_status=("red",)),
            candidate,
            identity_mode="dedicated",
        )
    finally:
        ledger.close()
    assert reason == "ci-status-unavailable"


def test_claim_guard_ignores_ci_status_for_issue_candidates(tmp_path: Path) -> None:
    """§5.3: the filter narrows pull-request candidates only."""
    tracker = _host(jobs=[_job("lint", conclusion="success")])
    candidate = TrackedInput(
        number=7,
        input_type="issue",
        title="t",
        body="b",
        is_open=True,
        labels=("agent:implement",),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
    )
    from coding_agent.inputs.claim import _guard_reason

    config = _pull_request_config(
        tracker,
        workflow_id="implement",
        input_type="issue",
        selection_label="agent:implement",
        ci_status=("red",),
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        reason = _guard_reason(tracker, tracker, ledger, config, candidate, identity_mode="dedicated")
    finally:
        ledger.close()
    assert reason != "ci-status"


def test_claim_missing_head_reads_as_none(tmp_path: Path) -> None:
    """§10.10: no reported checks for the head is ``none``, not green."""
    tracker = _host()
    candidate = _pull_request(head_sha=None)
    _seed_open_pr(tracker, candidate)
    from coding_agent.inputs.claim import _guard_reason

    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        allowed = _guard_reason(
            tracker,
            tracker,
            ledger,
            _pull_request_config(tracker, ci_status=("none",)),
            candidate,
            identity_mode="dedicated",
        )
        refused = _guard_reason(
            tracker,
            tracker,
            ledger,
            _pull_request_config(tracker, ci_status=("green",)),
            candidate,
            identity_mode="dedicated",
        )
    finally:
        ledger.close()
    assert allowed is None
    assert refused == "ci-status"


def test_attempt_claim_pins_ci_result_and_sha(pr_ledger: RunLedger) -> None:
    """§6.2: the Claim record carries the judged result and SHA."""
    tracker = _host(jobs=[_job("lint", conclusion="failure", job_id=1)])
    tracker.ci_logs[1] = "log"
    candidate = _pull_request()
    _seed_open_pr(tracker, candidate)
    claimed = attempt_claim(
        tracker,
        tracker,
        pr_ledger,
        _pull_request_config(tracker, ci_status=("red",)),
        candidate,
        identity_mode="dedicated",
        merge_base_resolver=lambda head, tip: "m" * 40,
    )
    from coding_agent.inputs.claim import ConfirmedClaim
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.ci_status_result == "red"
    assert claimed.pin.ci_status_sha == HEAD


def test_attempt_claim_releases_when_ci_status_mismatches(pr_ledger: RunLedger) -> None:
    """§6.2: a read-back whose CI Status is not listed releases the Claim."""
    tracker = _host(jobs=[_job("lint", conclusion="success")])
    candidate = _pull_request()
    _seed_open_pr(tracker, candidate)
    claimed = attempt_claim(
        tracker,
        tracker,
        pr_ledger,
        _pull_request_config(tracker, ci_status=("red",)),
        candidate,
        identity_mode="dedicated",
        merge_base_resolver=lambda head, tip: "m" * 40,
    )
    from coding_agent.inputs.claim import ReleasedClaim
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "ci-status"


def test_attempt_claim_releases_when_ci_read_fails(pr_ledger: RunLedger) -> None:
    """§6.2: a failed read at the read-back releases the Claim."""
    tracker = FakeStepTracker()
    tracker.fail_on = "list_ci_actions_jobs"
    candidate = _pull_request()
    _seed_open_pr(tracker, candidate)
    claimed = attempt_claim(
        tracker,
        tracker,
        pr_ledger,
        _pull_request_config(tracker, ci_status=("red",)),
        candidate,
        identity_mode="dedicated",
        merge_base_resolver=lambda head, tip: "m" * 40,
    )
    from coding_agent.inputs.claim import ReleasedClaim as _Released
    assert isinstance(claimed, _Released)
    assert claimed.reason == "ci-status-unavailable"


# --- Validation and effective record (CFG) ---------------------------------------


def _pr_config_text(extra_workflow_lines: str = "") -> str:
    base = """version: 4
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
    start: ci
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      ci:
        operation: read-ci-status
        routes: {red: {end: failed}, green: {end: completed}, pending: {end: unfinished}, none: {end: unfinished}}
"""
    if extra_workflow_lines:
        base += extra_workflow_lines + "\n"
    return base



def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_validate_accepts_ci_exclude_and_ci_status(tmp_path: Path) -> None:
    """§3: a pull-request Workflow may declare ``ci`` and ``input.ci-status``."""
    text = _pr_config_text().replace(
        "    input: {type: pull-request, label: agent:review}",
        "    input: {type: pull-request, label: agent:review, ci-status: [red]}",
    ).replace(
        "    limits:",
        "    ci: {exclude: [codecov/patch]}\n    limits:",
    )
    config, faults = load_config(_write_config(tmp_path, text), "review")
    assert faults == []
    assert config is not None
    workflow = config.workflows["review"]
    assert workflow.ci_exclude == ("codecov/patch",)
    assert workflow.input.ci_status == ("red",)


def test_validate_refuses_ci_in_issue_workflows(tmp_path: Path) -> None:
    """§3: ``ci``, ``input.ci-status`` and ``read-ci-status`` are pull-request only."""
    text = _pr_config_text().replace(
        "    input: {type: pull-request, label: agent:review}",
        "    input: {type: issue, label: agent:implement, ci-status: [red]}",
    )
    _, faults = load_config(_write_config(tmp_path, text), "review")
    assert faults
    assert any("ci-status" in str(fault) for fault in faults)


def test_validate_refuses_read_ci_status_in_issue_workflows(tmp_path: Path) -> None:
    """§3: ``read-ci-status`` validates only in pull-request Workflows."""
    text = _pr_config_text().replace(
        "    input: {type: pull-request, label: agent:review}",
        "    input: {type: issue, label: agent:implement}",
    )
    _, faults = load_config(_write_config(tmp_path, text), "review")
    assert faults
    assert any("read-ci-status" in str(fault) for fault in faults)


def test_validate_refuses_unknown_ci_status_value(tmp_path: Path) -> None:
    """§3: ``ci-status`` entries are the four operation results."""
    text = _pr_config_text().replace(
        "    input: {type: pull-request, label: agent:review}",
        "    input: {type: pull-request, label: agent:review, ci-status: [blue]}",
    )
    _, faults = load_config(_write_config(tmp_path, text), "review")
    assert faults


def test_effective_record_pins_ci_selection() -> None:
    """§2.10: the effective record carries the shared CI selection."""
    record: dict[str, object] = {
        "workflow": {"input": {"ci_status": ["red"]}, "ci": {"exclude": ["flaky"]}}
    }
    assert effective_ci_status_filter(record) == ("red",)
    assert effective_ci_exclude(record) == ("flaky",)
    assert effective_ci_status_filter({"workflow": {"input": {}}}) is None
    assert effective_ci_exclude({"workflow": {}}) == ()


def test_input_decl_ci_status_defaults_to_absent() -> None:
    """Additive keys: Workflows without CI Status record byte-identical bytes."""
    assert InputDecl(type="pull-request", label="agent:review").ci_status is None


# --- Startup probe (§4.1, §18) ----------------------------------------------------


def test_config_uses_ci_status_detects_operation_and_filter(tmp_path: Path) -> None:
    """§4.1: the probe runs only when a declared Workflow uses the surface."""
    text = _pr_config_text()
    config, faults = load_config(_write_config(tmp_path, text), "review")
    assert faults == []
    assert config is not None
    assert config_uses_ci_status(config)
    assert workflow_uses_ci_status(config.workflows["review"])


def test_config_without_ci_status_needs_no_probe(tmp_path: Path) -> None:
    """§4.1: a configuration without CI Status skips the permission probe."""
    text = _pr_config_text().replace(
        "        operation: read-ci-status",
        "        operation: run-validation",
    ).replace(
        "        routes: {red: {end: failed}, green: {end: completed}, pending: {end: unfinished}, none: {end: unfinished}}",
        "        routes: {passed: {end: completed}, failed: {end: failed}}",
    )
    config, faults = load_config(_write_config(tmp_path, text), "review")
    assert faults == []
    assert config is not None
    assert not config_uses_ci_status(config)


def test_probe_ci_status_403_names_the_missing_permission(
    requests_mock: Any,
) -> None:
    """§18: a 403 names ``Actions: read``; a commit-status 403 names its own."""
    requests_mock.get(
        "https://api.github.com/repos/o/r/actions/runs",
        status_code=403,
        json={"message": "refused"},
    )
    with pytest.raises(StartupCheckFailed, match="Actions: read"):
        probe_ci_status_permissions(owner="o", repo="r", token="t", base_branch="main")


def test_probe_ci_status_second_403_names_commit_statuses(
    requests_mock: Any,
) -> None:
    """§18: the second read guards ``Commit statuses: read``."""
    requests_mock.get(
        "https://api.github.com/repos/o/r/actions/runs",
        status_code=200,
        json={"workflow_runs": []},
    )
    requests_mock.get(
        "https://api.github.com/repos/o/r/commits/main/status",
        status_code=403,
        json={"message": "refused"},
    )
    with pytest.raises(StartupCheckFailed, match="Commit statuses: read"):
        probe_ci_status_permissions(owner="o", repo="r", token="t", base_branch="main")


# --- GitLab Code Host CI Status (ADR 0050) -------------------------------------

GITLAB_BASE_URL = "https://gitlab.example.test/api/v4"
GITLAB_PROJECT_ID = 77


def _gitlab_host() -> GitLabCodeHost:
    """The GitLab Code Host over its production client type (no network)."""
    return GitLabCodeHost(
        project_path="group/project",
        project_id=GITLAB_PROJECT_ID,
        instance_url="https://gitlab.example.test",
        client=GitLabClient("gitlab-token-secret", base_url=GITLAB_BASE_URL),
        agent_login="coding-agent",
        agent_id=1001,
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
    )


def _gl_pipeline(
    pipeline_id: int,
    *,
    sha: str = HEAD,
    status: str = "success",
    source: str = "push",
) -> dict[str, Any]:
    return {
        "id": pipeline_id,
        "sha": sha,
        "ref": "main",
        "source": source,
        "status": status,
        "web_url": f"https://gitlab.example.test/pipelines/{pipeline_id}",
    }


def _gl_job(
    job_id: int,
    name: str,
    status: str,
    pipeline_id: int,
    *,
    allow_failure: bool = False,
    bridge: bool = False,
) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": job_id,
        "name": name,
        "status": status,
        "allow_failure": allow_failure,
        "web_url": f"https://gitlab.example.test/jobs/{job_id}",
        "pipeline": {"id": pipeline_id},
        "commit": {"id": HEAD},
    }
    if bridge:
        job["downstream_pipeline"] = {
            "id": 999,
            "project": {"id": 4242},
            "status": "failed",
        }
    return job


def _gl_status(
    status_id: int,
    name: str,
    status: str,
    *,
    allow_failure: bool = False,
    sha: str = HEAD,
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


class _GitLabCiFake:
    """Scripted GitLab pipelines/jobs/statuses/traces over ``requests_mock``."""

    def __init__(
        self,
        *,
        pipelines: list[dict[str, Any]] | None = None,
        child_pipelines: list[dict[str, Any]] | None = None,
        jobs: dict[int, list[dict[str, Any]]] | None = None,
        bridges: dict[int, list[dict[str, Any]]] | None = None,
        statuses: list[dict[str, Any]] | None = None,
        traces: dict[int, str | bytes | int] | None = None,
        page_size: int = 100,
    ) -> None:
        self.pipelines = pipelines or []
        self.child_pipelines = child_pipelines or []
        self.jobs = jobs or {}
        self.bridges = bridges or {}
        self.statuses = statuses or []
        self.traces = traces or {}
        self.page_size = page_size

    def _page(self, request: Any, context: Any, items: list[dict[str, Any]]) -> str:
        page = int(request.qs.get("page", ["1"])[0])
        start = (page - 1) * self.page_size
        batch = items[start : start + self.page_size]
        if start + self.page_size < len(items):
            context.headers["X-Next-Page"] = str(page + 1)
        return json.dumps(batch)

    def install(self, requests_mock: Any) -> None:
        """Register every GitLab CI endpoint the adapter reads."""

        def pipelines_callback(request: Any, context: Any) -> str:
            source = request.qs.get("source", [""])[0]
            items = self.child_pipelines if source == "parent_pipeline" else self.pipelines
            return self._page(request, context, items)

        def jobs_callback(request: Any, context: Any) -> str:
            pipeline_id = int(request.path.rstrip("/").rsplit("/", 2)[-2])
            return self._page(request, context, self.jobs.get(pipeline_id, []))

        def bridges_callback(request: Any, context: Any) -> str:
            pipeline_id = int(request.path.rstrip("/").rsplit("/", 2)[-2])
            return self._page(request, context, self.bridges.get(pipeline_id, []))

        def statuses_callback(request: Any, context: Any) -> str:
            return self._page(request, context, self.statuses)

        def trace_callback(request: Any, context: Any) -> bytes:
            # No charset: a charset-less text/plain trace, as GitLab serves.
            context.headers["Content-Type"] = "text/plain"
            job_id = int(request.path.rstrip("/").rsplit("/", 2)[-2])
            trace = self.traces.get(job_id, 404)
            if isinstance(trace, int):
                context.status_code = trace
                return b""
            if isinstance(trace, bytes):
                return trace
            return trace.encode("utf-8")

        base = f"{GITLAB_BASE_URL}/projects/{GITLAB_PROJECT_ID}"
        requests_mock.get(f"{base}/pipelines", text=pipelines_callback)
        requests_mock.get(
            re.compile(rf"{re.escape(base)}/pipelines/\d+/jobs"),
            text=jobs_callback,
        )
        requests_mock.get(
            re.compile(rf"{re.escape(base)}/pipelines/\d+/bridges"),
            text=bridges_callback,
        )
        requests_mock.get(
            f"{base}/repository/commits/{HEAD}/statuses", text=statuses_callback
        )
        requests_mock.get(
            re.compile(rf"{re.escape(base)}/jobs/\d+/trace"), content=trace_callback
        )


@pytest.mark.parametrize(
    ("older", "newer", "expected"),
    [("success", "failed", "red"), ("failed", "success", "green")],
)
def test_gitlab_latest_pipeline_per_job_name_wins(
    requests_mock: Any, older: str, newer: str, expected: str
) -> None:
    """ADR 0050: competing branch/MR pipelines on one SHA — highest pipeline id per job name wins, both directions."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5), _gl_pipeline(9)],
        jobs={
            5: [_gl_job(50, "test", older, 5)],
            9: [_gl_job(90, "test", newer, 9)],
        },
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD) == (expected, HEAD)


def test_gitlab_synthetic_sha_pipeline_never_counts(requests_mock: Any) -> None:
    """ADR 0050: a merged-result (synthetic SHA) pipeline alone contributes nothing."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, sha=OTHER_HEAD)],
        jobs={5: [_gl_job(50, "test", "failed", 5)]},
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD) == ("none", HEAD)


def test_gitlab_fresh_push_without_pipeline_is_none(requests_mock: Any) -> None:
    """ADR 0040 decision 4 / ADR 0050: no pipeline yet on the exact head reads ``none``."""
    _GitLabCiFake(pipelines=[]).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD) == ("none", HEAD)


def test_gitlab_ci_less_head_is_none(requests_mock: Any) -> None:
    """ADR 0050: a head with pipelines only for other SHAs and no statuses reads ``none`` too."""
    _GitLabCiFake(pipelines=[_gl_pipeline(5, sha=OTHER_HEAD)]).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD) == ("none", HEAD)


@pytest.mark.parametrize(
    ("attempts", "expected"),
    [
        ([(10, "failed"), (11, "success")], "green"),
        ([(10, "success"), (11, "failed")], "red"),
    ],
)
def test_gitlab_retried_job_buckets_by_latest_attempt(
    requests_mock: Any, attempts: list[tuple[int, str]], expected: str
) -> None:
    """ADR 0050: the latest attempt (highest job id) of a retried job counts."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(jid, "test", status, 5) for jid, status in attempts]},
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == expected


@pytest.mark.parametrize(
    ("status", "allow_failure", "expected"),
    [
        ("success", False, "green"),
        ("failed", False, "red"),
        ("failed", True, "red"),
        ("canceled", False, "red"),
        ("skipped", False, "green"),
        ("running", False, "pending"),
        ("preparing", False, "pending"),
        ("created", False, "pending"),
        ("pending", False, "pending"),
        ("scheduled", False, "pending"),
        ("waiting_for_resource", False, "pending"),
        ("manual", False, "pending"),
        ("manual", True, "green"),
    ],
)
def test_gitlab_job_states_bucket_per_policy(
    requests_mock: Any, status: str, allow_failure: bool, expected: str
) -> None:
    """ADR 0050: every GitLab job state normalises per the recorded policy."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(50, "test", status, 5, allow_failure=allow_failure)]},
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == expected


def test_gitlab_failed_bridge_counts_and_child_pipeline_never_counts(
    requests_mock: Any,
) -> None:
    """ADR 0050: a bridge is an ordinary job; same-project child-pipeline jobs never count."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        child_pipelines=[_gl_pipeline(6)],
        bridges={5: [_gl_job(50, "deploy", "failed", 5, bridge=True)]},
        jobs={
            6: [_gl_job(60, "child", "success", 6)],
        },
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "red"


def test_gitlab_successful_bridge_with_failed_child_is_green(
    requests_mock: Any,
) -> None:
    """ADR 0050: child-pipeline failures (same project) do not redden the head."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        child_pipelines=[_gl_pipeline(6)],
        bridges={5: [_gl_job(50, "deploy", "success", 5, bridge=True)]},
        jobs={
            6: [_gl_job(60, "child", "failed", 6)],
        },
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "green"


def test_gitlab_external_status_same_name_distinct_id_counts_separately(
    requests_mock: Any,
) -> None:
    """ADR 0050: a same-name external status with a distinct id counts beside the job."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(50, "test", "success", 5)]},
        statuses=[_gl_status(99, "test", "failed")],
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "red"


def test_gitlab_commit_status_row_for_a_job_is_suppressed_by_identity(
    requests_mock: Any,
) -> None:
    """ADR 0050: the commit-status row of a job (same id + name) never double-counts."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(50, "test", "success", 5)]},
        statuses=[_gl_status(50, "test", "failed")],
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "green"


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([_gl_status(20, "ext", "success"), _gl_status(21, "ext", "failed")], "red"),
        ([_gl_status(20, "ext", "failed"), _gl_status(21, "ext", "success")], "green"),
    ],
)
def test_gitlab_commit_statuses_dedupe_by_name_highest_id(
    requests_mock: Any, statuses: list[dict[str, Any]], expected: str
) -> None:
    """ADR 0050: external statuses dedupe by name, highest id wins."""
    _GitLabCiFake(statuses=statuses).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == expected


@pytest.mark.parametrize(
    ("status", "allow_failure", "expected"),
    [
        ("success", False, "green"),
        ("skipped", False, "green"),
        ("failed", False, "red"),
        ("canceled", True, "red"),
        ("error", False, "red"),
        ("pending", False, "pending"),
        ("running", False, "pending"),
        ("preparing", False, "pending"),
        ("manual", False, "pending"),
        ("manual", True, "green"),
    ],
)
def test_gitlab_commit_status_states_bucket_per_policy(
    requests_mock: Any, status: str, allow_failure: bool, expected: str
) -> None:
    """ADR 0050: every GitLab commit-status state normalises per the recorded policy."""
    _GitLabCiFake(
        statuses=[_gl_status(20, "ext", status, allow_failure=allow_failure)]
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == expected


def test_gitlab_run_read_ci_status_failed_job_log_tail_and_raw_facts(
    requests_mock: Any,
) -> None:
    """§10.10/ADR 0050: a failing GitLab job yields the capped redacted tail; facts carry raw + normalised state."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(7, "e2e", "failed", 5)]},
        traces={7: "boom\n" * 5000},
    ).install(requests_mock)
    outcome = run_read_ci_status(host=_gitlab_host(), head_sha=HEAD)
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert entry["name"] == "e2e"
    assert entry["state"] == "failed"
    assert entry["normalized_state"] == "failure"
    assert entry["allow_failure"] is False
    assert entry["bucket"] == "failure"
    assert entry["run_id"] == 5
    tail = entry["log_tail"]
    assert isinstance(tail, str) and tail.endswith("boom\n") and len(tail) <= 8000
    assert outcome.blobs


def test_gitlab_unavailable_trace_keeps_red_with_empty_tail(
    requests_mock: Any,
) -> None:
    """ADR 0050: a 404 trace cannot hide the failure."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        bridges={5: [_gl_job(7, "e2e", "failed", 5, bridge=True)]},
        traces={7: 404},
    ).install(requests_mock)
    outcome = run_read_ci_status(host=_gitlab_host(), head_sha=HEAD)
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert entry["log_tail"] == ""


def test_gitlab_selection_reads_no_traces(requests_mock: Any) -> None:
    """ADR 0050: the ``ci-status`` selection filter never fetches a trace."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(7, "e2e", "failed", 5)]},
        traces={7: "boom\n"},
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "red"
    assert all("/trace" not in request.path for request in requests_mock.request_history)


def test_gitlab_exclude_rules_match_job_and_status_names(requests_mock: Any) -> None:
    """§5.3/ADR 0050: operation and filter share the same ``ci.exclude`` rules."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(50, "e2e", "failed", 5)]},
        statuses=[_gl_status(99, "codecov", "failed")],
        traces={50: "boom\n"},
    ).install(requests_mock)
    host = _gitlab_host()
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("e2e",))[0] == "red"
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("codecov",))[0] == "red"
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("e2e", "codecov"))[0] == "none"
    outcome = run_read_ci_status(host=host, head_sha=HEAD, exclude=("e2e",))
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list)
    assert [str(entry["name"]) for entry in checks if isinstance(entry, dict)] == ["codecov"]


def test_gitlab_malformed_later_pipeline_page_fails_closed(requests_mock: Any) -> None:
    """ADR 0050: a malformed second page raises; it never reads ``none`` or ``green``."""

    def pipelines_callback(request: Any, context: Any) -> str:
        page = int(request.qs.get("page", ["1"])[0])
        if page == 1:
            context.headers["X-Next-Page"] = "2"
            return json.dumps([_gl_pipeline(5)])
        return json.dumps({"not": "a list"})

    base = f"{GITLAB_BASE_URL}/projects/{GITLAB_PROJECT_ID}"
    requests_mock.get(f"{base}/pipelines", text=pipelines_callback)
    with pytest.raises(StepTrackerError):
        read_ci_result(host=_gitlab_host(), head_sha=HEAD)


def test_gitlab_denied_pipeline_read_fails_closed(requests_mock: Any) -> None:
    """ADR 0050: a denied pipeline read raises so selection excludes fail-closed."""
    requests_mock.get(
        f"{GITLAB_BASE_URL}/projects/{GITLAB_PROJECT_ID}/pipelines",
        status_code=403,
        json={"message": "Forbidden"},
    )
    with pytest.raises(HostFailure):
        read_ci_result(host=_gitlab_host(), head_sha=HEAD)


def test_gitlab_unknown_job_status_raises(requests_mock: Any) -> None:
    """ADR 0050: an unknown GitLab job status is a malformed read, never a bucket."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(50, "test", "exploded", 5)]},
    ).install(requests_mock)
    with pytest.raises(StepTrackerError):
        _gitlab_host().list_ci_actions_jobs(HEAD)


def test_gitlab_paginated_reads_follow_next_page(requests_mock: Any) -> None:
    """ADR 0050: pipelines, jobs and statuses are all read across pages."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5), _gl_pipeline(6)],
        jobs={
            5: [_gl_job(50, "a", "success", 5)],
            6: [_gl_job(60, "b", "failed", 6)],
        },
        statuses=[_gl_status(20, "ext", "success"), _gl_status(21, "ext2", "success")],
        page_size=1,
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "red"


# --- GitLab jobless pipelines, bridges, transient states, traces (#968) -------


def test_gitlab_jobless_failed_pipeline_is_red_synthetic_check(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: a failed pipeline with no jobs/bridges is a synthetic ``gitlab/pipeline`` check."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, status="failed")],
    ).install(requests_mock)
    outcome = run_read_ci_status(host=_gitlab_host(), head_sha=HEAD)
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert entry["name"] == "gitlab/pipeline"
    assert entry["source"] == "commit-status"
    assert entry["state"] == "failed"
    assert entry["normalized_state"] == "failure"
    assert entry["allow_failure"] is None
    assert entry["description"] == "pipeline 5"
    assert entry["status_id"] is None
    assert entry["details_url"] == "https://gitlab.example.test/pipelines/5"
    assert all("/trace" not in request.path for request in requests_mock.request_history)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("success", "green"),
        ("skipped", "green"),
        ("failed", "red"),
        ("canceled", "red"),
        ("running", "pending"),
        ("canceling", "pending"),
        ("manual", "pending"),
        ("waiting_for_callback", "pending"),
        ("created", "pending"),
    ],
)
def test_gitlab_jobless_pipeline_statuses_bucket(
    requests_mock: Any, status: str, expected: str
) -> None:
    """ADR 0050/#968: every jobless pipeline status maps, never ``none`` for a reported pipeline."""
    _GitLabCiFake(pipelines=[_gl_pipeline(5, status=status)]).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == expected


def test_gitlab_newer_jobless_failed_pipeline_reddens_older_green_jobs(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: a newer failed jobless pipeline never reads ``green`` from older jobs."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5), _gl_pipeline(9, status="failed")],
        jobs={5: [_gl_job(50, "test", "success", 5)]},
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "red"


def test_gitlab_newer_jobless_success_supersedes_older_jobless_failed(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: only the highest-id jobless pipeline is the synthetic check."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, status="failed"), _gl_pipeline(9)],
    ).install(requests_mock)
    host = _gitlab_host()
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "green"
    statuses = host.list_ci_commit_statuses(HEAD)
    assert [(s.context, s.description) for s in statuses] == [
        ("gitlab/pipeline", "pipeline 9")
    ]


def test_gitlab_older_jobless_failed_stays_when_newer_pipeline_has_jobs(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: a newer pipeline with jobs does not supersede an older jobless failure."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, status="failed"), _gl_pipeline(9)],
        jobs={9: [_gl_job(90, "test", "success", 9)]},
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "red"


def test_gitlab_jobless_pipeline_unknown_status_raises_even_if_not_selected(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: every jobless pipeline's status is validated, selected or not."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, status="exploded"), _gl_pipeline(9, status="failed")],
    ).install(requests_mock)
    with pytest.raises(StepTrackerError):
        _gitlab_host().list_ci_commit_statuses(HEAD)


def test_gitlab_jobless_pipeline_missing_status_raises(requests_mock: Any) -> None:
    """ADR 0050/#968: a jobless pipeline without a string status is malformed."""
    pipeline = _gl_pipeline(5)
    del pipeline["status"]
    _GitLabCiFake(pipelines=[pipeline]).install(requests_mock)
    with pytest.raises(StepTrackerError):
        _gitlab_host().list_ci_commit_statuses(HEAD)


def test_gitlab_external_status_named_gitlab_pipeline_coexists_with_synthetic(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: the synthetic check is appended, never deduped against a real external status."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, status="failed")],
        statuses=[_gl_status(99, "gitlab/pipeline", "success")],
    ).install(requests_mock)
    host = _gitlab_host()
    statuses = host.list_ci_commit_statuses(HEAD)
    assert [(s.context, s.status_id, s.state) for s in statuses] == [
        ("gitlab/pipeline", 99, "success"),
        ("gitlab/pipeline", None, "failure"),
    ]
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "red"


def test_gitlab_exclude_gitlab_pipeline_removes_only_matching_checks(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: ``ci.exclude`` matching ``gitlab/pipeline`` leaves other checks."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, status="failed"), _gl_pipeline(9)],
        jobs={9: [_gl_job(90, "e2e", "failed", 9)]},
    ).install(requests_mock)
    host = _gitlab_host()
    outcome = run_read_ci_status(host=host, head_sha=HEAD, exclude=("gitlab/pipeline",))
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list)
    assert [str(entry["name"]) for entry in checks if isinstance(entry, dict)] == ["e2e"]


def test_gitlab_failed_bridge_and_external_success_same_name_is_red(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: a same-name external success never hides a failed bridge."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        bridges={5: [_gl_job(51, "deploy", "failed", 5, bridge=True)]},
        statuses=[
            _gl_status(51, "deploy", "failed"),
            _gl_status(52, "deploy", "success"),
        ],
    ).install(requests_mock)
    host = _gitlab_host()
    jobs = host.list_ci_actions_jobs(HEAD)
    assert [(j.job_id, j.job_name, j.conclusion) for j in jobs] == [
        (51, "deploy", "failure")
    ]
    # The bridge's own status row (51) is suppressed; the distinct external 52 counts.
    statuses = host.list_ci_commit_statuses(HEAD)
    assert [(s.status_id, s.context, s.state) for s in statuses] == [
        (52, "deploy", "success")
    ]
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "red"


def test_gitlab_failed_bridge_in_child_pipeline_never_counts(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: child bridges are identity-only; a failed child bridge never reddens."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        child_pipelines=[_gl_pipeline(6)],
        jobs={5: [_gl_job(50, "test", "success", 5)]},
        bridges={6: [_gl_job(61, "deploy", "failed", 6, bridge=True)]},
        statuses=[_gl_status(61, "deploy", "failed")],
    ).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "green"


def test_gitlab_bridge_served_only_via_jobs_is_not_counted(
    requests_mock: Any,
) -> None:
    """ADR 0050/#968: bridges come from ``/bridges``; a downstream-carrying jobs entry is not a bridge."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(51, "deploy", "failed", 5, bridge=True)]},
    ).install(requests_mock)
    host = _gitlab_host()
    assert host.list_ci_actions_jobs(HEAD) == []
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "green"


def test_gitlab_bridge_unknown_status_raises(requests_mock: Any) -> None:
    """ADR 0050/#968: an unknown bridge status is malformed like an unknown job status."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        bridges={5: [_gl_job(51, "deploy", "exploded", 5, bridge=True)]},
    ).install(requests_mock)
    with pytest.raises(StepTrackerError):
        _gitlab_host().list_ci_actions_jobs(HEAD)


@pytest.mark.parametrize(
    ("status", "expected_status"),
    [("canceling", "in_progress"), ("waiting_for_callback", "waiting")],
)
def test_gitlab_transient_job_statuses_are_pending(
    requests_mock: Any, status: str, expected_status: str
) -> None:
    """ADR 0050/#968: ``canceling``/``waiting_for_callback`` jobs pend, normalised per the brief."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(50, "test", status, 5)]},
    ).install(requests_mock)
    outcome = run_read_ci_status(host=_gitlab_host(), head_sha=HEAD)
    assert outcome.result == "pending"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert entry["state"] == status
    assert entry["normalized_state"] == expected_status


@pytest.mark.parametrize("status", ["canceling", "waiting_for_callback"])
def test_gitlab_transient_commit_statuses_are_pending(
    requests_mock: Any, status: str
) -> None:
    """ADR 0050/#968: ``canceling``/``waiting_for_callback`` commit statuses pend."""
    _GitLabCiFake(statuses=[_gl_status(20, "ext", status)]).install(requests_mock)
    assert read_ci_result(host=_gitlab_host(), head_sha=HEAD)[0] == "pending"


def test_gitlab_unknown_commit_status_raises(requests_mock: Any) -> None:
    """ADR 0050/#968: an unknown commit-status state still fails closed."""
    _GitLabCiFake(statuses=[_gl_status(20, "ext", "exploded")]).install(requests_mock)
    with pytest.raises(StepTrackerError):
        _gitlab_host().list_ci_commit_statuses(HEAD)


def test_gitlab_duo_workflow_pipeline_counts(requests_mock: Any) -> None:
    """ADR 0050/#968: ``duo_workflow`` counts like every other main-pipeline source."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5, source="duo_workflow")],
        jobs={5: [_gl_job(50, "duo", "failed", 5)]},
    ).install(requests_mock)
    host = _gitlab_host()
    assert read_ci_result(host=host, head_sha=HEAD)[0] == "red"
    assert read_ci_result(host=host, head_sha=HEAD, exclude=("duo",))[0] == "none"


def test_gitlab_trace_utf8_without_charset_preserved(requests_mock: Any) -> None:
    """ADR 0050/#968: a charset-less UTF-8 trace decodes as UTF-8 in tail and archive."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(7, "e2e", "failed", 5)]},
        traces={7: "✗ błąd\n".encode()},
    ).install(requests_mock)
    outcome = run_read_ci_status(host=_gitlab_host(), head_sha=HEAD)
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert "✗ błąd" in str(entry["log_tail"])
    assert "✗ błąd" in b"".join(outcome.blobs.values()).decode("utf-8")


def test_gitlab_trace_invalid_utf8_replaced(requests_mock: Any) -> None:
    """ADR 0050/#968: invalid UTF-8 trace bytes become U+FFFD and the read still completes."""
    _GitLabCiFake(
        pipelines=[_gl_pipeline(5)],
        jobs={5: [_gl_job(7, "e2e", "failed", 5)]},
        traces={7: b"bad \xff byte\n"},
    ).install(requests_mock)
    outcome = run_read_ci_status(host=_gitlab_host(), head_sha=HEAD)
    assert outcome.result == "red"
    checks = outcome.facts["checks"]
    assert isinstance(checks, list) and len(checks) == 1
    entry = checks[0]
    assert isinstance(entry, dict)
    assert "�" in str(entry["log_tail"])


def _install_gitlab_page_failure(
    requests_mock: Any, *, endpoint: str, mode: str
) -> None:
    """Install CI endpoints whose ``endpoint`` second page fails per ``mode``."""

    def fail(context: Any) -> str:
        if mode == "500":
            context.status_code = 500
            return ""
        if mode == "nonlist":
            return json.dumps({"not": "a list"})
        return "not-json{"

    def paged(request: Any, context: Any, items: list[dict[str, Any]]) -> str:
        page = int(request.qs.get("page", ["1"])[0])
        if mode == "bound":
            context.headers["X-Next-Page"] = str(page + 1)
            return json.dumps(items)
        if page >= 2:
            return fail(context)
        context.headers["X-Next-Page"] = "2"
        return json.dumps(items)

    def plain(items: list[dict[str, Any]]) -> str:
        return json.dumps(items)

    def pipelines_callback(request: Any, context: Any) -> str:
        items = [] if endpoint == "statuses" else [_gl_pipeline(5)]
        return paged(request, context, items) if endpoint == "pipelines" else plain(items)

    def jobs_callback(request: Any, context: Any) -> str:
        return paged(request, context, []) if endpoint == "jobs" else plain([])

    def bridges_callback(request: Any, context: Any) -> str:
        return paged(request, context, []) if endpoint == "bridges" else plain([])

    def statuses_callback(request: Any, context: Any) -> str:
        return paged(request, context, []) if endpoint == "statuses" else plain([])

    base = f"{GITLAB_BASE_URL}/projects/{GITLAB_PROJECT_ID}"
    requests_mock.get(f"{base}/pipelines", text=pipelines_callback)
    requests_mock.get(
        re.compile(rf"{re.escape(base)}/pipelines/\d+/jobs"), text=jobs_callback
    )
    requests_mock.get(
        re.compile(rf"{re.escape(base)}/pipelines/\d+/bridges"),
        text=bridges_callback,
    )
    requests_mock.get(
        f"{base}/repository/commits/{HEAD}/statuses", text=statuses_callback
    )


@pytest.mark.parametrize("endpoint", ["pipelines", "jobs", "bridges", "statuses"])
@pytest.mark.parametrize("mode", ["500", "nonlist", "badjson"])
def test_gitlab_malformed_or_failed_later_page_raises(
    requests_mock: Any, endpoint: str, mode: str
) -> None:
    """ADR 0050/#968 (#946): a page-2 500 or malformed body fails closed for every CI list."""
    _install_gitlab_page_failure(requests_mock, endpoint=endpoint, mode=mode)
    # A 500 exhausts the retry layer as a HostFailure; malformed bodies
    # are StepTrackerErrors (a HostFailure subclass).
    with pytest.raises(HostFailure):
        read_ci_result(host=_gitlab_host(), head_sha=HEAD)


@pytest.mark.parametrize("endpoint", ["pipelines", "jobs", "bridges", "statuses"])
def test_gitlab_page_bound_fails_closed(requests_mock: Any, endpoint: str) -> None:
    """ADR 0050/#968 (#946): an endless next-page chain raises at the bound, never truncates."""
    _install_gitlab_page_failure(requests_mock, endpoint=endpoint, mode="bound")
    with pytest.raises(HostFailure):
        read_ci_result(host=_gitlab_host(), head_sha=HEAD)


# --- GitLab startup probe (§18, ADR 0050) ---------------------------------------


def _install_gitlab_probe_fake(
    requests_mock: Any,
    *,
    pipelines_status: int = 200,
    pipelines_body: Any = None,
    branch_status: int = 200,
    statuses_status: int = 200,
    statuses_body: Any = None,
) -> None:
    base = f"{GITLAB_BASE_URL}/projects/{GITLAB_PROJECT_ID}"
    requests_mock.get(
        f"{base}/pipelines",
        status_code=pipelines_status,
        json=[] if pipelines_body is None else pipelines_body,
    )
    requests_mock.get(
        f"{base}/repository/branches/main",
        status_code=branch_status,
        json={"commit": {"id": HEAD}},
    )
    requests_mock.get(
        f"{base}/repository/commits/{HEAD}/statuses",
        status_code=statuses_status,
        json=[] if statuses_body is None else statuses_body,
    )


def test_gitlab_probe_passes_on_readable_pipelines_and_statuses(
    requests_mock: Any,
) -> None:
    """§18/ADR 0050: both CI reads probe clean."""
    _install_gitlab_probe_fake(requests_mock)
    probe_code_host_ci_permissions(
        instance_url="https://gitlab.example.test",
        token="t",
        project_id=GITLAB_PROJECT_ID,
        base_branch="main",
    )


def test_gitlab_probe_403_names_the_pipelines_read(requests_mock: Any) -> None:
    """§18/ADR 0050: a pipelines 403 names the pipelines read."""
    _install_gitlab_probe_fake(requests_mock, pipelines_status=403)
    with pytest.raises(GitLabStartupCheckFailed, match="pipelines"):
        probe_code_host_ci_permissions(
            instance_url="https://gitlab.example.test",
            token="t",
            project_id=GITLAB_PROJECT_ID,
            base_branch="main",
        )


def test_gitlab_probe_second_403_names_the_commit_status_read(
    requests_mock: Any,
) -> None:
    """§18/ADR 0050: a commit-status 403 names its own read."""
    _install_gitlab_probe_fake(requests_mock, statuses_status=403)
    with pytest.raises(GitLabStartupCheckFailed, match="commit-status"):
        probe_code_host_ci_permissions(
            instance_url="https://gitlab.example.test",
            token="t",
            project_id=GITLAB_PROJECT_ID,
            base_branch="main",
        )


def test_gitlab_probe_500_on_pipelines_raises_instead_of_passing(
    requests_mock: Any,
) -> None:
    """§18/ADR 0050: a 500 probe read refuses startup; it never passes silently."""
    _install_gitlab_probe_fake(requests_mock, pipelines_status=500)
    with pytest.raises(GitLabStartupCheckFailed):
        probe_code_host_ci_permissions(
            instance_url="https://gitlab.example.test",
            token="t",
            project_id=GITLAB_PROJECT_ID,
            base_branch="main",
        )


def test_gitlab_probe_timeout_raises_instead_of_passing(requests_mock: Any) -> None:
    """§18/ADR 0050: a timed-out probe read refuses startup."""
    requests_mock.get(
        f"{GITLAB_BASE_URL}/projects/{GITLAB_PROJECT_ID}/pipelines",
        exc=requests.Timeout("slow"),
    )
    with pytest.raises(GitLabStartupCheckFailed, match="pipelines"):
        probe_code_host_ci_permissions(
            instance_url="https://gitlab.example.test",
            token="t",
            project_id=GITLAB_PROJECT_ID,
            base_branch="main",
        )


def test_gitlab_probe_malformed_statuses_body_raises(requests_mock: Any) -> None:
    """§18/ADR 0050: a non-list commit-status probe body refuses startup."""
    _install_gitlab_probe_fake(requests_mock, statuses_body={"not": "a list"})
    with pytest.raises(GitLabStartupCheckFailed):
        probe_code_host_ci_permissions(
            instance_url="https://gitlab.example.test",
            token="t",
            project_id=GITLAB_PROJECT_ID,
            base_branch="main",
        )
