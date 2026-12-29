"""A relayed Attempt starts a fresh Round Handoff series at zero (§22, §17).

A receiver Workflow with Round Handoff enabled that claims a trusted Relay
record must publish its ``unfinished`` round as a new pickup series:
``used`` is ``0`` with the receiver's currently configured Automatic Round
Pickup Limit, and the portable authorisation is the Relay record's
originating human authorisation — not the Agent Identity that wrote the
terminal comment. This holds even where a prior exhausted series exists on
the same issue: the Relay carries no counter, so there is nothing to
inherit.

Both cases drive the real paths end to end: the sender's terminal write and
record, the receiver's Relay-lane Claim (Pickup Label absent, so the
Pickup-then-Relay lane order is exercised), the live ``no-changes``
publication decision, and the terminal comment rendering. Assertions read
the parsed wire-visible record, never the in-memory offer.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    sweep_and_claim,
)
from coding_agent.inputs.pickup import PickupConfig
from coding_agent.inputs.port import InputComment, TrackedInput
from coding_agent.inputs.relay import RelayConfig
from coding_agent.ledger.store import AttemptPin, RunLedger
from coding_agent.runtime.graph.workflow_graph import WorkflowResult
from coding_agent.runtime.relay import RelayRecord, parse_relay_block
from coding_agent.runtime.round_handoff import (
    RoundHandoffOffer,
    parse_handoff_block,
    render_handoff_block,
    render_handoff_section,
)
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
    render_terminal_comment,
)
from coding_agent.worker.attempt_run import _decide_live_handoff
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RoundHandoffAnnotation,
    RoundHandoffConfig,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

NUMBER = 7
SENDER_ATTEMPT = "triage#7/1"
SELECTION_LABEL = "ready-for-agent"
RELAY_LABEL = "triaged"
PICKUP_LABEL = "round-finished"
ORIGIN_ACTOR = "alice"
ORIGIN_ACTOR_ID = 42
ORIGIN_ACTOR_AT = "2026-11-28T10:00:00Z"
WORK = "a" * 40
BASE = "b" * 40


def _sender() -> Workflow:
    return Workflow(
        id="triage",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:triage"),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        outcomes={"completed": ("triage-done",)},
        relays={"completed": "implement"},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )


def _receiver() -> Workflow:
    routes: dict[str, RouteTarget] = {
        "pushed": RouteTarget(
            end="unfinished", round_handoff=RoundHandoffAnnotation(kind="hard")
        ),
        "no-changes": RouteTarget(
            end="unfinished", round_handoff=RoundHandoffAnnotation(kind="hard")
        ),
    }
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(
            type="issue", label=SELECTION_LABEL, relay_label=RELAY_LABEL
        ),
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
                routes=routes,
            ),
        },
        outcomes={"unfinished": ("stale-unfinished",)},
        round_handoff=RoundHandoffConfig(max_automatic_pickups=2),
    )


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


@pytest.fixture
def tracker() -> FakeStepTracker:
    fake = FakeStepTracker()
    fake.base_tip = BASE
    fake.inputs[NUMBER] = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="t",
        body="b",
        is_open=True,
        labels=("agent:triage",),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    return fake


def _open_sender(ledger: RunLedger) -> None:
    ledger.open_attempt(
        SENDER_ATTEMPT,
        effective_configuration=full_effective_configuration(
            _sender(), other_workflows=(_receiver(),)
        ),
    )
    ledger.record_attempt_pin(
        AttemptPin(
            attempt_id=SENDER_ATTEMPT,
            workflow_id="triage",
            input_type="issue",
            input_number=NUMBER,
            title="t",
            body="b",
            fingerprint="f",
            base_revision=BASE,
            selection_actor=ORIGIN_ACTOR,
            selection_actor_id=ORIGIN_ACTOR_ID,
            selection_actor_type="User",
            selection_actor_at=ORIGIN_ACTOR_AT,
            identity_mode="dedicated",
        )
    )


def _finish_sender(tracker: FakeStepTracker, ledger: RunLedger) -> RelayRecord:
    """End the sender's ``completed`` round and return its Relay record."""
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=SENDER_ATTEMPT,
        target=FinalisationTarget(
            number=NUMBER, input_type="issue", selection_label="agent:triage"
        ),
        decision=WorkflowEnded(
            category="completed",
            reason="ended at end completed after result done of step work",
            ending_step="work",
            step_result="done",
            workflow_end="completed",
        ),
        end_labels_for={},
    )
    bodies = [c.body for c in tracker.comments if "kind=terminal" in c.body]
    assert bodies
    record = parse_relay_block(bodies[-1])
    assert record is not None
    assert (record.origin.actor, record.origin.actor_id) == (
        ORIGIN_ACTOR,
        ORIGIN_ACTOR_ID,
    )
    return record


