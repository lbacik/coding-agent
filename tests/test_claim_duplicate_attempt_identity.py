"""Two Workers sharing one tracker and identity with the same Attempt id (§6.1).

Regression for #843: a locally ``released`` Claim must not hide another
Worker's live Claim with the same Attempt id. The ledger record belongs to
one Claim Comment; only that comment stops being in force.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    _write_claim_writes,
    attempt_claim,
    claim_comment_body,
    claim_marker_for,
    in_force_claim_comments,
    recover_unconfirmed_claim,
    release_claim,
    sweep_and_claim,
    terminal_marker_for,
)
from coding_agent.inputs.errors import StepTrackerError
from coding_agent.inputs.github import format_attempt_marker
from coding_agent.inputs.port import InputComment, LabeledEvent, TrackedInput
from coding_agent.ledger.store import RunLedger, step_effect_key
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


# --- #966: per-Claim token ownership without a receipt --------------------


def _token_body(attempt: str, token: str) -> str:
    return claim_comment_body(
        attempt,
        step_effect_key(attempt, "", 0, 1),
        format_attempt_marker(claim_marker_for(attempt)),
        claim_token=token,
    )


def _legacy_body(attempt: str) -> str:
    return claim_comment_body(
        attempt,
        step_effect_key(attempt, "", 0, 1),
        format_attempt_marker(claim_marker_for(attempt)),
    )


def _tracker_assigned() -> FakeStepTracker:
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
    tracker.labeled_events[(42, LABEL)] = _human_event()
    return tracker


def _open_with_intent(ledger: RunLedger, body: str) -> None:
    ledger.open_attempt(
        "implement#42/1",
        effective_configuration={"workflow": "implement"},
        agent_identity_id=AGENT_ID,
    )
    ledger.record_step_effect_intent(
        "implement#42/1",
        "",
        0,
        1,
        rendered_payload=body,
        expected_target={"input": "issue#42", "kind": "claim"},
    )
    ledger.set_assigned_by_us("implement#42/1", True)


def test_recovery_without_receipt_deletes_only_token_match(tmp_path: Path) -> None:
    """#966 landed row: B's token-matched note goes, A's live Claim stays."""
    tracker = _tracker_assigned()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_a, _token_body("implement#42/1", "token-a"))
        winner = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-a"), marker
        )
        ledger_a.set_attempt_state("implement#42/1", "claim-confirmed")
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))
        loser = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )

        recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert [c.comment_id for c in tracker.comments] == [winner.comment_id]
        assert loser.comment_id not in [c.comment_id for c in tracker.comments]
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state == "released"
        assert ledger_a.get_attempt("implement#42/1").state == "claim-confirmed"
        # A later sweep opens nothing new: exactly one Attempt stays open.
        assert sweep_and_claim(tracker, tracker, ledger_b, _config(tracker)) is None
        assert not ledger_b.has_attempt("implement#42/2")
        assert [c.comment_id for c in tracker.comments] == [winner.comment_id]
    finally:
        ledger_a.close()
        ledger_b.close()


def test_recovery_without_receipt_not_landed_keeps_other_worker(
    tmp_path: Path,
) -> None:
    """#966 not-landed row: B posted nothing provable, so A is untouched."""
    tracker = _tracker_assigned()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_a, _token_body("implement#42/1", "token-a"))
        winner = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-a"), marker
        )
        ledger_a.set_attempt_state("implement#42/1", "claim-confirmed")
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))

        recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert [c.comment_id for c in tracker.comments] == [winner.comment_id]
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state == "released"
        assert ledger_a.get_attempt("implement#42/1").state == "claim-confirmed"
        assert sweep_and_claim(tracker, tracker, ledger_b, _config(tracker)) is None
        assert not ledger_b.has_attempt("implement#42/2")
    finally:
        ledger_a.close()
        ledger_b.close()


def test_recovery_duplicate_token_fails_closed(tmp_path: Path) -> None:
    """Two notes carrying B's token are ambiguous: nothing changes."""
    tracker = _tracker_assigned()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_a, _token_body("implement#42/1", "token-a"))
        tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-a"), marker
        )
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))
        tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )
        tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )
        before = [c.comment_id for c in tracker.comments]

        with pytest.raises(StepTrackerError):
            recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert [c.comment_id for c in tracker.comments] == before
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state != "released"
    finally:
        ledger_a.close()
        ledger_b.close()


