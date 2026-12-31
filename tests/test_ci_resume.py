"""CI Resume: offer, intake, finalisation and entry (#770, §23).

A pull-request Attempt that ends ``unfinished`` directly from a
``read-ci-status`` ``pending``/``none`` read on the Input Head its series
published offers a Resume Offer; another Worker claims it once CI on that
head settles to ``red``/``green`` or the head has a Base Conflict (ADR 0043).
Rows: CFG-48 (fixtures), CFG-49, INP-23, INP-24, INP-25, INP-26, REC-28.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import requests
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    HUMAN_ID,
    HUMAN_LOGIN,
    FakeGitLabClient,
    make_gitlab_code_host,
    seeded_gitlab_client,
)
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text
from support.workflow_config import load_config

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    claim_comment_body,
    claim_marker_for,
    sweep_and_claim,
)
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    BaseConflictState,
    CiActionsJob,
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.resume import ResumeConfig, attempt_resume_claim
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.ci_resume import (
    CiResumeRecord,
    LiveResumeClaim,
    ResumeDiagnostic,
    ResumeOriginAuthorisation,
    decide_live_ci_resume,
    parse_ci_resume_block,
    render_ci_resume_block,
    render_ci_resume_section,
)
from coding_agent.runtime.step_finalisation import render_terminal_comment

WORKFLOW = "review"
SELECTION_LABEL = "agent:review"
RESUME_LABEL = "resume:review"
SOURCE_ATTEMPT = "review#7/1"
NUMBER = 7
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
TIP = "c" * 40

EFFECTIVE: Mapping[str, object] = {
    "workflow": {
        "id": WORKFLOW,
        "input": {"label": SELECTION_LABEL},
        "ci_resume": {"label": RESUME_LABEL, "max_resumes": 2, "entry": "ci"},
    }
}
UNDECLARED: Mapping[str, object] = {
    "workflow": {"id": WORKFLOW, "input": {"label": SELECTION_LABEL}}
}


def _origin(**overrides: object) -> ResumeOriginAuthorisation:
    fields: dict[str, object] = {
        "actor": "alice",
        "actor_id": 42,
        "actor_type": "User",
        "actor_at": "2026-11-01T00:00:00Z",
    }
    fields.update(overrides)
    return ResumeOriginAuthorisation(**fields)  # type: ignore[arg-type]


def _record(**overrides: object) -> CiResumeRecord:
    fields: dict[str, object] = {
        "source_attempt": SOURCE_ATTEMPT,
        "workflow": WORKFLOW,
        "pull_request": NUMBER,
        "head_sha": HEAD,
        "resume_label": RESUME_LABEL,
        "origin": _origin(),
        "used": 0,
        "limit": 2,
        "identity_mode": "dedicated",
    }
    fields.update(overrides)
    return CiResumeRecord(**fields)  # type: ignore[arg-type]


def _terminal(attempt: str, record: CiResumeRecord | None) -> str:
    return render_terminal_comment(
        attempt_id=attempt,
        outcome="unfinished",
        marker_text=terminal_marker_text(attempt),
        ending_step="ci",
        step_result="pending",
        workflow_end="unfinished",
        handoff_section=render_ci_resume_section(record) if record else "",
    )


def _post(
    tracker: FakeStepTracker,
    attempt: str,
    record: CiResumeRecord | None,
    *,
    author_id: int | None = None,
) -> InputComment:
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=_terminal(attempt, record),
        author_login=tracker.agent_login if author_id is None else "mallory",
        author_id=tracker.agent_id if author_id is None else author_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _pull_request(*labels: str, head_sha: str = HEAD) -> TrackedInput:
    return TrackedInput(
        number=NUMBER,
        input_type="pull-request",
        title="Fix the bug",
        body="a body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=head_sha,
        head_branch="fix-branch",
        base_branch="main",
    )


def _claim_config(tracker: FakeStepTracker) -> ClaimConfig:
    return ClaimConfig(
        skip_open_agent_pr=False,
        workflow_id=WORKFLOW,
        input_type="pull-request",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=dict(EFFECTIVE),
    )


def _resume_config(
    tracker: FakeStepTracker, effective: Mapping[str, object] = EFFECTIVE
) -> ResumeConfig:
    return ResumeConfig(
        workflow_id=WORKFLOW,
        resume_label=RESUME_LABEL,
        entry="ci",
        limit=2,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=dict(effective),
    )


def _green_job(head_sha: str = HEAD) -> CiActionsJob:
    return CiActionsJob(
        job_id=1,
        run_id=11,
        workflow_name="ci",
        job_name="test",
        status="completed",
        conclusion="success",
        head_sha=head_sha,
        details_url="https://example.test/run/11",
    )


def _pending_job(head_sha: str = HEAD) -> CiActionsJob:
    return CiActionsJob(
        job_id=1,
        run_id=11,
        workflow_name="ci",
        job_name="test",
        status="in_progress",
        conclusion=None,
        head_sha=head_sha,
        details_url="https://example.test/run/11",
    )


# --- INP-23: the offer ---------------------------------------------------------


def test_pending_read_with_push_offers_the_published_head() -> None:
    offer = decide_live_ci_resume(
        workflow_id=WORKFLOW,
        pull_request=NUMBER,
        attempt=SOURCE_ATTEMPT,
        outcome="unfinished",
        ended=True,
        ending_step="ci",
        step_result="pending",
        route_end="unfinished",
        step_operation="read-ci-status",
        resume_label=RESUME_LABEL,
        deployed_limit=2,
        read_claim=lambda: LiveResumeClaim(
            selection_actor="alice", selection_actor_id=42
        ),
        push_evidence=lambda: (True, HEAD),
    )

    assert isinstance(offer, CiResumeRecord)
    assert offer.head_sha == HEAD
    assert offer.used == 0
    assert offer.limit == 2
    assert offer.origin.actor == "alice"
    assert parse_ci_resume_block(render_ci_resume_block(offer)) == offer


def test_none_read_with_push_offers_the_published_head() -> None:
    offer = decide_live_ci_resume(
        workflow_id=WORKFLOW,
        pull_request=NUMBER,
        attempt=SOURCE_ATTEMPT,
        outcome="unfinished",
        ended=True,
        ending_step="ci",
        step_result="none",
        route_end="unfinished",
        step_operation="read-ci-status",
        resume_label=RESUME_LABEL,
        deployed_limit=2,
        read_claim=lambda: LiveResumeClaim(
            selection_actor="alice", selection_actor_id=42
        ),
        push_evidence=lambda: (True, HEAD),
    )

    assert isinstance(offer, CiResumeRecord)
    assert offer.head_sha == HEAD


def test_pending_read_without_push_makes_no_offer() -> None:
    assert (
        decide_live_ci_resume(
            workflow_id=WORKFLOW,
            pull_request=NUMBER,
            attempt=SOURCE_ATTEMPT,
            outcome="unfinished",
            ended=True,
            ending_step="ci",
            step_result="pending",
            route_end="unfinished",
            step_operation="read-ci-status",
            resume_label=RESUME_LABEL,
            deployed_limit=2,
            read_claim=lambda: LiveResumeClaim(
                selection_actor="alice", selection_actor_id=42
            ),
            push_evidence=lambda: (False, None),
        )
        is None
    )


def test_unfinished_from_another_step_makes_no_offer() -> None:
    assert (
        decide_live_ci_resume(
            workflow_id=WORKFLOW,
            pull_request=NUMBER,
            attempt=SOURCE_ATTEMPT,
            outcome="unfinished",
            ended=True,
            ending_step="work",
            step_result="reviewed",
            route_end="unfinished",
            step_operation=None,
            resume_label=RESUME_LABEL,
            deployed_limit=2,
            read_claim=lambda: LiveResumeClaim(
                selection_actor="alice", selection_actor_id=42
            ),
            push_evidence=lambda: (True, HEAD),
        )
        is None
    )


def test_resume_without_human_authorisation_is_a_diagnostic() -> None:
    outcome = decide_live_ci_resume(
        workflow_id=WORKFLOW,
        pull_request=NUMBER,
        attempt=SOURCE_ATTEMPT,
        outcome="unfinished",
        ended=True,
        ending_step="ci",
        step_result="pending",
        route_end="unfinished",
        step_operation="read-ci-status",
        resume_label=RESUME_LABEL,
        deployed_limit=2,
        read_claim=lambda: LiveResumeClaim(),
        push_evidence=lambda: (True, HEAD),
    )

    assert isinstance(outcome, ResumeDiagnostic)
    assert outcome.reason == "missing-authorisation"


# --- INP-24: intake ------------------------------------------------------------


def _sweep(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    effective: Mapping[str, object] = EFFECTIVE,
) -> tuple[ConfirmedClaim | ReleasedClaim | None, list[tuple[int, str]]]:
    diagnostics: list[tuple[int, str]] = []
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        merge_base_resolver=lambda _head, _tip: TIP,
        resume=_resume_config(tracker, effective),
        resume_diagnose=lambda number, reason: diagnostics.append((number, reason)),
    )
    return claimed, diagnostics


def test_settled_green_offer_is_claimed_as_a_ci_resume(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    assert diagnostics == []
    assert claimed.pin.resume_head_sha == HEAD
    assert claimed.pin.resume_used == 1
    assert claimed.pin.resume_limit == 2
    assert claimed.pin.selection_actor == "alice"
    assert claimed.pin.selection_actor_id == 42
    assert claimed.resume_offer == _record()


def test_pending_offer_is_skipped_untouched_with_no_write(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_pending_job()]
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert claimed is None
    assert diagnostics == []
    writes = {
        "assign_input",
        "post_claim_comment",
        "post_comment",
        "add_labels",
        "remove_label",
        "unassign_input",
        "delete_comment",
    }
    assert not writes & set(tracker.call_names())


def test_selection_wins_while_an_offer_waits(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL, SELECTION_LABEL)
    tracker.labeled_events[(NUMBER, SELECTION_LABEL)] = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-11-01T00:00:00Z",
    )
    tracker.ci_jobs = [_pending_job()]
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, _ = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.resume_offer is None
    assert claimed.pin.resume_used is None


# --- INP-25: invalid signals ----------------------------------------------------


def test_moved_head_is_replaced_with_no_claim_and_no_write(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL, head_sha=OTHER_HEAD)
    tracker.ci_jobs = [_green_job(head_sha=OTHER_HEAD)]
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert claimed is None
    assert diagnostics == [(NUMBER, "resume-replaced")]


def test_undeclared_workflow_is_diagnosed_with_no_claim(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger, effective=UNDECLARED)

    assert claimed is None
    assert diagnostics == [(NUMBER, "resume-undeclared")]


def test_exhausted_series_is_diagnosed_with_no_claim(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    _post(tracker, SOURCE_ATTEMPT, _record(used=2, limit=2))
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert claimed is None
    assert diagnostics == [(NUMBER, "resume-exhausted")]


def test_human_label_without_record_is_replaced(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert claimed is None
    assert diagnostics == [(NUMBER, "resume-replaced")]


# --- REC-28: the counter --------------------------------------------------------


def test_claimed_offer_carries_used_plus_one_under_the_claimed_limit() -> None:
    offer = decide_live_ci_resume(
        workflow_id=WORKFLOW,
        pull_request=NUMBER,
        attempt="review#7/2",
        outcome="unfinished",
        ended=True,
        ending_step="ci",
        step_result="pending",
        route_end="unfinished",
        step_operation="read-ci-status",
        resume_label=RESUME_LABEL,
        deployed_limit=99,
        read_claim=lambda: LiveResumeClaim(
            selection_actor="alice",
            selection_actor_id=42,
            resume_head_sha=HEAD,
            resume_used=1,
            resume_limit=2,
        ),
        push_evidence=lambda: (False, None),
    )

    assert isinstance(offer, CiResumeRecord)
    assert (offer.used, offer.limit) == (1, 2)


def test_exhausted_series_makes_no_offer_but_a_diagnostic() -> None:
    outcome = decide_live_ci_resume(
        workflow_id=WORKFLOW,
        pull_request=NUMBER,
        attempt="review#7/3",
        outcome="unfinished",
        ended=True,
        ending_step="ci",
        step_result="pending",
        route_end="unfinished",
        step_operation="read-ci-status",
        resume_label=RESUME_LABEL,
        deployed_limit=99,
        read_claim=lambda: LiveResumeClaim(
            selection_actor="alice",
            selection_actor_id=42,
            resume_head_sha=HEAD,
            resume_used=2,
            resume_limit=2,
        ),
        push_evidence=lambda: (True, HEAD),
    )

    assert isinstance(outcome, ResumeDiagnostic)
    assert outcome.reason == "resume-exhausted"


# --- CFG-48: a valid opt-in loads -------------------------------------------------


def test_valid_ci_resume_opt_in_loads(tmp_path: Path) -> None:
    text = (
        "version: 4\n"
        "target: {kind: github, repository: OWNER/REPO, base-branch: main, token-env: GITHUB_TOKEN}\n"
        "models:\n"
        "  sonnet: {provider: anthropic, model: claude-sonnet-5, endpoint: messages, effort: medium, api-key-env: ANTHROPIC_API_KEY,\n"
        "           prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2, cache-write: 2.5}, context-window-tokens: 1000000,\n"
        "           context-threshold-tokens: 80000, output-cap-tokens: 32000}\n"
        "workflows:\n"
        "  review:\n"
        "    model: sonnet\n"
        "    input: {type: pull-request, label: agent:review}\n"
        "    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}\n"
        "    outcomes: {unfinished: {labels: [ready-for-human]}, completed: {labels: []}, failed: {labels: [ready-for-human]}}\n"
        "    ci-resume: {max-resumes: 2, label: resume:review, entry: ci}\n"
        "    start: ci\n"
        "    defaults:\n"
        "      max-executions: 1\n"
        "      routes: {error: {end: failed}, limit-exceeded: {end: failed}}\n"
        "    steps:\n"
        "      ci:\n"
        "        operation: read-ci-status\n"
        "        routes: {red: {end: failed}, green: {end: completed}, pending: {end: unfinished}, none: {end: unfinished}}\n"
    )
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    config, faults = load_config(path)

    assert faults == []
    assert config is not None
    assert config.workflows["review"].ci_resume is not None
    assert config.workflows["review"].ci_resume.label == RESUME_LABEL
    assert config.workflows["review"].ci_resume.max_resumes == 2
    assert config.workflows["review"].ci_resume.entry == "ci"


def test_ci_resume_entry_may_be_a_read_base_conflict_step(tmp_path: Path) -> None:
    text = (
        "version: 4\n"
        "target: {kind: github, repository: OWNER/REPO, base-branch: main, token-env: GITHUB_TOKEN}\n"
        "models:\n"
        "  sonnet: {provider: anthropic, model: claude-sonnet-5, endpoint: messages, effort: medium, api-key-env: ANTHROPIC_API_KEY,\n"
        "           prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2, cache-write: 0.5}, context-window-tokens: 1000000,\n"
        "           context-threshold-tokens: 80000, output-cap-tokens: 32000}\n"
        "workflows:\n"
        "  review:\n"
        "    model: sonnet\n"
        "    input: {type: pull-request, label: agent:review}\n"
        "    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}\n"
        "    outcomes: {unfinished: {labels: [ready-for-human]}, completed: {labels: []}, failed: {labels: [ready-for-human]}}\n"
        "    ci-resume: {max-resumes: 2, label: resume:review, entry: sync}\n"
        "    start: sync\n"
        "    defaults:\n"
        "      max-executions: 1\n"
        "      routes: {error: {end: failed}, limit-exceeded: {end: failed}}\n"
        "    steps:\n"
        "      sync:\n"
        "        operation: read-base-conflict\n"
        "        routes: {conflicting: ci, clear: ci, unknown: ci}\n"
        "      ci:\n"
        "        operation: read-ci-status\n"
        "        routes: {red: {end: failed}, green: work, pending: {end: unfinished}, none: {end: unfinished}}\n"
        "      work:\n"
        "        operation: check-readiness\n"
        "        routes: {ready: {end: completed}, not-ready: {end: blocked}}\n"
    )
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    config, faults = load_config(path)

    assert faults == []
    assert config is not None
    assert config.workflows["review"].ci_resume is not None
    assert config.workflows["review"].ci_resume.entry == "sync"


# --- INP-23/REC-28: finalisation -------------------------------------------------


def test_resume_offer_replaces_the_configured_unfinished_labels(tmp_path: Path) -> None:
    from support.effective_config import full_effective_configuration

    from coding_agent.runtime.step_finalisation import (
        FinalisationTarget,
        WorkflowEnded,
        _replay_resume_label,
        _resolve_terminal_labels,
        finish_attempt,
    )
    from coding_agent.workflow.schema import (
        AttemptCeiling,
        CiResumeConfig,
        InputDecl,
        RouteTarget,
        Workflow,
        WorkflowStep,
    )

    workflow = Workflow(
        id=WORKFLOW,
        model="sonnet",
        input=InputDecl(type="pull-request", label=SELECTION_LABEL),
        ceiling=AttemptCeiling(cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5),
        start="ci",
        defaults_routes={"error": RouteTarget(end="failed"), "limit-exceeded": RouteTarget(end="unfinished")},
        steps={
            "ci": WorkflowStep(
                id="ci",
                operation="read-ci-status",
                max_executions=1,
                routes={
                    "red": RouteTarget(end="failed"),
                    "green": RouteTarget(end="completed"),
                    "pending": RouteTarget(end="unfinished"),
                    "none": RouteTarget(end="unfinished"),
                },
            ),
        },
        outcomes={"unfinished": ("ready-for-human",)},
        ci_resume=CiResumeConfig(max_resumes=2, label=RESUME_LABEL, entry="ci"),
    )
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(SELECTION_LABEL)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(SOURCE_ATTEMPT, effective_configuration=full_effective_configuration(workflow))
        finalised = finish_attempt(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            attempt_id=SOURCE_ATTEMPT,
            target=FinalisationTarget(number=NUMBER, input_type="pull-request", selection_label=SELECTION_LABEL),
            decision=WorkflowEnded(
                category="unfinished",
                reason="ci pending",
                ending_step="ci",
                step_result="pending",
                workflow_end="unfinished",
            ),
            end_labels_for={"unfinished": ("ready-for-human",)},
            resume=_record(),
        )
    finally:
        ledger.close()

    assert finalised.outcome == "unfinished"
    assert RESUME_LABEL in tracker.inputs[NUMBER].labels
    assert "ready-for-human" not in tracker.inputs[NUMBER].labels
    terminal = [comment.body for comment in tracker.comments if "kind=terminal" in comment.body]
    assert len(terminal) == 1
    assert "ci-resume-record v1" in terminal[0]
    assert _replay_resume_label(terminal[0]) == RESUME_LABEL
    _, end_labels, _ = _resolve_terminal_labels(
        None, "unfinished", _terminal(SOURCE_ATTEMPT, _record()), SELECTION_LABEL, {"unfinished": ("ready-for-human",)}
    )
    assert end_labels == (RESUME_LABEL,)


def test_exhausted_record_keeps_the_configured_labels() -> None:
    from coding_agent.runtime.step_finalisation import _resolve_terminal_labels

    _, end_labels, _ = _resolve_terminal_labels(
        None,
        "unfinished",
        _terminal(SOURCE_ATTEMPT, _record(used=2, limit=2)),
        SELECTION_LABEL,
        {"unfinished": ("ready-for-human",)},
    )

    assert end_labels == ("ready-for-human",)


def test_resume_consumed_removes_the_own_resume_label() -> None:
    from coding_agent.runtime.step_finalisation import _resume_consumed

    assert _resume_consumed({"workflow": {"ci_resume": {"label": RESUME_LABEL, "max_resumes": 2, "entry": "ci"}}}) == (
        RESUME_LABEL,
    )
    assert _resume_consumed(None) == ()
    assert _resume_consumed({"workflow": {}}) == ()


# --- INP-24: a CI Resume enters at ci-resume.entry --------------------------------


def test_run_workflow_with_start_step_enters_at_entry(tmp_path: Path) -> None:
    from support.scripted_executor import ScriptedStepExecutor

    from coding_agent.runtime.graph.workflow_graph import run_workflow
    from coding_agent.workflow.schema import (
        Agent,
        AttemptCeiling,
        InputDecl,
        RouteTarget,
        Workflow,
        WorkflowStep,
    )

    def agent_step(step_id: str, routes: dict[str, RouteTarget]) -> WorkflowStep:
        return WorkflowStep(id=step_id, agent=Agent(results={"done": {}}), max_executions=1, routes=routes)

    workflow = Workflow(
        id="w",
        model="sonnet",
        input=InputDecl(type="pull-request", label="agent:test"),
        ceiling=AttemptCeiling(cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5),
        start="work",
        defaults_routes={"error": RouteTarget(end="failed"), "limit-exceeded": RouteTarget(end="unfinished")},
        steps={
            "work": agent_step("work", {"done": RouteTarget(end="completed")}),
            "ci": WorkflowStep(
                id="ci",
                operation="read-ci-status",
                max_executions=1,
                routes={
                    "red": RouteTarget(end="failed"),
                    "green": RouteTarget(step="work"),
                    "pending": RouteTarget(end="unfinished"),
                    "none": RouteTarget(end="unfinished"),
                },
            ),
        },
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        result = run_workflow(
            workflow=workflow,
            attempt_id="w#7/2",
            ledger=ledger,
            step_executor=ScriptedStepExecutor({"ci": ["green"], "work": ["done"]}),
            start_step="ci",
        )
        executions = [(record.step_id, record.seq, record.result) for record in ledger.list_step_executions("w#7/2")]
    finally:
        ledger.close()

    assert result.outcome == "completed"
    assert result.ending_step == "work"
    assert executions == [("ci", 1, "green"), ("work", 1, "done")]


def test_build_graph_refuses_an_unknown_start_step() -> None:
    import pytest

    from coding_agent.runtime.graph.workflow_graph import build_workflow_graph
    from coding_agent.workflow.schema import (
        Agent,
        AttemptCeiling,
        InputDecl,
        RouteTarget,
        Workflow,
        WorkflowStep,
    )

    workflow = Workflow(
        id="w",
        model="sonnet",
        input=InputDecl(type="pull-request", label="agent:test"),
        ceiling=AttemptCeiling(cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5),
        start="work",
        defaults_routes={},
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )

    with pytest.raises(ValueError, match="unknown start"):
        build_workflow_graph(workflow, start_step="nope")


# --- ADR 0043: a Base Conflict settles a waiting offer ---------------------------


def _conflict(
    head_sha: str = HEAD, state: str = "dirty", mergeable: bool | None = False
) -> BaseConflictState:
    return BaseConflictState(
        mergeable=mergeable, mergeable_state=state, head_sha=head_sha, base_sha=TIP
    )


def test_conflicting_head_with_unsettled_ci_is_claimed_with_base_conflict_reason(
    tmp_path: Path,
) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_pending_job()]
    tracker.base_conflicts[NUMBER] = _conflict()
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    assert diagnostics == []
    assert claimed.pin.resume_reason == "base-conflict"


def test_settled_green_claim_carries_ci_settled_reason(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    assert diagnostics == []
    assert claimed.pin.resume_reason == "ci-settled"


def test_base_conflict_reason_wins_when_ci_also_settled(tmp_path: Path) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    tracker.base_conflicts[NUMBER] = _conflict()
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    assert diagnostics == []
    assert claimed.pin.resume_reason == "base-conflict"


def test_unknown_mergeability_with_pending_ci_is_skipped_untouched(
    tmp_path: Path,
) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_pending_job()]
    tracker.base_conflicts[NUMBER] = _conflict(state="unknown", mergeable=None)
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert claimed is None
    assert diagnostics == []
    writes = {
        "assign_input",
        "post_claim_comment",
        "post_comment",
        "add_labels",
        "remove_label",
        "unassign_input",
        "delete_comment",
    }
    assert not writes & set(tracker.call_names())


def test_unavailable_base_conflict_with_pending_ci_is_skipped_untouched(
    tmp_path: Path,
) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_pending_job()]
    tracker.fail_on = "fetch_base_conflict"
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, diagnostics = _sweep(tracker, ledger)

    assert claimed is None
    assert diagnostics == []
    writes = {
        "assign_input",
        "post_claim_comment",
        "post_comment",
        "add_labels",
        "remove_label",
        "unassign_input",
        "delete_comment",
    }
    assert not writes & set(tracker.call_names())


def test_claimed_resume_reason_survives_the_ledger_round_trip(
    tmp_path: Path,
) -> None:
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_pending_job()]
    tracker.base_conflicts[NUMBER] = _conflict()
    _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed, _ = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    stored = ledger.get_attempt_pin(claimed.attempt_id)
    assert stored is not None
    assert stored.resume_reason == "base-conflict"


# --- GitLab-only merge requests through the real adapter (#948) ----------------
#
# The same shared lane, driven through ``GitLabCodeHost.pull_requests``
# over ``FakeGitLabClient``: the seeded MR 31 carries the offer, the
# pipelines/jobs endpoints answer CI for the exact recorded head, and
# ``detailed_merge_status`` answers the Base Conflict read.

GL_NUMBER = 31
GL_SOURCE_ATTEMPT = "review#31/1"
GL_EFFECTIVE: Mapping[str, object] = {
    "workflow": {
        "id": WORKFLOW,
        "input": {"label": SELECTION_LABEL},
        "ci_resume": {"label": RESUME_LABEL, "max_resumes": 2, "entry": "ci"},
    }
}
GL_CONFLICT_EFFECTIVE: Mapping[str, object] = {
    "workflow": {
        "id": WORKFLOW,
        "input": {"label": SELECTION_LABEL},
        "ci_resume": {
            "label": RESUME_LABEL,
            "max_resumes": 2,
            "entry": "conflict",
        },
    }
}


def _gitlab_record(**overrides: object) -> CiResumeRecord:
    fields: dict[str, object] = {
        "source_attempt": GL_SOURCE_ATTEMPT,
        "pull_request": GL_NUMBER,
    }
    fields.update(overrides)
    return _record(**fields)


def _gitlab_world(
    *, mr_blocks_enabled: bool = True
) -> tuple[FakeGitLabClient, Any]:
    """The seeded project with MR 31 offering a resume on ``HEAD``."""
    client = seeded_gitlab_client()
    client.mr_blocks_enabled = mr_blocks_enabled
    mr = client.merge_requests[GL_NUMBER]
    mr["sha"] = HEAD
    mr["labels"] = [RESUME_LABEL]
    mr["assignees"] = []
    mr["detailed_merge_status"] = "mergeable"
    client.branches = {"main": TIP}
    client.mr_notes[GL_NUMBER] = []
    host = make_gitlab_code_host(client)
    return client, host


def _gitlab_ci(client: FakeGitLabClient, job_status: str, *, sha: str = HEAD) -> None:
    """One pipeline on ``sha`` whose single job reads ``job_status``."""
    client.pipelines = [
        {"id": 11, "sha": sha, "source": "push", "status": "running"}
    ]
    client.pipeline_jobs = {
        11: [
            {
                "id": 1,
                "name": "test",
                "status": job_status,
                "allow_failure": False,
                "web_url": "https://gitlab.example.test/jobs/1",
                "pipeline": {"id": 11},
            }
        ]
    }
    client.calls.clear()


def _gitlab_post_offer(
    client: FakeGitLabClient,
    record: CiResumeRecord,
    *,
    author_id: int = AGENT_ID,
) -> None:
    """Seed the trusted (or spoofed) terminal offer note on the MR."""
    client.mr_notes[GL_NUMBER] = [
        {
            "id": 910,
            "body": _terminal(record.source_attempt, record),
            "author": {
                "id": author_id,
                "username": AGENT_LOGIN if author_id == AGENT_ID else HUMAN_LOGIN,
            },
            "system": False,
            "created_at": "2026-11-02T00:00:00Z",
            "updated_at": "2026-11-02T00:00:00Z",
        }
    ]


def _gitlab_configs(
    effective: Mapping[str, object] = GL_EFFECTIVE, *, entry: str = "ci"
) -> tuple[ClaimConfig, ResumeConfig]:
    claim_config = ClaimConfig(
        skip_open_agent_pr=False,
        workflow_id=WORKFLOW,
        input_type="pull-request",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        effective_configuration=dict(effective),
    )
    resume_config = ResumeConfig(
        workflow_id=WORKFLOW,
        resume_label=RESUME_LABEL,
        entry=entry,
        limit=2,
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        base_branch="main",
        effective_configuration=dict(effective),
    )
    return claim_config, resume_config


def _gitlab_sweep(
    client: FakeGitLabClient,
    host: Any,
    ledger: RunLedger,
    *,
    effective: Mapping[str, object] = GL_EFFECTIVE,
    entry: str = "ci",
) -> tuple[Any, list[tuple[int, str]]]:
    claim_config, resume_config = _gitlab_configs(effective, entry=entry)
    diagnostics: list[tuple[int, str]] = []
    claimed = sweep_and_claim(
        host.pull_requests,
        host,
        ledger,
        claim_config,
        merge_base_resolver=lambda _head, _tip: TIP,
        resume=resume_config,
        resume_diagnose=lambda number, reason: diagnostics.append((number, reason)),
    )
    _ = client
    return claimed, diagnostics


def _gitlab_writes(client: FakeGitLabClient) -> list[str]:
    return [
        call
        for call in client.calls
        if call.startswith(("POST ", "PUT ", "DELETE "))
    ]


@pytest.mark.parametrize(
    ("job_status", "detail"),
    [("success", "green"), ("failed", "red")],
)
def test_gitlab_settled_ci_claims_with_ci_settled_reason(
    tmp_path: Path, job_status: str, detail: str
) -> None:
    """#948: red and green on the recorded head claim as ``ci-settled``."""
    _ = detail
    client, host = _gitlab_world()
    _gitlab_ci(client, job_status)
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, diagnostics = _gitlab_sweep(client, host, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
        assert claimed.pin.resume_reason == "ci-settled"
        assert claimed.pin.resume_head_sha == HEAD
        assert claimed.pin.resume_used == 1
        assert claimed.pin.base_revision == TIP
        assert claimed.resume_offer == _gitlab_record()
        # The claim note lands on the MR and the MR is assigned to the agent.
        assert len(client.mr_notes[GL_NUMBER]) == 2
        assert client.merge_requests[GL_NUMBER]["assignees"]
    finally:
        ledger.close()


def test_gitlab_resume_without_blocks_endpoint_claims_ci_settled(
    tmp_path: Path,
) -> None:
    """#965: a CE-shaped missing /blocks endpoint does not stop CI Resume."""
    client, host = _gitlab_world(mr_blocks_enabled=False)
    _gitlab_ci(client, "success")
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, diagnostics = _gitlab_sweep(client, host, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
        assert claimed.pin.resume_reason == "ci-settled"
        assert client.merge_requests[GL_NUMBER]["assignees"]
    finally:
        ledger.close()


@pytest.mark.parametrize("job_status", ["running", "success"])
def test_gitlab_base_conflict_claims_and_wins_over_settled_ci(
    tmp_path: Path, job_status: str
) -> None:
    """#948: a confirmed conflict claims ``base-conflict``, even over green."""
    client, host = _gitlab_world()
    _gitlab_ci(client, job_status)
    client.merge_requests[GL_NUMBER]["detailed_merge_status"] = "conflict"
    client.merge_requests[GL_NUMBER]["has_conflicts"] = True
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, diagnostics = _gitlab_sweep(client, host, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
        assert claimed.pin.resume_reason == "base-conflict"
    finally:
        ledger.close()


def test_gitlab_read_base_conflict_entry_claims(tmp_path: Path) -> None:
    """#948: a ``read-base-conflict`` ci-resume entry claims the same way."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "success")
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, diagnostics = _gitlab_sweep(
            client, host, ledger, effective=GL_CONFLICT_EFFECTIVE, entry="conflict"
        )
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
        assert claimed.pin.resume_reason == "ci-settled"
    finally:
        ledger.close()


def test_gitlab_pending_ci_with_unknown_conflict_waits_untouched(
    tmp_path: Path,
) -> None:
    """#948: pending CI plus an unknown conflict leaves the offer waiting."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "running")
    client.merge_requests[GL_NUMBER]["detailed_merge_status"] = "checking"
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, _diagnostics = _gitlab_sweep(client, host, ledger)
        assert claimed is None
        assert _gitlab_writes(client) == []
        assert len(client.mr_notes[GL_NUMBER]) == 1
    finally:
        ledger.close()


def test_gitlab_pending_ci_with_unfinished_conflict_check_waits_untouched(
    tmp_path: Path,
) -> None:
    """#988: ``conflict`` with ``has_conflicts`` false is ``unknown``, not a claim."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "running")
    client.merge_requests[GL_NUMBER]["detailed_merge_status"] = "conflict"
    client.merge_requests[GL_NUMBER]["has_conflicts"] = False
    client.merge_requests[GL_NUMBER]["merge_status"] = "cannot_be_merged_recheck"
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, _diagnostics = _gitlab_sweep(client, host, ledger)
        assert claimed is None
        assert _gitlab_writes(client) == []
        assert len(client.mr_notes[GL_NUMBER]) == 1
    finally:
        ledger.close()


def test_gitlab_settled_ci_claims_despite_unfinished_conflict_check(
    tmp_path: Path,
) -> None:
    """#988: settled CI still claims ``ci-settled`` when the conflict read is ``unknown``."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "success")
    client.merge_requests[GL_NUMBER]["detailed_merge_status"] = "conflict"
    client.merge_requests[GL_NUMBER]["has_conflicts"] = False
    client.merge_requests[GL_NUMBER]["merge_status"] = "cannot_be_merged_recheck"
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, diagnostics = _gitlab_sweep(client, host, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
        assert claimed.pin.resume_reason == "ci-settled"
        assert claimed.pin.resume_used == 1
    finally:
        ledger.close()


@pytest.mark.parametrize("mode", ["forced", "malformed", "timeout"])
def test_gitlab_failed_ci_reads_fail_closed(tmp_path: Path, mode: str) -> None:
    """#948: a failed, malformed or timed-out CI read claims nothing."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "success")
    _gitlab_post_offer(client, _gitlab_record())
    if mode == "forced":
        client.forced[("GET", "/projects/77/pipelines")] = (503, {})
    elif mode == "malformed":
        client.malformed_prefixes.add("/projects/77/pipelines")
    else:
        original = client.request

        def timing_out(method: str, path: str, **kwargs: Any) -> Any:
            if "/pipelines" in path:
                raise requests.Timeout("timed out")
            return original(method, path, **kwargs)

        client.request = timing_out  # type: ignore[method-assign]
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, _diagnostics = _gitlab_sweep(client, host, ledger)
        assert claimed is None
        assert len(client.mr_notes[GL_NUMBER]) == 1
        assert RESUME_LABEL in client.merge_requests[GL_NUMBER]["labels"]
    finally:
        ledger.close()


def test_gitlab_changed_head_is_replaced_with_no_claim(tmp_path: Path) -> None:
    """#948: someone else's new push replaces the offer; nothing claims."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "success", sha=OTHER_HEAD)
    _gitlab_post_offer(client, _gitlab_record())
    client.merge_requests[GL_NUMBER]["sha"] = OTHER_HEAD
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, _diagnostics = _gitlab_sweep(client, host, ledger)
        assert claimed is None
        assert len(client.mr_notes[GL_NUMBER]) == 1
    finally:
        ledger.close()


@pytest.mark.parametrize(
    "case",
    [
        "missing-resume-label",
        "spoofed-note",
        "mismatched-record",
        "already-claimed",
        "exhausted",
    ],
)
def test_gitlab_ineligible_offers_start_no_attempt(
    tmp_path: Path, case: str
) -> None:
    """#948: missing label, spoof, claimed MR and exhaustion never claim."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "success")
    record = _gitlab_record()
    if case == "missing-resume-label":
        client.merge_requests[GL_NUMBER]["labels"] = [SELECTION_LABEL]
    elif case == "spoofed-note":
        _gitlab_post_offer(client, record, author_id=HUMAN_ID)
    elif case == "mismatched-record":
        _gitlab_post_offer(client, _gitlab_record(head_sha=OTHER_HEAD))
    elif case == "already-claimed":
        client.merge_requests[GL_NUMBER]["assignees"] = [
            {"id": AGENT_ID, "username": AGENT_LOGIN}
        ]
    else:
        record = _gitlab_record(used=2, limit=2)
    if case not in ("spoofed-note", "mismatched-record"):
        _gitlab_post_offer(client, record)
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, _diagnostics = _gitlab_sweep(client, host, ledger)
        assert claimed is None, case
        assert len(client.mr_notes[GL_NUMBER]) == 1, case
    finally:
        ledger.close()


def test_gitlab_concurrent_settle_and_conflict_claim_exactly_once(
    tmp_path: Path,
) -> None:
    """#948: settle + conflict in one sweep consume exactly one resume."""
    client, host = _gitlab_world()
    _gitlab_ci(client, "success")
    client.merge_requests[GL_NUMBER]["detailed_merge_status"] = "conflict"
    client.merge_requests[GL_NUMBER]["has_conflicts"] = True
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed, diagnostics = _gitlab_sweep(client, host, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
        assert claimed.pin.resume_reason == "base-conflict"
        assert claimed.pin.resume_used == 1
        again, _ = _gitlab_sweep(client, host, ledger)
        assert again is None
        # Offer note plus exactly one Claim note on the MR.
        assert len(client.mr_notes[GL_NUMBER]) == 2
    finally:
        ledger.close()


def test_gitlab_resume_queue_lists_the_mr_the_sweep_claims(tmp_path: Path) -> None:
    """#948: the ci-resume queue lane sees the MR the sweep then claims."""
    from coding_agent.inputs.queue import (
        RESUME_LANE,
        iter_resume_eligible,
        list_eligible_inputs,
    )

    client, host = _gitlab_world()
    _gitlab_ci(client, "success")
    _gitlab_post_offer(client, _gitlab_record())
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claim_config, resume_config = _gitlab_configs()
        eligible = iter_resume_eligible(
            host.pull_requests,
            host,
            ledger,
            claim_config,
            resume_config,
            identity_mode="dedicated",
        )
        assert [(c.number, r) for c, r, _comment in eligible] == [
            (GL_NUMBER, _gitlab_record())
        ]
        enumeration = list_eligible_inputs(
            host.pull_requests,
            host,
            ledger,
            claim_config,
            resume=resume_config,
            identity_mode="dedicated",
        )
        assert [(entry.number, entry.lane) for entry in enumeration.entries] == [
            (GL_NUMBER, RESUME_LANE)
        ]
        claimed, diagnostics = _gitlab_sweep(client, host, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert diagnostics == []
    finally:
        ledger.close()


# --- Claim race (#1005): a later contender must not release the winner ---


def _seed_resume_contender(
    tracker: FakeStepTracker, attempt: str, token: str
) -> InputComment:
    body = claim_comment_body(
        attempt,
        f"contender-{token}",
        tracker.format_marker(claim_marker_for(attempt)),
        claim_token=token,
    )
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
        marker_present=True,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    tracker.comments_by_input.setdefault((NUMBER, "pull-request"), []).append(comment)
    return comment


def _install_later_resume_contender(
    tracker: FakeStepTracker,
) -> list[InputComment]:
    planted: list[InputComment] = []
    real_post = tracker.post_claim_comment

    def _post_then_plant(
        number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        posted = real_post(number, input_type, body, marker)
        planted.append(
            _seed_resume_contender(tracker, marker.attempt, "latercontender")
        )
        return posted

    tracker.post_claim_comment = _post_then_plant  # type: ignore[method-assign]
    return planted


def _resume_claim_comment_ids(tracker: FakeStepTracker) -> list[int]:
    return [
        comment.comment_id
        for comment in tracker.comments
        if "kind=claim" in comment.body
    ]


def _attempt_resume(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    source: InputComment,
    listed: TrackedInput,
    *,
    require_all: tuple[str, ...] = (),
) -> ConfirmedClaim | ReleasedClaim | None:
    claim_config = ClaimConfig(
        skip_open_agent_pr=False,
        workflow_id=WORKFLOW,
        input_type="pull-request",
        selection_label=SELECTION_LABEL,
        require_all=require_all,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=dict(EFFECTIVE),
    )
    return attempt_resume_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        _resume_config(tracker),
        listed,
        identity_mode="dedicated",
        record=_record(),
        source_comment=source,
        merge_base_resolver=lambda _head, _tip: TIP,
    )


def test_resume_winner_keeps_claim_despite_later_contender(
    tmp_path: Path,
) -> None:
    """#1005: the lowest Resume Claim Comment wins over a later contender."""
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    source = _post(tracker, SOURCE_ATTEMPT, _record())
    planted = _install_later_resume_contender(tracker)
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = _attempt_resume(
        tracker, ledger, source, _pull_request(RESUME_LABEL)
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert tracker.inputs[NUMBER].assignees == (tracker.agent_login,)
    assert planted[0].comment_id in _resume_claim_comment_ids(tracker)
    assert len(_resume_claim_comment_ids(tracker)) == 2
    ledger.close()


def test_resume_later_guard_releases_winner_despite_later_contender(
    tmp_path: Path,
) -> None:
    """#1005: a lost required label releases with ``require-all``, not ``claim``."""
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    source = _post(tracker, SOURCE_ATTEMPT, _record())
    planted = _install_later_resume_contender(tracker)
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = _attempt_resume(
        tracker,
        ledger,
        source,
        _pull_request(RESUME_LABEL, "must-have"),
        require_all=("must-have",),
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "require-all"
    assert _resume_claim_comment_ids(tracker) == [planted[0].comment_id]
    assert tracker.inputs[NUMBER].assignees == (tracker.agent_login,)
    ledger.close()


def test_resume_earlier_contender_wins_and_own_claim_releases(
    tmp_path: Path,
) -> None:
    """#1005: a lower-id Resume contender wins; only the loser's is deleted."""
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    winner = _seed_resume_contender(tracker, f"{WORKFLOW}#{NUMBER}/99", "earlier")
    source = _post(tracker, SOURCE_ATTEMPT, _record())
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = _attempt_resume(
        tracker, ledger, source, _pull_request(RESUME_LABEL)
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "claim-lost"
    assert _resume_claim_comment_ids(tracker) == [winner.comment_id]
    assert tracker.inputs[NUMBER].assignees == (tracker.agent_login,)
    ledger.close()


def test_resume_intake_skips_input_with_claim_in_force(tmp_path: Path) -> None:
    """#1005: Resume intake still skips another Worker's Claim in force."""
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[NUMBER] = _pull_request(RESUME_LABEL)
    tracker.ci_jobs = [_green_job()]
    _post(tracker, SOURCE_ATTEMPT, _record())
    _seed_resume_contender(tracker, f"{WORKFLOW}#{NUMBER}/99", "intake")
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed, _diagnostics = _sweep(tracker, ledger)
    assert claimed is None
    assert "assign_input" not in tracker.call_names()
    assert "post_claim_comment" not in tracker.call_names()
    assert tracker.inputs[NUMBER].assignees == ()
    ledger.close()
