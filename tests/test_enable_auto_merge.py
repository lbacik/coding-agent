"""The ``enable-auto-merge`` Runtime Operation: GitHub native auto-merge.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.9
(``enable-auto-merge`` on the delivery pull request: ``enabled`` /
``already-enabled`` / ``unavailable``), §14.1 (every write has an Effect
Intent and an Effect Receipt) and §14.2 (settlement on restart: an enabled
or merged pull request is a receipt; a human-disabled auto-merge is a
reversal and is never re-created).
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from support.fake_step_tracker import FakeStepTracker
from support.workflow_config import load_config

from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import AutoMergeState, InputPullRequest, TrackedInput
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.effects.modules import AutoMergeTarget
from coding_agent.runtime.effects.registry import module_for_intent
from coding_agent.runtime.step_operations import GateFailed
from coding_agent.runtime.step_publication import run_enable_auto_merge
from coding_agent.runtime.step_recovery import settle_step_effect
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, BareRepoRemote

ATTEMPT = "implement#7/1"
WORKFLOW_ID = "implement"
CONFIG_DIGEST = "cfg-digest-1"
ATTEMPT_BRANCH = "agent/implement/7/1-greeting"


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", cwd=path)
    _git("config", "user.email", "agent@example.com", cwd=path)
    _git("config", "user.name", "agent", cwd=path)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=path)
    _git("commit", "-qm", "initial", cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def _init_bare(bare: Path) -> Path:
    completed = subprocess.run(
        ["git", "init", "-q", "--bare", str(bare)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return bare


def _pub_git(repo: Path) -> AttemptWorkspaceGit:
    bare = repo.parent / "pub-remote.git"
    if not bare.exists():
        _init_bare(bare)
    return AttemptWorkspaceGit(
        repo,
        "agent",
        "1+agent@users.noreply.github.com",
        BareRepoRemote(repo, bare),
    )


def _open_delivery_pr(
    tracker: FakeStepTracker,
    head_sha: str,
    *,
    draft: bool = False,
    state: str = "open",
    merged: bool = False,
) -> InputPullRequest:
    """Open the Attempt's delivery pull request on the fake tracker."""
    opened = tracker.open_pull_request(
        title="Add a greeting",
        head_branch=ATTEMPT_BRANCH,
        base_branch="main",
        body="Implements the greeting.",
        draft=draft,
        marker=AttemptMarker(
            attempt=ATTEMPT,
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        ),
    )
    placed = replace(opened, head_sha=head_sha, state=state, merged=merged)
    tracker.opened_pull_requests[-1] = placed
    return placed


def _auto_kwargs(
    repo: Path,
    tracker: FakeStepTracker,
    ledger: RunLedger,
    *,
    method: str | None = None,
    requires: tuple[tuple[str, str], ...] = (),
    gate: GateResult | None = None,
    claim_active: bool = True,
    step_id: str = "auto-merge",
    seq: int = 1,
) -> dict[str, object]:
    if not ledger.has_attempt(ATTEMPT):
        ledger.open_attempt(
            ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID}
        )
    return {
        "git": _pub_git(repo),
        "attempt_id": ATTEMPT,
        "workflow_id": WORKFLOW_ID,
        "input_number": 7,
        "attempt_branch": ATTEMPT_BRANCH,
        "config_digest": CONFIG_DIGEST,
        "with_method": method,
        "with_requires": requires,
        "gate": (lambda: gate) if gate is not None else None,
        "claim_active": claim_active,
        "inputs": tracker,
        "code_host": tracker,
        "ledger": ledger,
        "step_id": step_id,
        "seq": seq,
    }


def _enable_calls(tracker: FakeStepTracker) -> int:
    return sum(1 for name, _ in tracker.calls if name == "enable_auto_merge")


# --- Validation ---------------------------------------------------------------


def _config_text(steps_yaml: str, *, input_type: str = "issue") -> str:
    return f"""\
version: 4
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
    prices-usd-per-mtok: {{input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000
workflows:
  implement:
    model: sonnet
    input: {{type: {input_type}, label: agent:implement}}
    limits: {{cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}}
    start: process
    defaults:
      max-executions: 1
      routes: {{error: {{end: failed}}, limit-exceeded: {{end: failed}}}}
    steps:
{steps_yaml}
"""