def test_recovery_malformed_token_fails_closed(tmp_path: Path) -> None:
    """A candidate carrying two token lines is malformed evidence."""
    tracker = _tracker_assigned()
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))
        body = _token_body("implement#42/1", "token-b") + (
            "<!-- coding-agent claim-token token-b -->\n"
        )
        tracker.post_claim_comment(42, "issue", body, marker)

        with pytest.raises(StepTrackerError):
            recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert len(tracker.comments) == 1
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state != "released"
    finally:
        ledger_b.close()


def test_recovery_unreadable_intent_fails_closed(tmp_path: Path) -> None:
    """A ledger that cannot read its intent is never treated as absent."""
    tracker = _tracker_assigned()
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))
        tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )

        def boom(*_args: object) -> None:
            raise RuntimeError("intent store unreadable")

        ledger_b.get_step_effect = boom  # type: ignore[assignment]
        with pytest.raises(StepTrackerError):
            recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert len(tracker.comments) == 1
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state != "released"
    finally:
        ledger_b.close()


def test_recovery_foreign_author_token_carrier_never_adopted(
    tmp_path: Path,
) -> None:
    """A human quoting B's token is ignored; only B's own note is deleted."""
    tracker = _tracker_assigned()
    ledger_a = RunLedger(tmp_path / "a.db")
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_a, _token_body("implement#42/1", "token-a"))
        winner = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-a"), marker
        )
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))
        loser = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )
        foreign = InputComment(
            comment_id=999,
            body=_token_body("implement#42/1", "token-b"),
            author_login="human",
            author_id=424242,
            marker_present=True,
        )
        tracker.comments.append(foreign)

        recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        remaining = [c.comment_id for c in tracker.comments]
        assert remaining == [winner.comment_id, foreign.comment_id]
        assert loser.comment_id not in remaining
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state == "released"
    finally:
        ledger_a.close()
        ledger_b.close()


def test_legacy_intent_without_token_fails_closed(tmp_path: Path) -> None:
    """A pre-token intent with no receipt needs an operator, not a delete."""
    tracker = _tracker_assigned()
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        _open_with_intent(ledger_b, _legacy_body("implement#42/1"))
        tracker.post_claim_comment(
            42, "issue", _legacy_body("implement#42/1"), marker
        )

        with pytest.raises(StepTrackerError, match="manual cleanup"):
            recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert len(tracker.comments) == 1
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state != "released"
    finally:
        ledger_b.close()


def test_absent_intent_recovers_without_delete(tmp_path: Path) -> None:
    """Interrupted after assign, before intent: no comment was attempted."""
    tracker = _tracker_assigned()
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        other = tracker.post_claim_comment(
            42, "issue", _legacy_body("implement#42/1"), marker
        )
        ledger_b.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        ledger_b.set_assigned_by_us("implement#42/1", True)

        recover_unconfirmed_claim(tracker, ledger_b, "implement#42/1", 42, "issue")

        assert [c.comment_id for c in tracker.comments] == [other.comment_id]
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger_b.get_attempt("implement#42/1").state == "released"
    finally:
        ledger_b.close()


def test_legacy_comment_stays_in_force_under_foreign_release(
    tmp_path: Path,
) -> None:
    """Legacy marker-only notes stay readable and win by lowest id (#966)."""
    from coding_agent.inputs.claim import winning_claim

    tracker = _tracker_assigned()
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        legacy = tracker.post_claim_comment(
            42, "issue", _legacy_body("implement#42/1"), marker
        )
        tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )
        ledger_b.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        ledger_b.set_attempt_state("implement#42/1", "released")

        winner = winning_claim(list(tracker.comments), ledger_b, AGENT_ID)
        assert winner is not None
        assert winner.comment_id == legacy.comment_id
    finally:
        ledger_b.close()


def test_token_record_ends_only_unique_token_comment(tmp_path: Path) -> None:
    """A finished local record with a token ends only that token's note."""
    tracker = _tracker_assigned()
    ledger_b = RunLedger(tmp_path / "b.db")
    try:
        marker = claim_marker_for("implement#42/1")
        winner = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-a"), marker
        )
        _open_with_intent(ledger_b, _token_body("implement#42/1", "token-b"))
        tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )
        ledger_b.set_attempt_state("implement#42/1", "released")

        in_force = in_force_claim_comments(
            list(tracker.comments), ledger_b, AGENT_ID, format_attempt_marker
        )
        assert [c.comment_id for c in in_force] == [winner.comment_id]
    finally:
        ledger_b.close()


