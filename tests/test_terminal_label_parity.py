"""Live finalisation and recovery resolve the same terminal labels.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §8 (a valid
non-exhausted Round Handoff offer replaces the configured ``unfinished``
labels with its Pickup Label), §15/§16 (recovery finishes the recorded
outcome, never re-decides it) and §22 (a recorded Relay appends the
receiver's Relay Label). Both paths resolve through the single
``_resolve_terminal_labels`` from the recorded row — the authoritative
outcome, the stored comment body and the pinned Effective Configuration —
so the labels never depend on whether the Worker restarted or on the
currently loaded Workflow file.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text

from coding_agent.inputs.port import TrackedInput
from coding_agent.ledger.store import AttemptPin, OutcomeRecord, RunLedger
from coding_agent.runtime.relay import parse_relay_block
from coding_agent.runtime.round_handoff import (
    HandoffDiagnostic,
    RoundHandoffOffer,
    render_handoff_block,
)
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    _resolve_terminal_labels,
    finish_attempt,
    render_terminal_comment,
    terminal_writes_for_outcome,
)
from coding_agent.workflow.schema import (
    AttemptCeiling,
    InputDecl,
    RoundHandoffAnnotation,
    RoundHandoffConfig,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

PINNED_LABEL = "agent:implement"
PICKUP_LABEL = "round-finished"
CONFIGURED_UNFINISHED = ("stale-unfinished",)
WORK = "a" * 40
BASE = "b" * 40


def _handoff_workflow() -> Workflow:
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label=PINNED_LABEL),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="publish",
        defaults_routes={"error": RouteTarget(end="failed")},
        steps={
            "publish": WorkflowStep(
                id="publish",
                agent=None,
                operation="commit-and-push",
                max_executions=1,
                routes={
                    "pushed": RouteTarget(
                        end="unfinished",
                        round_handoff=RoundHandoffAnnotation(kind="hard"),
                    )
                },
            ),
        },
        outcomes={"unfinished": CONFIGURED_UNFINISHED},
        round_handoff=RoundHandoffConfig(max_automatic_pickups=2),
    )


def _offer(attempt: str, number: int, **overrides: object) -> RoundHandoffOffer:
    fields: dict[str, object] = {
        "workflow_id": "implement",
        "issue": number,
        "attempt": attempt,
        "work_commit": WORK,
        "ref": "agent/implement-7-1-work",
        "base_revision": BASE,
        "note_kind": "hard",
        "note": "did the thing",
        "pickup_label": PICKUP_LABEL,
        "used": 0,
        "limit": 2,
    }
    fields.update(overrides)
    return RoundHandoffOffer(**fields)  # type: ignore[arg-type]


def _unfinished_decision() -> WorkflowEnded:
    return WorkflowEnded(
        category="unfinished",
        reason="ended at end unfinished after result pushed of step publish",
        ending_step="publish",
        step_result="pushed",
        workflow_end="unfinished",
    )


def _completed_decision() -> WorkflowEnded:
    return WorkflowEnded(
        category="completed",
        reason="ended at end completed after result done of step work",
        ending_step="work",
        step_result="done",
        workflow_end="completed",
    )


def _issue(
    number: int,
    *,
    labels: tuple[str, ...] = (PINNED_LABEL,),
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=labels,
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _live_labels(
    ledger: RunLedger,
    attempt: str,
    number: int,
    *,
    handoff: RoundHandoffOffer | HandoffDiagnostic | None,
    decision: WorkflowEnded | None = None,
    end_labels_for: dict[str, tuple[str, ...]] | None = None,
) -> tuple[tuple[str, ...], OutcomeRecord]:
    ledger.open_attempt(
        attempt, effective_configuration=full_effective_configuration(_handoff_workflow())
    )
    tracker = FakeStepTracker()
    tracker.inputs[number] = _issue(number)
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt,
        target=FinalisationTarget(
            number=number, input_type="issue", selection_label=PINNED_LABEL
        ),
        decision=decision or _unfinished_decision(),
        end_labels_for=(
            end_labels_for
            if end_labels_for is not None
            else {"unfinished": CONFIGURED_UNFINISHED}
        ),
        handoff=handoff,
    )
    stored = ledger.get_outcome(attempt)
    assert stored is not None
    return tracker.inputs[number].labels, stored


def _replay_labels(
    ledger: RunLedger,
    attempt: str,
    number: int,
    stored_comment: str,
    outcome: str,
    *,
    end_labels_for: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Replay ``stored_comment`` through the recovery branch on a fresh issue."""
    ledger.open_attempt(
        attempt, effective_configuration=full_effective_configuration(_handoff_workflow())
    )
    ledger.record_terminal_outcome(
        attempt,
        outcome=outcome,
        reason="recorded",
        terminal_comment_body=stored_comment,
        writes=list(terminal_writes_for_outcome()),
    )
    tracker = FakeStepTracker()
    tracker.inputs[number] = _issue(number)
    finalised = finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt,
        target=FinalisationTarget(
            number=number, input_type="issue", selection_label="agent:changed"
        ),
        decision=_unfinished_decision(),
        end_labels_for=(
            end_labels_for
            if end_labels_for is not None
            else {"unfinished": ("evil-label",)}
        ),
        handoff=None,
    )
    assert finalised.outcome == outcome
    return tracker.inputs[number].labels