def _claim_receiver(
    tracker: FakeStepTracker, ledger: RunLedger
) -> tuple[ConfirmedClaim, RelayRecord]:
    """Claim the sender's Relay through the real sweep (pickup lane first)."""
    receiver_record = full_effective_configuration(
        _receiver(), other_workflows=(_sender(),)
    )
    diagnostics: list[tuple[int, str]] = []
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        ClaimConfig(
            workflow_id="implement",
            input_type="issue",
            selection_label=SELECTION_LABEL,
            base_branch="main",
            agent_login=tracker.agent_login,
            agent_id=tracker.agent_id,
            effective_configuration=receiver_record,
        ),
        pickup=PickupConfig(
            workflow_id="implement",
            pickup_label=PICKUP_LABEL,
            limit=2,
            agent_login=tracker.agent_login,
            agent_id=tracker.agent_id,
            base_branch="main",
            effective_configuration=receiver_record,
            verify_remote=lambda offer: True,
        ),
        relay=RelayConfig(
            workflow_id="implement",
            relay_label=RELAY_LABEL,
            agent_login=tracker.agent_login,
            agent_id=tracker.agent_id,
            base_branch="main",
            effective_configuration=receiver_record,
        ),
        relay_diagnose=lambda issue, reason: diagnostics.append((issue, reason)),
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert diagnostics == []
    pin = ledger.get_attempt_pin(claimed.attempt_id)
    assert pin is not None
    # The relayed Attempt carries the Relay's originating authorisation,
    # never the Agent Identity that will write its terminal comment.
    assert pin.relay_source_attempt == SENDER_ATTEMPT
    assert (pin.selection_actor, pin.selection_actor_id) == (
        ORIGIN_ACTOR,
        ORIGIN_ACTOR_ID,
    )
    assert (pin.selection_actor_type, pin.selection_actor_at) == (
        "User",
        ORIGIN_ACTOR_AT,
    )
    assert pin.selection_actor != tracker.agent_login
    assert pin.selection_actor_id != tracker.agent_id
    bodies = [c.body for c in tracker.comments if "kind=terminal" in c.body]
    record = parse_relay_block(bodies[-1])
    assert record is not None
    return claimed, record


def _publish_receiver_round(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    monkeypatch: pytest.MonkeyPatch,
    attempt_id: str,
) -> RoundHandoffOffer:
    """Decide and publish the relayed Attempt's ``no-changes`` round live."""
    from coding_agent.worker import attempt_run

    ledger.open_step_execution(attempt_id, "work", 1)
    ledger.end_step_execution(
        attempt_id,
        "work",
        1,
        result="done",
        payload={},
        facts={"changed_files": ["src/a.py"]},
    )

    def _fake(**kwargs: Any) -> tuple[str | None, str | None, bool]:
        return WORK, WORK, True

    monkeypatch.setattr(attempt_run, "_read_live_remote_evidence", _fake)
    ref = "agent/" + attempt_id.replace("#", "-").replace("/", "-") + "-work"
    decided = _decide_live_handoff(
        ledger=ledger,
        workflow=_receiver(),
        result=WorkflowResult(
            attempt_id=attempt_id,
            outcome="unfinished",
            reason="ended at end unfinished after result no-changes of step publish",
            ending_step="publish",
            step_result="no-changes",
            workflow_end="unfinished",
            ended=True,
        ),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=ref,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(decided, RoundHandoffOffer)

    finalised = finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt_id,
        target=FinalisationTarget(
            number=NUMBER,
            input_type="issue",
            selection_label=SELECTION_LABEL,
        ),
        decision=WorkflowEnded(
            category="unfinished",
            reason="ended at end unfinished after result no-changes of step publish",
            ending_step="publish",
            step_result="no-changes",
            workflow_end="unfinished",
        ),
        end_labels_for={"unfinished": ("stale-unfinished",)},
        handoff=decided,
    )
    assert finalised.outcome == "unfinished"
    return decided


def _live_wire_offer(tracker: FakeStepTracker) -> RoundHandoffOffer:
    """The single live record parsed from the receiver's terminal comments."""
    bodies = [c.body for c in tracker.comments if "kind=terminal" in c.body]
    live = [
        parsed
        for body in bodies
        if (parsed := parse_handoff_block(body)) is not None
        and not parsed.exhausted
    ]
    assert len(live) == 1
    return live[0]