def test_write_claim_intent_reuse_posts_nothing_new(tmp_path: Path) -> None:
    """Re-entering a Claim write never regenerates the token or reposts."""
    tracker = _tracker_assigned()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        first = _write_claim_writes(
            tracker,
            ledger,
            attempt="implement#42/1",
            candidate=tracker.inputs[42],
            agent_login="coding-agent",
        )
        assert "claim-token" in first.body
        with pytest.raises(StepTrackerError):
            _write_claim_writes(
                tracker,
                ledger,
                attempt="implement#42/1",
                candidate=tracker.inputs[42],
                agent_login="coding-agent",
            )
        posts = [n for n, _ in tracker.calls if n == "post_claim_comment"]
        assert len(posts) == 1
        assert [c.comment_id for c in tracker.comments] == [first.comment_id]
    finally:
        ledger.close()


def test_write_claim_tampered_intent_record_fails_before_post(
    tmp_path: Path,
) -> None:
    """A returned intent whose payload was redacted/altered fails closed."""
    tracker = _tracker_assigned()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        original = ledger.record_step_effect_intent

        def tampering(*args: object, **kwargs: object) -> object:
            record = original(*args, **kwargs)  # type: ignore[arg-type]
            if args[3] == 1:
                return replace(record, rendered_payload="tampered")
            return record

        ledger.record_step_effect_intent = tampering  # type: ignore[assignment]
        with pytest.raises(StepTrackerError):
            _write_claim_writes(
                tracker,
                ledger,
                attempt="implement#42/1",
                candidate=tracker.inputs[42],
                agent_login="coding-agent",
            )
        posts = [n for n, _ in tracker.calls if n == "post_claim_comment"]
        assert posts == []
    finally:
        ledger.close()