def test_live_and_replay_agree_on_valid_pickup(ledger: RunLedger) -> None:
    """A valid offer replaces configured labels in both paths, config ignored."""
    live_labels, stored = _live_labels(
        ledger, "implement#7/1", 7, handoff=_offer("implement#7/1", 7)
    )
    assert PICKUP_LABEL in live_labels
    assert "stale-unfinished" not in live_labels

    replayed = _replay_labels(
        ledger, "implement#8/1", 8, stored.terminal_comment_body, "unfinished"
    )
    assert tuple(replayed) == tuple(live_labels)


def test_live_and_replay_keep_configured_labels_for_exhausted(
    ledger: RunLedger,
) -> None:
    """An exhausted offer keeps the configured labels in both paths."""
    live_labels, stored = _live_labels(
        ledger,
        "implement#7/1",
        7,
        handoff=_offer(
            "implement#7/1",
            7,
            used=2,
            exhausted=True,
            exhaustion_reason="pickup-limit-reached",
        ),
    )
    assert PICKUP_LABEL not in live_labels
    assert "stale-unfinished" in live_labels

    replayed = _replay_labels(
        ledger, "implement#8/1", 8, stored.terminal_comment_body, "unfinished"
    )
    assert tuple(replayed) == tuple(live_labels)


def test_live_and_replay_keep_configured_labels_for_diagnostic(
    ledger: RunLedger,
) -> None:
    """A diagnostic keeps the configured labels in both paths."""
    live_labels, stored = _live_labels(
        ledger,
        "implement#7/1",
        7,
        handoff=HandoffDiagnostic(reason="failed-push", detail="push never landed"),
    )
    assert PICKUP_LABEL not in live_labels
    assert "stale-unfinished" in live_labels

    replayed = _replay_labels(
        ledger, "implement#8/1", 8, stored.terminal_comment_body, "unfinished"
    )
    assert tuple(replayed) == tuple(live_labels)


def test_malformed_stored_block_keeps_configured_labels(ledger: RunLedger) -> None:
    """A forged block reads as absent in both paths."""
    _, stored = _live_labels(
        ledger, "implement#7/1", 7, handoff=_offer("implement#7/1", 7)
    )
    forged = stored.terminal_comment_body.replace(WORK, "x" * 40)
    assert forged != stored.terminal_comment_body
    replayed = _replay_labels(ledger, "implement#8/1", 8, forged, "unfinished")
    assert PICKUP_LABEL not in replayed
    assert "stale-unfinished" in replayed
    assert "evil-label" not in replayed

    record = full_effective_configuration(_handoff_workflow())
    selection, end_labels, _ = _resolve_terminal_labels(
        record, "unfinished", forged, "agent:changed", {"unfinished": ("evil-label",)}
    )
    assert selection == PINNED_LABEL
    assert end_labels == CONFIGURED_UNFINISHED


