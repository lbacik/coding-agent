"""The accepted Claim read-back pins the Attempt (§6.2, §7.1, §7.2, §22).

Contract: the Claim sequence reads the input back after posting the Claim
Comment, validates the lane's rules against that read-back and pins from
the same observation. The Run Ledger records the Fingerprint of the
accepted read-back; a pull-request pin uses the head observed there; the
Selection pin records the label event the validation checked; Relay
evaluates the receiving Workflow's filters against the read-back.

Row ids: INP-14, INP-15.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    attempt_claim,
    claim_comment_body,
    claim_marker_for,
    recover_unconfirmed_claim,
    sweep_and_claim,
)
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.pickup import PickupConfig, attempt_pickup_claim
from coding_agent.inputs.port import (
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.relay import RelayConfig, attempt_relay_claim
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.fingerprint import compute_fingerprint
from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    render_relay_section,
)
from coding_agent.runtime.round_handoff import RoundHandoffOffer
from coding_agent.runtime.step_finalisation import render_terminal_comment

SELECTION_LABEL = "agent:implement"
RELAY_LABEL = "triaged"
WORKFLOW = "implement"
AGENT_ID = 1001


def _issue(
    *,
    number: int = 42,
    title: str = "Add a greeting",
    body: str = "a body",
    labels: tuple[str, ...] = (SELECTION_LABEL,),
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=title,
        body=body,
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
    )


def _claim_config(tracker: FakeStepTracker, **overrides: object) -> ClaimConfig:
    fields: dict[str, object] = {
        "workflow_id": WORKFLOW,
        "input_type": "issue",
        "selection_label": SELECTION_LABEL,
        "base_branch": "main",
        "agent_login": tracker.agent_login,
        "agent_id": tracker.agent_id,
        "effective_configuration": {"workflow": WORKFLOW},
    }
    fields.update(overrides)
    return ClaimConfig(**fields)  # type: ignore[arg-type]


@pytest.fixture
def ledger(tmp_path: Path) -> RunLedger:
    return RunLedger(tmp_path / "ledger.db")


@pytest.fixture
def tracker() -> FakeStepTracker:
    fake = FakeStepTracker()
    fake.inputs[42] = _issue()
    fake.labeled_events[(42, SELECTION_LABEL)] = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )
    return fake


def test_selection_pins_readback_fingerprint_and_checked_event(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """The pin carries the read-back title/body and the checked event."""
    checked = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="second-human",
        actor_id=8,
        actor_type="User",
        created_at="2026-10-02T00:00:00Z",
    )
    intruder = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="intruder",
        actor_id=9,
        actor_type="User",
        created_at="2026-10-03T00:00:00Z",
    )
    events = [checked, intruder]
    real_read = tracker.read_labeled_event

    def _sequenced(number: int, input_type: object, label: str) -> LabeledEvent | None:
        tracker._record("read_labeled_event", number, input_type, label)
        if events:
            return events.pop(0)
        return real_read(number, input_type, label)  # type: ignore[arg-type]

    tracker.read_labeled_event = _sequenced  # type: ignore[method-assign]

    def _rewrite(number: int) -> None:
        held = tracker.inputs[number]
        tracker.inputs[number] = replace(held, body="the read-back body")

    tracker.on_assign = _rewrite
    claimed = attempt_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        _issue(),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.body == "the read-back body"
    assert claimed.pin.selection_actor == "second-human"
    assert claimed.pin.selection_actor_id == 8
    expected = compute_fingerprint(claimed.pin.title, "the read-back body")
    assert claimed.pin.fingerprint == expected
    record = ledger.get_attempt(claimed.attempt_id)
    assert record.fingerprint == expected
    stored = ledger.get_attempt_pin(claimed.attempt_id)
    assert stored is not None
    assert stored.fingerprint == expected
    assert stored.selection_actor == "second-human"
    # The read-back check runs once; the pin reuses its event, no refetch.
    assert tracker.call_names().count("read_labeled_event") == 1


def test_pull_request_pins_readback_head(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """A head change between listing and read-back pins the read-back head."""
    listed_head = "a" * 40
    readback_head = "b" * 40
    tracker.inputs[42] = TrackedInput(
        number=42,
        input_type="pull-request",
        title="Add a greeting",
        body="listed body",
        is_open=True,
        labels=(SELECTION_LABEL,),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=listed_head,
        head_branch="feature",
        head_repo="octocat/sandbox",
        base_branch="main",
    )
    tracker.labeled_events[(42, SELECTION_LABEL)] = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )

    def _rewrite(number: int) -> None:
        held = tracker.inputs[number]
        assert held.input_type == "pull-request"
        tracker.inputs[number] = replace(
            held, head_sha=readback_head, body="read-back body"
        )

    tracker.on_assign = _rewrite
    seen_heads: list[str] = []

    def _merge_base(head: str, tip: str) -> str:
        seen_heads.append(head)
        return "m" * 40

    claimed = attempt_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        tracker.inputs[42],
        identity_mode="dedicated",
        merge_base_resolver=_merge_base,
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.input_head == readback_head
    assert claimed.pin.body == "read-back body"
    assert seen_heads == [readback_head]
    expected = compute_fingerprint(claimed.pin.title, "read-back body")
    assert claimed.pin.fingerprint == expected
    assert ledger.get_attempt(claimed.attempt_id).fingerprint == expected


def _offer() -> RoundHandoffOffer:
    return RoundHandoffOffer(
        workflow_id=WORKFLOW,
        issue=42,
        attempt=f"{WORKFLOW}#42/1",
        work_commit="a" * 40,
        ref="agent/implement-42-1-work",
        base_revision="b" * 40,
        note_kind="hard",
        note="did the thing",
        pickup_label="round-finished",
        used=0,
        limit=2,
        selection_actor="human",
        selection_actor_id=7,
        selection_actor_type="User",
        selection_actor_at="2026-11-01T00:00:00Z",
    )


def _trusted_pickup_comment(
    tracker: FakeStepTracker, offer: RoundHandoffOffer
) -> InputComment:
    from coding_agent.runtime.round_handoff import render_handoff_section

    body = render_terminal_comment(
        attempt_id=offer.attempt,
        outcome="unfinished",
        marker_text=terminal_marker_text(offer.attempt),
        ending_step="publish",
        step_result="pushed",
        workflow_end="unfinished",
        handoff_section=render_handoff_section(offer),
    )
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _pickup_config(tracker: FakeStepTracker) -> PickupConfig:
    return PickupConfig(
        WORKFLOW,
        "round-finished",
        2,
        tracker.agent_login,
        tracker.agent_id,
        "main",
        {"workflow": WORKFLOW},
    )


def test_pickup_pins_readback_fingerprint_with_offered_revision(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """Pickup keeps the offered Base Revision but fingerprints the read-back."""
    tracker.inputs[42] = _issue(
        body="read-back body",
        labels=(SELECTION_LABEL, "round-finished"),
    )
    offer = _offer()
    source = _trusted_pickup_comment(tracker, offer)
    listed = _issue(
        body="listed body",
        labels=(SELECTION_LABEL, "round-finished"),
    )
    claimed = attempt_pickup_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        listed,
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.body == "read-back body"
    assert claimed.pin.base_revision == offer.base_revision
    expected = compute_fingerprint(claimed.pin.title, "read-back body")
    assert claimed.pin.fingerprint == expected
    stored = ledger.get_attempt_pin(claimed.attempt_id)
    assert stored is not None
    assert stored.fingerprint == expected
    assert stored.base_revision == offer.base_revision
    assert stored.pickup_source_attempt == offer.attempt


def _relay_record() -> RelayRecord:
    return RelayRecord(
        source_attempt="triage#42/1",
        source_workflow="triage",
        target_workflow=WORKFLOW,
        issue=42,
        outcome="completed",
        relay_label=RELAY_LABEL,
        origin=OriginAuthorisation(
            actor="alice",
            actor_id=42,
            actor_type="User",
            actor_at="2026-11-01T00:00:00Z",
        ),
    )


def _trusted_relay_comment(
    tracker: FakeStepTracker, record: RelayRecord
) -> InputComment:
    body = render_terminal_comment(
        attempt_id=record.source_attempt,
        outcome="completed",
        marker_text=terminal_marker_text(record.source_attempt),
        ending_step="work",
        step_result="done",
        workflow_end="completed",
        handoff_section=render_relay_section(record),
    )
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _relay_config(
    tracker: FakeStepTracker, effective: Mapping[str, object]
) -> RelayConfig:
    return RelayConfig(
        workflow_id=WORKFLOW,
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=effective,
    )


def test_relay_evaluates_filters_against_the_readback(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """A required label lost between listing and read-back releases the Claim."""
    effective: Mapping[str, object] = {
        "workflow": {
            "id": WORKFLOW,
            "input": {"relay_label": RELAY_LABEL},
            "relay_sources": {"triage": ["completed"]},
        }
    }
    record = _relay_record()
    source = _trusted_relay_comment(tracker, record)
    tracker.inputs[42] = _issue(
        body="read-back body",
        labels=(RELAY_LABEL,),
    )
    claim_config = ClaimConfig(
        workflow_id=WORKFLOW,
        input_type="issue",
        selection_label=SELECTION_LABEL,
        require_all=("must-have",),
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": WORKFLOW},
    )
    listed = _issue(
        body="listed body",
        labels=(RELAY_LABEL, "must-have"),
    )
    claimed = attempt_relay_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        _relay_config(tracker, effective),
        listed,
        identity_mode="dedicated",
        record=record,
        source_comment=source,
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "require-all"
    assert all("kind=claim" not in comment.body for comment in tracker.comments)
    assert tracker.inputs[42].assignees == ()
    assert ledger.get_attempt(f"{WORKFLOW}#42/1").state == "released"


def test_relay_pins_readback_fingerprint_and_source(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """A relayed Claim fingerprints the read-back and retains its source."""
    effective: Mapping[str, object] = {
        "workflow": {
            "id": WORKFLOW,
            "input": {"relay_label": RELAY_LABEL},
            "relay_sources": {"triage": ["completed"]},
        }
    }
    record = _relay_record()
    source = _trusted_relay_comment(tracker, record)
    tracker.inputs[42] = _issue(
        body="read-back body",
        labels=(RELAY_LABEL,),
    )
    claim_config = _claim_config(tracker)
    listed = _issue(
        body="listed body",
        labels=(RELAY_LABEL,),
    )
    claimed = attempt_relay_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        _relay_config(tracker, effective),
        listed,
        identity_mode="dedicated",
        record=record,
        source_comment=source,
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.body == "read-back body"
    expected = compute_fingerprint(claimed.pin.title, "read-back body")
    assert claimed.pin.fingerprint == expected
    assert claimed.pin.relay_source_attempt == record.source_attempt
    stored = ledger.get_attempt_pin(claimed.attempt_id)
    assert stored is not None
    assert stored.fingerprint == expected
    assert stored.relay_source_attempt == record.source_attempt


# --- Claim race (#1005): a later contender must not release the winner ---


def _seed_contender(
    tracker: FakeStepTracker, attempt: str, token: str
) -> InputComment:
    """Plant another Worker's in-force Claim Comment for ``attempt``."""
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
    return comment