def test_release_competing_claim_before_delete_keeps_assignment(
    tmp_path: Path,
) -> None:
    """#966 (GitHub fake): a Claim posted mid-delete survives the fresh read."""
    tracker = _tracker_assigned()
    tracker.inputs[42] = _issue()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed = attempt_claim(
            tracker,
            tracker,
            ledger,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(claimed, ConfirmedClaim)
        own_id = tracker.comments[-1].comment_id

        def insert_competing(_n: int, _t: object, _cid: int) -> None:
            body = _token_body("implement#42/2", "token-rival")
            tracker.post_claim_comment(
                42, "issue", body, claim_marker_for("implement#42/2")
            )

        tracker.on_delete = insert_competing
        release_claim(tracker, ledger, "implement#42/1", 42, "issue", own_id)

        assert [c.comment_id for c in tracker.comments] != [own_id]
        assert len(tracker.comments) == 1
        assert "token-rival" in tracker.comments[0].body
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger.get_attempt("implement#42/1").state == "released"
    finally:
        ledger.close()


def test_release_fresh_list_failure_then_restart_settles(tmp_path: Path) -> None:
    """A failed fresh read after the delete: no unassign, no ledger release."""
    tracker = _tracker_assigned()
    tracker.inputs[42] = _issue()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed = attempt_claim(
            tracker,
            tracker,
            ledger,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(claimed, ConfirmedClaim)
        own_id = tracker.comments[-1].comment_id
        original_list = tracker.list_comments
        calls = {"count": 0}

        def flaky_list(*args: object) -> list[InputComment]:
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("fresh list unreadable")
            return list(original_list(*args))  # type: ignore[arg-type]

        tracker.list_comments = flaky_list  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="fresh list"):
            release_claim(tracker, ledger, "implement#42/1", 42, "issue", own_id)
        assert tracker.comments == []
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger.get_attempt("implement#42/1").state != "released"

        del tracker.list_comments
        release_claim(tracker, ledger, "implement#42/1", 42, "issue", own_id)
        assert list(tracker.inputs[42].assignees) == []
        assert ledger.get_attempt("implement#42/1").state == "released"
    finally:
        ledger.close()


def test_release_still_present_target_then_restart_settles(
    tmp_path: Path,
) -> None:
    """A delete that leaves the note behind fails closed; restart settles."""
    tracker = _tracker_assigned()
    tracker.inputs[42] = _issue()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        claimed = attempt_claim(
            tracker,
            tracker,
            ledger,
            _config(tracker),
            tracker.inputs[42],
            identity_mode="dedicated",
        )
        assert isinstance(claimed, ConfirmedClaim)
        own_id = tracker.comments[-1].comment_id
        original_delete = tracker.delete_comment
        state = {"swallowed": False}

        def swallowing_delete(*args: object) -> None:
            if not state["swallowed"]:
                state["swallowed"] = True
                return
            original_delete(*args)  # type: ignore[arg-type]

        tracker.delete_comment = swallowing_delete  # type: ignore[assignment]
        with pytest.raises(StepTrackerError):
            release_claim(tracker, ledger, "implement#42/1", 42, "issue", own_id)
        assert [c.comment_id for c in tracker.comments] == [own_id]
        assert tracker.inputs[42].assignees == ("coding-agent",)
        assert ledger.get_attempt("implement#42/1").state != "released"

        release_claim(tracker, ledger, "implement#42/1", 42, "issue", own_id)
        assert tracker.comments == []
        assert list(tracker.inputs[42].assignees) == []
        assert ledger.get_attempt("implement#42/1").state == "released"
    finally:
        ledger.close()


def test_write_claim_none_intent_record_fails_before_post(tmp_path: Path) -> None:
    """A stub ledger returning no intent record fails closed before POST."""
    tracker = _tracker_assigned()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        original = ledger.record_step_effect_intent

        def none_record(*args: object, **kwargs: object) -> object:
            record = original(*args, **kwargs)  # type: ignore[arg-type]
            if args[3] == 1:
                return None
            return record

        ledger.record_step_effect_intent = none_record  # type: ignore[assignment]
        with pytest.raises(StepTrackerError):
            _write_claim_writes(
                tracker,
                ledger,
                attempt="implement#42/1",
                candidate=tracker.inputs[42],
                agent_login="coding-agent",
            )
        posts = [n for n, _ in tracker.calls if n == "post_claim_comment"]
        assert posts == []
    finally:
        ledger.close()


def test_write_claim_preexisting_receipt_fails_before_post(tmp_path: Path) -> None:
    """An intent row already settled as a receipt is never reposted."""
    tracker = _tracker_assigned()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        ledger.record_step_effect_intent(
            "implement#42/1",
            "",
            0,
            1,
            rendered_payload=_legacy_body("implement#42/1"),
            expected_target={"input": "issue#42", "kind": "claim"},
        )
        ledger.record_step_effect_receipt(
            "implement#42/1", "", 0, 1, remote_id="555"
        )
        with pytest.raises(StepTrackerError):
            _write_claim_writes(
                tracker,
                ledger,
                attempt="implement#42/1",
                candidate=tracker.inputs[42],
                agent_login="coding-agent",
            )
        posts = [n for n, _ in tracker.calls if n == "post_claim_comment"]
        assert posts == []
        assert tracker.comments == []
    finally:
        ledger.close()


def test_receipt_row_without_parseable_id_never_ends_by_token(
    tmp_path: Path,
) -> None:
    """A receipt-status row is not token evidence for the ledger-ends rule."""
    tracker = _tracker_assigned()
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        marker = claim_marker_for("implement#42/1")
        posted = tracker.post_claim_comment(
            42, "issue", _token_body("implement#42/1", "token-b"), marker
        )
        ledger.open_attempt(
            "implement#42/1",
            effective_configuration={"workflow": "implement"},
            agent_identity_id=AGENT_ID,
        )
        ledger.record_step_effect_intent(
            "implement#42/1",
            "",
            0,
            1,
            rendered_payload=_token_body("implement#42/1", "token-b"),
            expected_target={"input": "issue#42", "kind": "claim"},
        )
        ledger.record_step_effect_receipt(
            "implement#42/1", "", 0, 1, remote_id="not-an-int"
        )
        ledger.set_attempt_state("implement#42/1", "released")

        in_force = in_force_claim_comments(
            list(tracker.comments), ledger, AGENT_ID, format_attempt_marker
        )
        assert [c.comment_id for c in in_force] == [posted.comment_id]
    finally:
        ledger.close()