def test_offer_on_non_unfinished_outcome_keeps_configured_labels(
    ledger: RunLedger,
) -> None:
    """An offer never diverts a recorded non-``unfinished`` outcome."""
    live_labels, stored = _live_labels(
        ledger,
        "implement#7/1",
        7,
        handoff=_offer("implement#7/1", 7),
        decision=_completed_decision(),
        end_labels_for={"completed": ("did-it",)},
    )
    assert PICKUP_LABEL not in live_labels
    assert "did-it" in live_labels

    record = full_effective_configuration(_handoff_workflow())
    _, end_labels, _ = _resolve_terminal_labels(
        record,
        "completed",
        render_handoff_block(_offer("implement#7/1", 7)),
        PINNED_LABEL,
        {"completed": ("did-it",)},
    )
    assert end_labels == ("did-it",)
    assert stored.outcome == "completed"


def _relay_workflows() -> tuple[Workflow, Workflow]:
    triage = Workflow(
        id="triage",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:triage"),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        outcomes={"completed": ("triage-done",)},
        relays={"completed": "implement"},
        start="work",
        defaults_routes={"error": RouteTarget(end="failed")},
        steps={
            "work": WorkflowStep(
                id="work",
                agent=None,
                operation="commit-and-push",
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )
    implement = Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label="ready-for-agent", relay_label="triaged"),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="work",
        defaults_routes={"error": RouteTarget(end="failed")},
        steps={
            "work": WorkflowStep(
                id="work",
                agent=None,
                operation="commit-and-push",
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )
    return triage, implement


def _open_sender(
    ledger: RunLedger, attempt: str, triage: Workflow, implement: Workflow
) -> None:
    ledger.open_attempt(
        attempt,
        effective_configuration=full_effective_configuration(
            triage, other_workflows=(implement,)
        ),
    )
    ledger.record_attempt_pin(
        AttemptPin(
            attempt_id=attempt,
            workflow_id="triage",
            input_type="issue",
            input_number=7,
            title="t",
            body="b",
            fingerprint="f",
            base_revision="a" * 40,
            selection_actor="alice",
            selection_actor_id=42,
            selection_actor_type="User",
            selection_actor_at="2026-11-28T10:00:00Z",
            identity_mode="dedicated",
        )
    )


def test_relay_appends_receiver_label_in_live_and_replay(
    ledger: RunLedger,
) -> None:
    """A recorded Relay appends the receiver label in both paths."""
    from coding_agent.runtime.step_finalisation import WorkflowEnded as _Ended

    triage, implement = _relay_workflows()
    decision = _Ended(
        category="completed",
        reason="ended at end completed after result done of step work",
        ending_step="work",
        step_result="done",
        workflow_end="completed",
    )
    _open_sender(ledger, "triage#7/1", triage, implement)
    tracker = FakeStepTracker()
    tracker.inputs[7] = _issue(7, labels=("agent:triage",))
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id="triage#7/1",
        target=FinalisationTarget(
            number=7, input_type="issue", selection_label="agent:triage"
        ),
        decision=decision,
        end_labels_for={},
    )
    live_labels = tracker.inputs[7].labels
    assert "triaged" in live_labels and "triage-done" in live_labels
    stored = ledger.get_outcome("triage#7/1")
    assert stored is not None
    assert parse_relay_block(stored.terminal_comment_body) is not None

    # Replay the recorded row under a changed caller configuration.
    ledger.open_attempt(
        "triage#9/1",
        effective_configuration=full_effective_configuration(
            triage, other_workflows=(implement,)
        ),
    )
    ledger.record_terminal_outcome(
        "triage#9/1",
        outcome="completed",
        reason="recorded",
        terminal_comment_body=stored.terminal_comment_body,
        writes=list(terminal_writes_for_outcome()),
    )
    replay_tracker = FakeStepTracker()
    replay_tracker.inputs[7] = _issue(7, labels=("agent:triage",))
    finish_attempt(
        inputs=replay_tracker,
        code_host=replay_tracker,
        ledger=ledger,
        attempt_id="triage#9/1",
        target=FinalisationTarget(
            number=7, input_type="issue", selection_label="agent:changed"
        ),
        decision=_Ended(
            category="failed",
            reason="ended at end failed",
            ending_step="work",
            step_result="error",
            workflow_end="failed",
        ),
        end_labels_for={"completed": ("evil-label",)},
    )
    replayed = replay_tracker.inputs[7].labels
    assert "triaged" in replayed and "triage-done" in replayed
    assert "evil-label" not in replayed
    assert tuple(sorted(replayed)) == tuple(sorted(live_labels))


def test_legacy_fallback_uses_caller_labels_in_both_paths(
    ledger: RunLedger,
) -> None:
    """Rows without pins finalise on the caller values, live and replayed."""
    ledger.open_attempt("implement#7/1", effective_configuration={})
    tracker = FakeStepTracker()
    tracker.inputs[7] = _issue(7)
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        target=FinalisationTarget(
            number=7, input_type="issue", selection_label="agent:legacy"
        ),
        decision=_completed_decision(),
        end_labels_for={"completed": ("caller-done",)},
    )
    assert "caller-done" in tracker.inputs[7].labels

    selection, end_labels, consumed = _resolve_terminal_labels(
        None,
        "completed",
        "coding-agent implement#7/1: completed\n",
        "agent:legacy",
        {"completed": ("caller-done",)},
    )
    assert (selection, end_labels, consumed) == (
        "agent:legacy",
        ("caller-done",),
        (),
    )