_VALID_STEPS = """\
      process:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: open-pr}
      open-pr:
        operation: open-pull-request
        with: {body: process.done.summary, draft: false}
        routes: {opened: auto-merge, already-open: auto-merge, unavailable-revision: {end: blocked}}
      auto-merge:
        operation: enable-auto-merge
        with: {method: squash}
        routes: {enabled: {end: completed}, already-enabled: {end: completed}, unavailable: {end: completed}}
"""


def _write_config(tmp_path: Path, text: str) -> Path:
    config = tmp_path / "workflows.yaml"
    config.write_text(text, encoding="utf-8")
    return config


def test_valid_enable_auto_merge_config_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ready `open-pull-request` plus `enable-auto-merge` validates."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg, faults = load_config(_write_config(tmp_path, _config_text(_VALID_STEPS)))
    assert not faults
    assert cfg is not None
    step = cfg.workflows["implement"].steps["auto-merge"]
    assert step.operation == "enable-auto-merge"
    assert step.with_method == "squash"


def test_enable_auto_merge_allowed_in_pull_request_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`enable-auto-merge` acts on the Input pull request in `pull-request` Workflows (ADR 0042)."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    steps = """\
      process:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: auto-merge}
      auto-merge:
        operation: enable-auto-merge
        with: {method: squash}
        routes: {enabled: {end: completed}, already-enabled: {end: completed}, unavailable: {end: completed}}
"""
    cfg, faults = load_config(
        _write_config(tmp_path, _config_text(steps, input_type="pull-request"))
    )
    assert not faults
    assert cfg is not None
    step = cfg.workflows["implement"].steps["auto-merge"]
    assert step.operation == "enable-auto-merge"


def test_enable_auto_merge_refused_after_draft_only_open_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub rejects auto-merge on drafts: draft-only Workflows are refused."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    steps = _VALID_STEPS.replace("draft: false", "draft: true")
    _, faults = load_config(_write_config(tmp_path, _config_text(steps)))
    assert faults
    assert any("needs a non-draft `open-pull-request` step" in str(f) for f in faults)


def test_enable_auto_merge_refused_without_any_open_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`enable-auto-merge` needs a delivery pull request to act on."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    steps = """\
      process:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: auto-merge}
      auto-merge:
        operation: enable-auto-merge
        with: {method: squash}
        routes: {enabled: {end: completed}, already-enabled: {end: completed}, unavailable: {end: completed}}
"""
    _, faults = load_config(_write_config(tmp_path, _config_text(steps)))
    assert faults
    assert any("needs a non-draft `open-pull-request` step" in str(f) for f in faults)


def test_enable_auto_merge_method_spelling_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`with.method` is `merge`, `squash` or `rebase`."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    steps = _VALID_STEPS.replace("method: squash", "method: fast-forward")
    _, faults = load_config(_write_config(tmp_path, _config_text(steps)))
    assert faults
    assert any("`merge`, `squash` or `rebase`" in str(f) for f in faults)


def test_method_applies_only_to_enable_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`with.method` on any other operation is refused."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    steps = """\
      push:
        operation: commit-and-push
        with: {method: squash}
        routes: {pushed: {end: completed}, no-changes: {end: completed}}
"""
    _, faults = load_config(_write_config(tmp_path, _config_text(steps)))
    assert faults
    assert any("applies only to `enable-auto-merge` steps" in str(f) for f in faults)


# --- Forward path -------------------------------------------------------------


def test_enabled_from_the_open_delivery_pr(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§10.9: a ready delivery PR gets native auto-merge through an intent."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "enabled"
    assert outcome.pull_number == opened.number
    assert outcome.merge_method == "squash"
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None
    assert record.status == "receipt"
    assert record.remote_id == str(opened.number)
    assert record.expected_target is not None
    assert record.expected_target.get("operation") == "enable-auto-merge"
    assert record.expected_target.get("pull_number") == opened.number
    assert _enable_calls(tracker) == 1


def test_explicit_merge_method_is_honoured(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """`with.method: merge` reaches the write verbatim."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger, method="merge")  # type: ignore[arg-type]
    )
    assert outcome.result == "enabled"
    assert outcome.merge_method == "merge"
    assert tracker.auto_merge[opened.number] == AutoMergeState(
        enabled=True, merge_method="merge", merged=False
    )