def _check_fresh_series(
    tracker: FakeStepTracker, decided: RoundHandoffOffer, relay: RelayRecord
) -> None:
    published = _live_wire_offer(tracker)
    # The wire-visible record is the decided offer, starting a new series.
    assert published == decided
    assert published.used == 0
    assert published.limit == 2
    assert published.exhausted is False
    assert published.pickup_label == PICKUP_LABEL
    # The portable authorisation is the Relay's origin, not the Agent Identity.
    assert (published.selection_actor, published.selection_actor_id) == (
        relay.origin.actor,
        relay.origin.actor_id,
    )
    assert (published.selection_actor_type, published.selection_actor_at) == (
        relay.origin.actor_type,
        relay.origin.actor_at,
    )
    assert published.selection_actor != tracker.agent_login
    assert published.selection_actor_id != tracker.agent_id
    # A live round replaces the configured end labels with the Pickup Label
    # and consumes the receiver's Relay Label.
    labels = tracker.inputs[NUMBER].labels
    assert PICKUP_LABEL in labels
    assert RELAY_LABEL not in labels
    assert "stale-unfinished" not in labels


def test_relayed_attempt_publishes_a_fresh_handoff_series_at_zero(
    tracker: FakeStepTracker, ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_sender(ledger)
    _finish_sender(tracker, ledger)

    claimed, relay = _claim_receiver(tracker, ledger)
    decided = _publish_receiver_round(tracker, ledger, monkeypatch, claimed.attempt_id)

    _check_fresh_series(tracker, decided, relay)


def test_relayed_attempt_starts_at_zero_after_an_exhausted_series(
    tracker: FakeStepTracker, ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prior exhausted series (with a different limit) is not inherited."""
    seed = RoundHandoffOffer(
        workflow_id="implement",
        issue=NUMBER,
        attempt="implement#7/9",
        work_commit="d" * 40,
        ref="agent/implement-7-9-work",
        base_revision=BASE,
        note_kind="hard",
        note="the exhausted series note",
        pickup_label=PICKUP_LABEL,
        used=3,
        limit=3,
        exhausted=True,
        exhaustion_reason="pickup-limit-reached",
    )
    tracker.comments.append(
        InputComment(
            comment_id=tracker._next_comment_id,
            body=render_terminal_comment(
                attempt_id="implement#7/9",
                outcome="unfinished",
                marker_text=terminal_marker_text("implement#7/9"),
                ending_step="publish",
                step_result="pushed",
                workflow_end="unfinished",
                handoff_section=render_handoff_section(seed),
            ),
            author_login=tracker.agent_login,
            author_id=tracker.agent_id,
        )
    )
    tracker._next_comment_id += 1

    # The sender's Relay terminal is the newest trusted terminal comment, and
    # the Pickup Label is absent, so the Pickup lane yields to the Relay lane.
    _open_sender(ledger)
    _finish_sender(tracker, ledger)
    assert PICKUP_LABEL not in tracker.inputs[NUMBER].labels

    claimed, relay = _claim_receiver(tracker, ledger)
    decided = _publish_receiver_round(tracker, ledger, monkeypatch, claimed.attempt_id)

    assert decided.limit == 2
    assert decided.limit != seed.limit
    _check_fresh_series(tracker, decided, relay)


def test_handoff_note_close_line_survives_every_line_ending() -> None:
    """#916: a `-->` line ends the block only where the parser splits.

    The parser reads with ``splitlines()``, so a `-->` line ending in
    ``\\r\\n``, ``\\r`` or U+2028 must be escaped on render like a
    ``\\n`` one; the receiver gets the whole note, every ending ``\\n``.
    """
    for ending in ("\n", "\r\n", "\r", "\u2028"):
        offer = RoundHandoffOffer(
            workflow_id="implement",
            issue=NUMBER,
            attempt="implement#7/1",
            work_commit=WORK,
            ref="agent/implement-7-1-work",
            base_revision=BASE,
            note_kind="hard",
            note=f"first line{ending}-->{ending}last line",
            pickup_label=PICKUP_LABEL,
            used=0,
            limit=2,
        )

        parsed = parse_handoff_block(render_handoff_block(offer))

        assert parsed is not None, f"line ending {ending!r}"
        assert parsed.note == "first line\n-->\nlast line", (
            f"line ending {ending!r}"
        )