def test_live_uses_preexisting_row_not_the_local_offer(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live path resolves labels from the returned record.

    A row recorded between the replay check and the write-once record
    wins: the returned stored comment (an ordinary end with no offer)
    decides the labels, not the locally rendered offer section.
    """
    attempt = "implement#7/1"
    ledger.open_attempt(
        attempt, effective_configuration=full_effective_configuration(_handoff_workflow())
    )
    ordinary_comment = render_terminal_comment(
        attempt_id=attempt,
        outcome="unfinished",
        marker_text=terminal_marker_text(attempt),
        ending_step="publish",
        step_result="pushed",
        workflow_end="unfinished",
    )
    assert "kind=terminal" in ordinary_comment
    ledger.record_terminal_outcome(
        attempt,
        outcome="unfinished",
        reason="recorded",
        terminal_comment_body=ordinary_comment,
        writes=list(terminal_writes_for_outcome()),
    )
    stored_before = ledger.get_outcome(attempt)
    assert stored_before is not None

    # Hide the pre-existing row from the replay check so the live branch
    # runs; the write-once record then returns the stored row.
    real_get_outcome = ledger.get_outcome
    calls = {"count": 0}

    def _flaky_get_outcome(attempt_id: str) -> OutcomeRecord | None:
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_get_outcome(attempt_id)

    monkeypatch.setattr(ledger, "get_outcome", _flaky_get_outcome)

    tracker = FakeStepTracker()
    tracker.inputs[7] = _issue(7)
    finalised = finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt,
        target=FinalisationTarget(
            number=7, input_type="issue", selection_label=PINNED_LABEL
        ),
        decision=_unfinished_decision(),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=_offer(attempt, 7),
    )

    assert finalised.outcome == "unfinished"
    # The stored ordinary row wins: no pickup, configured labels stand,
    # and the posted terminal comment is the stored bytes verbatim.
    assert PICKUP_LABEL not in tracker.inputs[7].labels
    assert "stale-unfinished" in tracker.inputs[7].labels
    terminal = [
        comment.body for comment in tracker.comments if "kind=terminal" in comment.body
    ]
    assert terminal == [ordinary_comment]


def test_resolver_parity_table() -> None:
    """The single resolver keeps configured labels for every non-offer case."""
    record = full_effective_configuration(_handoff_workflow())
    fallback: dict[str, Sequence[str]] = {"unfinished": CONFIGURED_UNFINISHED}
    valid = render_handoff_block(_offer("implement#7/1", 7))
    exhausted = render_handoff_block(
        _offer(
            "implement#7/1",
            7,
            used=2,
            exhausted=True,
            exhaustion_reason="pickup-limit-reached",
        )
    )
    cases = {
        "ordinary": "coding-agent implement#7/1: unfinished\n",
        "exhausted": exhausted,
        "tampered": valid + "tampered",
        "truncated": valid[: len(valid) // 2],
    }
    for name, comment in cases.items():
        _, end_labels, _ = _resolve_terminal_labels(
            record, "unfinished", comment, "agent:changed", fallback
        )
        assert end_labels == CONFIGURED_UNFINISHED, name
    _, end_labels, _ = _resolve_terminal_labels(
        record, "unfinished", valid, "agent:changed", fallback
    )
    assert end_labels == (PICKUP_LABEL,)