def test_second_run_is_already_enabled_without_a_second_write(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14: the same execution never enables twice."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _open_delivery_pr(tracker, head)
    first = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert first.result == "enabled"
    second = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert second.result == "already-enabled"
    assert _enable_calls(tracker) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None
    assert record.status == "receipt"


def test_remote_enabled_without_a_receipt_is_already_enabled(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14.2: a landed write found remotely settles without writing twice."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head)
    tracker.auto_merge[opened.number] = AutoMergeState(
        enabled=True, merge_method="squash", merged=False
    )
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "already-enabled"
    assert outcome.pull_number == opened.number
    assert _enable_calls(tracker) == 0


def test_merged_delivery_pr_is_already_enabled(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14.2: an already-merged delivery PR counts as fulfilled."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head, state="closed", merged=True)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "already-enabled"
    assert outcome.pull_number == opened.number
    assert _enable_calls(tracker) == 0


def test_human_disabled_auto_merge_is_never_recreated(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14.3: a reversal ends `already-enabled` without a new write."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head)
    first = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert first.result == "enabled"
    del tracker.auto_merge[opened.number]
    second = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger, seq=2)  # type: ignore[arg-type]
    )
    assert second.result == "already-enabled"
    assert _enable_calls(tracker) == 1


def test_repository_setting_off_is_unavailable(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§10.9: "Allow auto-merge" off ends `unavailable`, never `error`."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    tracker.auto_merge_allowed = False
    opened = _open_delivery_pr(tracker, head)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert outcome.pull_number == opened.number
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None
    assert record.status == "not-performed"
    assert "unavailable" in record.rendered_payload


def test_draft_delivery_pr_is_unavailable_without_a_write(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """GitHub rejects auto-merge on drafts: no intent is written."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head, draft=True)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert outcome.pull_number == opened.number
    assert ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0) is None
    assert _enable_calls(tracker) == 0


def test_moved_head_is_unavailable_without_a_write(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """The head compare-and-swap: a moved head is `unavailable`."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _open_delivery_pr(tracker, "0" * 40)
    assert head != "0" * 40
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0) is None
    assert _enable_calls(tracker) == 0


def test_missing_delivery_pr_is_unavailable(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """No delivery pull request: nothing to enable auto-merge on."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert outcome.pull_number is None
    assert ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0) is None


def test_closed_delivery_pr_is_unavailable(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A closed (unmerged) delivery PR cannot take auto-merge."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    opened = _open_delivery_pr(tracker, head, state="closed")
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert outcome.pull_number == opened.number
    assert _enable_calls(tracker) == 0


def test_requires_unmet_before_any_write(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§10.1: `requires` binds the revision being published."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _open_delivery_pr(tracker, head)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(  # type: ignore[arg-type]
            repo,
            tracker,
            ledger,
            requires=(("run-validation", "passed"),),
        )
    )
    assert outcome.result == "requirement-unmet"
    assert ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0) is None
    assert _enable_calls(tracker) == 0


def test_gate_and_claim_hold_before_any_write(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§10.1: Drift or withdrawal raises `GateFailed`, never routed."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _open_delivery_pr(tracker, head)
    with pytest.raises(GateFailed):
        run_enable_auto_merge(
            **_auto_kwargs(  # type: ignore[arg-type]
                repo,
                tracker,
                ledger,
                gate=GateResult(status="drift", reason="content-changed"),
            )
        )
    with pytest.raises(GateFailed):
        run_enable_auto_merge(
            **_auto_kwargs(repo, tracker, ledger, claim_active=False)  # type: ignore[arg-type]
        )


def test_unknown_method_is_error(tmp_path: Path, ledger: RunLedger) -> None:
    """A method validation missed is an operational `error`, not a write."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _open_delivery_pr(tracker, head)
    outcome = run_enable_auto_merge(
        **_auto_kwargs(repo, tracker, ledger, method="fast-forward")  # type: ignore[arg-type]
    )
    assert outcome.result == "error"
    assert _enable_calls(tracker) == 0


# --- Settlement ---------------------------------------------------------------


def _open_attempt_with_pr_receipt(
    ledger: RunLedger, pull_number: int
) -> None:
    ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.record_step_effect_intent(
        ATTEMPT,
        "open-pr",
        1,
        0,
        rendered_payload="open-pull-request",
        expected_target={
            "operation": "open-pull-request",
            "base_branch": "main",
            "head_branch": ATTEMPT_BRANCH,
            "revision": "h" * 40,
            "draft": False,
            "title": "Add a greeting",
        },
    )
    ledger.record_step_effect_receipt(
        ATTEMPT, "open-pr", 1, 0, remote_id=str(pull_number)
    )


def _crash_intent(
    ledger: RunLedger, pull_number: int, revision: str
) -> None:
    ledger.open_attempt(ATTEMPT, effective_configuration={"workflow": WORKFLOW_ID})
    ledger.record_step_effect_intent(
        ATTEMPT,
        "auto-merge",
        1,
        0,
        rendered_payload=f"enable-auto-merge {ATTEMPT}: squash on #{pull_number}",
        expected_target=AutoMergeTarget(
            pull_number=pull_number,
            merge_method="squash",
            revision=revision,
            head_branch=ATTEMPT_BRANCH,
        ).to_dict(),
    )


def test_settlement_records_a_landed_write(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14.2: the write landed before the crash — the receipt is recorded."""
    del tmp_path
    tracker = FakeStepTracker(agent_id=1001)
    opened = tracker.open_pull_request(
        title="Add a greeting",
        head_branch=ATTEMPT_BRANCH,
        base_branch="main",
        body="Implements the greeting.",
        draft=False,
        marker=AttemptMarker(
            attempt=ATTEMPT,
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        ),
    )
    head = "a" * 40
    tracker.opened_pull_requests[-1] = replace(opened, head_sha=head)
    tracker.auto_merge[opened.number] = AutoMergeState(
        enabled=True, merge_method="squash", merged=False
    )
    _crash_intent(ledger, opened.number, head)
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    module = module_for_intent(intent)
    assert module is not None
    assert module.operation == "enable-auto-merge"
    assert (
        settle_step_effect(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            intent=intent,
            number=7,
            input_type="issue",
        )
        == "receipt"
    )
    assert _enable_calls(tracker) == 0
    settled = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert settled is not None
    assert settled.status == "receipt"


def test_settlement_performs_an_absent_write_once(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14.2: the write never landed — settlement performs it once."""
    del tmp_path
    tracker = FakeStepTracker(agent_id=1001)
    opened = tracker.open_pull_request(
        title="Add a greeting",
        head_branch=ATTEMPT_BRANCH,
        base_branch="main",
        body="Implements the greeting.",
        draft=False,
        marker=AttemptMarker(
            attempt=ATTEMPT,
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        ),
    )
    head = "b" * 40
    tracker.opened_pull_requests[-1] = replace(opened, head_sha=head)
    _crash_intent(ledger, opened.number, head)
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    assert (
        settle_step_effect(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            intent=intent,
            number=7,
            input_type="issue",
        )
        == "performed"
    )
    assert _enable_calls(tracker) == 1
    settled = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert settled is not None
    assert settled.status == "receipt"


def test_settlement_refuses_a_moved_head(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """§14.2: the head moved in the crash window — `not-performed`."""
    del tmp_path
    tracker = FakeStepTracker(agent_id=1001)
    opened = tracker.open_pull_request(
        title="Add a greeting",
        head_branch=ATTEMPT_BRANCH,
        base_branch="main",
        body="Implements the greeting.",
        draft=False,
        marker=AttemptMarker(
            attempt=ATTEMPT,
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        ),
    )
    tracker.opened_pull_requests[-1] = replace(opened, head_sha="c" * 40)
    _crash_intent(ledger, opened.number, "d" * 40)
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    assert (
        settle_step_effect(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            intent=intent,
            number=7,
            input_type="issue",
        )
        == "not-performed"
    )
    assert _enable_calls(tracker) == 0

def test_closed_match_is_refetched_for_its_merged_flag() -> None:
    """The list read carries no `merged` flag: a closed match is re-read by number."""
    from unittest.mock import MagicMock, patch

    from coding_agent.github.client import GitHubClient
    from coding_agent.inputs.github import GitHubStepTracker

    tracker = GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient(
            "github_pat_testtoken", base_url="https://api.github.test"
        ),
        agent_login="coding-agent",
        agent_id=1001,
    )
    listed = {
        "number": 101,
        "state": "closed",
        "title": "Add a greeting",
        "body": "Implements the greeting.",
        "draft": False,
        "head": {"sha": "a" * 40, "ref": ATTEMPT_BRANCH},
        "base": {"ref": "main"},
        "user": {"login": "coding-agent", "id": 1001},
        "html_url": "https://github.test/octocat/sandbox/pull/101",
    }
    single = {**listed, "merged": True, "node_id": "PR_node_101"}
    list_response = MagicMock(status_code=200)
    list_response.json.return_value = [listed]
    single_response = MagicMock(status_code=200)
    single_response.json.return_value = single
    with patch.object(
        GitHubStepTracker, "_request", side_effect=[list_response, single_response]
    ):
        found = tracker.find_delivery_pull_request(ATTEMPT_BRANCH)
    assert found is not None
    assert found.number == 101
    assert found.merged is True


# --- Pull-request Input -------------------------------------------------------

PR_NUMBER = 7


def _seed_input_pr(
    tracker: FakeStepTracker,
    head_sha: str,
    *,
    author_login: str | None = None,
    author_id: int | None = None,
    draft: bool = False,
    state: str = "open",
    merged: bool = False,
) -> InputPullRequest:
    """Seed the Input pull request on the fake tracker (ADR 0042)."""
    login = author_login if author_login is not None else tracker.agent_login
    aid = author_id if author_id is not None else tracker.agent_id
    pr = InputPullRequest(
        number=PR_NUMBER,
        url=f"https://github.test/octocat/sandbox/pull/{PR_NUMBER}",
        title="Fix the bug",
        head_branch="fix-branch",
        base_branch="main",
        body="Fixes the bug.",
        state=state,
        author_login=login,
        author_id=aid,
        marker_present=False,
        draft=draft,
        head_sha=head_sha,
        merged=merged,
        node_id=f"PR_node_{PR_NUMBER}",
    )
    tracker.opened_pull_requests.append(pr)
    tracker.inputs[PR_NUMBER] = TrackedInput(
        number=PR_NUMBER,
        input_type="pull-request",
        title="Fix the bug",
        body="Fixes the bug.",
        is_open=(state == "open" and not merged),
        labels=(),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login=login,
        author_id=aid,
        draft=draft,
        merged=merged,
        head_sha=head_sha,
        head_branch="fix-branch",
        base_branch="main",
    )
    return pr


def _pr_kwargs(
    repo: Path,
    tracker: FakeStepTracker,
    ledger: RunLedger,
    *,
    expected_head: str | None = None,
    method: str | None = None,
) -> dict[str, object]:
    base = _auto_kwargs(repo, tracker, ledger, method=method)
    base["input_type"] = "pull-request"
    base["expected_head"] = expected_head
    return base


def test_pr_input_enabled_for_agent_authored_head(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """ADR 0042: an agent-authored Input PR at the published head gets auto-merge."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _seed_input_pr(tracker, head)
    outcome = run_enable_auto_merge(
        **_pr_kwargs(repo, tracker, ledger, expected_head=head)  # type: ignore[arg-type]
    )
    assert outcome.result == "enabled"
    assert outcome.pull_number == PR_NUMBER
    assert _enable_calls(tracker) == 1
    record = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert record is not None
    assert record.status == "receipt"
    assert record.expected_target is not None
    assert record.expected_target.get("pull_number") == PR_NUMBER


def test_pr_input_unavailable_for_human_authored_pr(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """ADR 0042 author guard: a human's own PR is never set to auto-merge."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _seed_input_pr(tracker, head, author_login="human", author_id=424242)
    outcome = run_enable_auto_merge(
        **_pr_kwargs(repo, tracker, ledger, expected_head=head)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert outcome.pull_number == PR_NUMBER
    assert _enable_calls(tracker) == 0
    assert ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0) is None


def test_pr_input_reversal_from_timeline_is_already_enabled(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """ADR 0042 reversal guard: a timeline disable by a non-Agent ends already-enabled."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _seed_input_pr(tracker, head)
    tracker.auto_merge_disabled_by_human.add(PR_NUMBER)
    outcome = run_enable_auto_merge(
        **_pr_kwargs(repo, tracker, ledger, expected_head=head)  # type: ignore[arg-type]
    )
    assert outcome.result == "already-enabled"
    assert outcome.pull_number == PR_NUMBER
    assert _enable_calls(tracker) == 0


def test_pr_input_moved_head_is_unavailable(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """ADR 0042 head pinning: a moved head never arms auto-merge."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _seed_input_pr(tracker, "f" * 40)
    outcome = run_enable_auto_merge(
        **_pr_kwargs(repo, tracker, ledger, expected_head=head)  # type: ignore[arg-type]
    )
    assert outcome.result == "unavailable"
    assert _enable_calls(tracker) == 0


def test_pr_input_merged_is_already_enabled(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """An already-merged Input PR ends already-enabled like the delivery PR."""
    repo = tmp_path / "repo"
    head = _init_repo(repo)
    tracker = FakeStepTracker(agent_id=1001)
    _seed_input_pr(tracker, head, state="closed", merged=True)
    outcome = run_enable_auto_merge(
        **_pr_kwargs(repo, tracker, ledger, expected_head=head)  # type: ignore[arg-type]
    )
    assert outcome.result == "already-enabled"
    assert _enable_calls(tracker) == 0


def test_pr_input_settlement_performs_absent_write_once(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """OP-33: a crash between the Input intent and its write settles once."""
    del tmp_path
    tracker = FakeStepTracker(agent_id=1001)
    head = "b" * 40
    _seed_input_pr(tracker, head)
    _crash_intent(ledger, PR_NUMBER, head)
    intent = ledger.get_step_effect(ATTEMPT, "auto-merge", 1, 0)
    assert intent is not None
    assert (
        settle_step_effect(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            intent=intent,
            number=PR_NUMBER,
            input_type="pull-request",
        )
        == "performed"
    )
    assert _enable_calls(tracker) == 1


def test_auto_merge_disabled_by_other_reads_timeline() -> None:
    """ADR 0042: the timeline distinguishes a human disable from our own."""
    from unittest.mock import patch

    from coding_agent.github.client import GitHubClient
    from coding_agent.inputs.github import GitHubStepTracker

    human_nodes = [{"actor": {"login": "human", "id": 424242}}]
    with patch.object(
        GitHubStepTracker,
        "_graphql",
        return_value={"repository": {"pullRequest": {"timelineItems": {"nodes": human_nodes}}}},
    ):
        tracker = GitHubStepTracker(
            owner="octocat",
            repo="sandbox",
            client=GitHubClient(
                "github_pat_testtoken", base_url="https://api.github.test"
            ),
            agent_login="coding-agent",
            agent_id=1001,
        )
        assert tracker.auto_merge_disabled_by_other(7) is True
    own_nodes = [{"actor": {"login": "coding-agent", "id": 1001}}]
    with patch.object(
        GitHubStepTracker,
        "_graphql",
        return_value={"repository": {"pullRequest": {"timelineItems": {"nodes": own_nodes}}}},
    ):
        assert tracker.auto_merge_disabled_by_other(7) is False
    with patch.object(
        GitHubStepTracker,
        "_graphql",
        return_value={"repository": {"pullRequest": {"timelineItems": {"nodes": []}}}},
    ):
        assert tracker.auto_merge_disabled_by_other(7) is False
