"""Two Workers sharing one tracker and identity with the same Attempt id (§6.1).

Regression for #843: a locally ``released`` Claim must not hide another
Worker's live Claim with the same Attempt id. The ledger record belongs to
one Claim Comment; only that comment stops being in force.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from support.fake_step_tracker import FakeStepTracker

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    attempt_claim,
    claim_marker_for,
    recover_unconfirmed_claim,
    sweep_and_claim,
    terminal_marker_for,
)
from coding_agent.inputs.github import format_attempt_marker
from coding_agent.inputs.port import LabeledEvent, TrackedInput
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.step_finalisation import render_terminal_comment

LABEL = "agent:implement"
AGENT_ID = 1001


def _issue() -> TrackedInput:
    return TrackedInput(
        number=42,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(LABEL,),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
    )


def _human_event() -> LabeledEvent:
    return LabeledEvent(
        label=LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )


def _config(tracker: FakeStepTracker) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": "implement"}
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=effective,
    )


def test_loser_poll_leaves_winner_claim_in_force(tmp_path: Path) -> None:
    """A local ``released`` /1 must not hide the winner's live /1."""
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=AGENT_ID)
    tracker.inputs[42] = _issue()
    tracker.labeled_events[(42, LABEL)] = _human_event()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        first = attempt_claim(
            tracker,
            tracker,
            ledger_a,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(first, ConfirmedClaim)
        assert first.attempt_id == "implement#42/1"
        winner_id = tracker.comments[-1].comment_id

        second = attempt_claim(
            tracker,
            tracker,
            ledger_b,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(second, ReleasedClaim)
        assert second.reason == "claim-lost"
        assert [comment.comment_id for comment in tracker.comments] == [winner_id]

        # Isolate the Claim guard: the assignment alone would block a new
        # Claim, so clear it before polling again. The winner's Claim must
        # still block /2.
        held = tracker.inputs[42]
        tracker.inputs[42] = TrackedInput(
            number=held.number,
            input_type=held.input_type,
            title=held.title,
            body=held.body,
            is_open=held.is_open,
            labels=held.labels,
            assignees=(),
            created_at=held.created_at,
            author_login=held.author_login,
            author_id=held.author_id,
        )
        again = sweep_and_claim(tracker, tracker, ledger_b, _config(tracker))
        assert again is None
        assert [comment.comment_id for comment in tracker.comments] == [winner_id]
        assert ledger_b.get_attempt("implement#42/1").state == "released"
        assert not ledger_b.has_attempt("implement#42/2")
    finally:
        ledger_a.close()
        ledger_b.close()


def test_trusted_terminal_reopens_intake_for_loser(tmp_path: Path) -> None:
    """After the winner's terminal comment the loser may claim /2."""
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=AGENT_ID)
    tracker.inputs[42] = _issue()
    tracker.labeled_events[(42, LABEL)] = _human_event()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        first = attempt_claim(
            tracker,
            tracker,
            ledger_a,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(first, ConfirmedClaim)
        loser = attempt_claim(
            tracker,
            tracker,
            ledger_b,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(loser, ReleasedClaim)
        # Winner publishes its trusted terminal comment for /1.
        tracker.post_comment(
            42,
            "issue",
            render_terminal_comment(
                attempt_id="implement#42/1",
                outcome="completed",
                marker_text=format_attempt_marker(
                    terminal_marker_for("implement#42/1")
                ),
            ),
            terminal_marker_for("implement#42/1"),
        )
        tracker.inputs[42] = TrackedInput(
            number=tracker.inputs[42].number,
            input_type=tracker.inputs[42].input_type,
            title=tracker.inputs[42].title,
            body=tracker.inputs[42].body,
            is_open=tracker.inputs[42].is_open,
            labels=tracker.inputs[42].labels,
            assignees=(),
            created_at=tracker.inputs[42].created_at,
            author_login=tracker.inputs[42].author_login,
            author_id=tracker.inputs[42].author_id,
        )
        retried = sweep_and_claim(tracker, tracker, ledger_b, _config(tracker))
        assert isinstance(retried, ConfirmedClaim)
        assert retried.attempt_id == "implement#42/2"
    finally:
        ledger_a.close()
        ledger_b.close()


def test_recovery_deletes_only_owned_claim_comment(tmp_path: Path) -> None:
    """Restart recovery removes the releasing Worker's comment only."""
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=AGENT_ID)
    tracker.inputs[42] = TrackedInput(
        number=42,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(LABEL,),
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
    )
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        marker_text = format_attempt_marker(marker)
        ledger_a.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        first = tracker.post_claim_comment(
            42, "issue", f"claim implement#42/1\n{marker_text}", marker
        )
        ledger_a.record_step_effect_intent(
            "implement#42/1",
            "",
            0,
            1,
            rendered_payload=f"claim {first.comment_id}",
            expected_target={"input": "issue#42", "kind": "claim"},
        )
        ledger_a.record_step_effect_receipt(
            "implement#42/1", "", 0, 1, remote_id=str(first.comment_id)
        )
        ledger_b.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        second = tracker.post_claim_comment(
            42, "issue", f"claim implement#42/1\n{marker_text}", marker
        )
        ledger_b.record_step_effect_intent(
            "implement#42/1",
            "",
            0,
            1,
            rendered_payload=f"claim {second.comment_id}",
            expected_target={"input": "issue#42", "kind": "claim"},
        )
        ledger_b.record_step_effect_receipt(
            "implement#42/1", "", 0, 1, remote_id=str(second.comment_id)
        )
        assert first.comment_id != second.comment_id

        recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        remaining = [comment.comment_id for comment in tracker.comments]
        assert remaining == [first.comment_id]
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state == "released"
    finally:
        ledger_a.close()
        ledger_b.close()


def test_winning_claim_ignores_foreign_released_attempt(
    tmp_path: Path,
) -> None:
    """``winning_claim`` stays with the live comment despite a foreign release."""
    from coding_agent.inputs.claim import winning_claim
    from coding_agent.inputs.port import InputComment

    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=AGENT_ID)
    tracker.inputs[42] = _issue()
    tracker.labeled_events[(42, LABEL)] = _human_event()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        first = attempt_claim(
            tracker,
            tracker,
            ledger_a,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(first, ConfirmedClaim)
        winner = tracker.comments[-1]
        assert isinstance(winner, InputComment)
        loser_result = attempt_claim(
            tracker,
            tracker,
            ledger_b,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(loser_result, ReleasedClaim)

        comments = list(tracker.comments)
        winner_now = winning_claim(comments, ledger_b, AGENT_ID)
        assert winner_now is not None
        assert winner_now.comment_id == winner.comment_id
    finally:
        ledger_a.close()
        ledger_b.close()