def _install_later_contender(tracker: FakeStepTracker) -> list[InputComment]:
    """Plant a contender Claim Comment after the Worker's own post (§6.2)."""
    planted: list[InputComment] = []
    real_post = tracker.post_claim_comment

    def _post_then_plant(
        number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        posted = real_post(number, input_type, body, marker)
        planted.append(_seed_contender(tracker, marker.attempt, "latercontender"))
        return posted

    tracker.post_claim_comment = _post_then_plant  # type: ignore[method-assign]
    return planted


def _released_event(ledger: RunLedger, attempt_id: str) -> tuple[str, str | None]:
    """The newest ``attempt_released`` operator event text and reason."""
    connection = sqlite3.connect(str(ledger.path))
    try:
        row = connection.execute(
            "SELECT text, reason FROM operator_events"
            " WHERE type = 'attempt_released' AND attempt_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (attempt_id,),
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return str(row[0]), (str(row[1]) if row[1] is not None else None)


def _relay_effective() -> Mapping[str, object]:
    return {
        "workflow": {
            "id": WORKFLOW,
            "input": {"relay_label": RELAY_LABEL},
            "relay_sources": {"triage": ["completed"]},
        }
    }


def _claim_comment_ids(tracker: FakeStepTracker) -> list[int]:
    return [
        comment.comment_id
        for comment in tracker.comments
        if "kind=claim" in comment.body
    ]


def test_relay_winner_keeps_claim_despite_later_contender(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: the lowest Claim Comment wins even while a loser's remains."""
    record = _relay_record()
    source = _trusted_relay_comment(tracker, record)
    tracker.inputs[42] = _issue(body="read-back body", labels=(RELAY_LABEL,))
    planted = _install_later_contender(tracker)
    listed = _issue(body="listed body", labels=(RELAY_LABEL,))
    claimed = attempt_relay_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        _relay_config(tracker, _relay_effective()),
        listed,
        identity_mode="dedicated",
        record=record,
        source_comment=source,
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert tracker.inputs[42].assignees == (tracker.agent_login,)
    assert planted[0].comment_id in _claim_comment_ids(tracker)
    assert len(_claim_comment_ids(tracker)) == 2


def test_relay_later_guard_releases_winner_despite_later_contender(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: a lost required label still releases, with its own reason."""
    record = _relay_record()
    source = _trusted_relay_comment(tracker, record)
    tracker.inputs[42] = _issue(body="read-back body", labels=(RELAY_LABEL,))
    planted = _install_later_contender(tracker)
    claim_config = ClaimConfig(
        workflow_id=WORKFLOW,
        input_type="issue",
        selection_label=SELECTION_LABEL,
        require_all=("must-have",),
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": WORKFLOW},
    )
    listed = _issue(body="listed body", labels=(RELAY_LABEL, "must-have"))
    claimed = attempt_relay_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        _relay_config(tracker, _relay_effective()),
        listed,
        identity_mode="dedicated",
        record=record,
        source_comment=source,
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "require-all"
    assert planted[0].comment_id in _claim_comment_ids(tracker)
    assert len(_claim_comment_ids(tracker)) == 1
    assert tracker.inputs[42].assignees == (tracker.agent_login,)
    assert ledger.get_attempt(f"{WORKFLOW}#42/1").state == "released"
    text, reason = _released_event(ledger, f"{WORKFLOW}#42/1")
    assert reason == "require-all"
    assert text == f"attempt released {WORKFLOW}#42/1: require-all"


def test_relay_earlier_contender_wins_and_own_claim_releases(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: a lower-id contender wins; only the loser's comment is deleted."""
    winner = _seed_contender(tracker, f"{WORKFLOW}#42/1", "earliercontender")
    record = _relay_record()
    source = _trusted_relay_comment(tracker, record)
    tracker.inputs[42] = _issue(body="read-back body", labels=(RELAY_LABEL,))
    listed = _issue(body="listed body", labels=(RELAY_LABEL,))
    claimed = attempt_relay_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        _relay_config(tracker, _relay_effective()),
        listed,
        identity_mode="dedicated",
        record=record,
        source_comment=source,
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "claim-lost"
    assert _claim_comment_ids(tracker) == [winner.comment_id]
    assert tracker.inputs[42].assignees == (tracker.agent_login,)
    text, reason = _released_event(ledger, f"{WORKFLOW}#42/1")
    assert reason == "claim-lost"
    assert text == f"attempt released {WORKFLOW}#42/1: claim-lost"


def test_relay_intake_skips_input_with_claim_in_force(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: intake still skips another Worker's Claim in force."""
    record = _relay_record()
    _trusted_relay_comment(tracker, record)
    _seed_contender(tracker, f"{WORKFLOW}#42/1", "intakecontender")
    tracker.inputs[42] = _issue(labels=(RELAY_LABEL,))
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        relay=_relay_config(tracker, _relay_effective()),
    )
    assert claimed is None
    assert "assign_input" not in tracker.call_names()
    assert "post_claim_comment" not in tracker.call_names()
    assert tracker.inputs[42].assignees == ()


def test_pickup_winner_keeps_claim_despite_later_contender(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: the lowest pickup Claim Comment wins over a later contender."""
    tracker.inputs[42] = _issue(
        body="read-back body", labels=(SELECTION_LABEL, "round-finished")
    )
    offer = _offer()
    source = _trusted_pickup_comment(tracker, offer)
    planted = _install_later_contender(tracker)
    listed = _issue(
        body="listed body", labels=(SELECTION_LABEL, "round-finished")
    )
    claimed = attempt_pickup_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        listed,
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert tracker.inputs[42].assignees == (tracker.agent_login,)
    assert planted[0].comment_id in _claim_comment_ids(tracker)
    assert len(_claim_comment_ids(tracker)) == 2


def test_pickup_later_guard_releases_winner_despite_later_contender(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: an open agent PR still releases, with ``agent-pr``."""
    tracker.inputs[42] = _issue(
        body="read-back body", labels=(SELECTION_LABEL, "round-finished")
    )
    tracker.open_pull_requests.append(
        TrackedInput(
            number=99,
            input_type="pull-request",
            title="Part of #42",
            body=f"Part of #42 <!-- coding-agent attempt={WORKFLOW}#42/1 -->",
            is_open=True,
            labels=(),
            assignees=(),
            created_at="2026-10-02T00:00:00Z",
            author_login=tracker.agent_login,
            author_id=tracker.agent_id,
        )
    )
    offer = _offer()
    source = _trusted_pickup_comment(tracker, offer)
    planted = _install_later_contender(tracker)
    listed = _issue(
        body="listed body", labels=(SELECTION_LABEL, "round-finished")
    )
    claimed = attempt_pickup_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker, skip_open_agent_pr=True),
        _pickup_config(tracker),
        listed,
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "agent-pr"
    assert _claim_comment_ids(tracker) == [planted[0].comment_id]
    assert tracker.inputs[42].assignees == (tracker.agent_login,)


def test_pickup_earlier_contender_wins_and_own_claim_releases(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: a lower-id pickup contender wins; only the loser's is deleted."""
    winner = _seed_contender(tracker, f"{WORKFLOW}#42/99", "earliercontender")
    tracker.inputs[42] = _issue(
        body="read-back body", labels=(SELECTION_LABEL, "round-finished")
    )
    offer = _offer()
    source = _trusted_pickup_comment(tracker, offer)
    listed = _issue(
        body="listed body", labels=(SELECTION_LABEL, "round-finished")
    )
    claimed = attempt_pickup_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        listed,
        identity_mode="dedicated",
        offer=offer,
        source_comment=source,
    )
    assert isinstance(claimed, ReleasedClaim)
    assert claimed.reason == "claim-lost"
    assert _claim_comment_ids(tracker) == [winner.comment_id]
    assert tracker.inputs[42].assignees == (tracker.agent_login,)


def test_pickup_intake_skips_input_with_claim_in_force(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: pickup intake still skips another Worker's Claim in force."""
    tracker.inputs[42] = _issue(labels=("round-finished",))
    _trusted_pickup_comment(tracker, _offer())
    _seed_contender(tracker, f"{WORKFLOW}#42/99", "intakecontender")
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        pickup=_pickup_config(tracker),
    )
    assert claimed is None
    assert "assign_input" not in tracker.call_names()
    assert "post_claim_comment" not in tracker.call_names()
    assert tracker.inputs[42].assignees == ()


def test_recovery_release_carries_no_reason(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """#1005: a reason-less recovery release keeps today's event text."""
    tracker.inputs[42] = replace(_issue(), assignees=(tracker.agent_login,))
    ledger.open_attempt(
        f"{WORKFLOW}#42/1",
        effective_configuration={"workflow": WORKFLOW},
    )
    recover_unconfirmed_claim(
        tracker, ledger, f"{WORKFLOW}#42/1", 42, "issue"
    )
    assert ledger.get_attempt(f"{WORKFLOW}#42/1").state == "released"
    text, reason = _released_event(ledger, f"{WORKFLOW}#42/1")
    assert text == f"attempt released {WORKFLOW}#42/1"
    assert reason is None
