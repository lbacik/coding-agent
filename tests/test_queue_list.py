"""Operator contract 1.3: ``queue list`` reads every Eligible Input (#799).

Contract: agent-operator-contract major 1 ``v1.3.0`` §7.7 (the Queue
Count and the tracker items behind it). The producer speaks contract
``1.3`` and a running Worker answers ``queue list`` with the Queue Count
— every Eligible Input across the Pickup, Relay, CI Resume and Selection
lanes, in the order the Worker would open Claims — from one read-only
enumeration shared with the Claim path.

These tests drive the enumeration through its public seam
(:func:`coding_agent.inputs.queue.list_eligible_inputs`) over the
existing fake tracker, so listing and claiming cannot drift apart: the
guards are the Worker's own, the sweep claims from the same enumeration,
and a tracker that cannot be read answers ``unavailable`` with its
reason, never a zero count.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent.inputs.claim import ClaimConfig, ConfirmedClaim, sweep_and_claim
from coding_agent.inputs.port import InputType, LabeledEvent, TrackedInput
from coding_agent.inputs.queue import TrackerUnavailable, list_eligible_inputs
from coding_agent.ledger.store import RunLedger

LABEL = "agent:implement"
REPO = "octocat/sandbox"


def _issue(
    *,
    number: int = 42,
    labels: tuple[str, ...] = (LABEL,),
    assignees: tuple[str, ...] = (),
    is_open: bool = True,
    created_at: str = "2026-10-01T00:00:00Z",
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=f"Add a greeting {number}",
        body="a body",
        is_open=is_open,
        labels=labels,
        assignees=assignees,
        created_at=created_at,
        author_login="human",
        author_id=7,
    )


def _human_event(number: int, label: str = LABEL) -> LabeledEvent:
    return LabeledEvent(
        label=label,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )


def _config(
    tracker: FakeStepTracker,
    *,
    input_type: InputType = "issue",
    label: str = LABEL,
) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": "implement"}
    return ClaimConfig(
        workflow_id="implement",
        input_type=input_type,
        selection_label=label,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=effective,
    )


@pytest.fixture
def ledger(tmp_path: Path) -> RunLedger:
    """A fresh Run Ledger per test."""
    return RunLedger(tmp_path / "ledger.db")


@pytest.fixture
def tracker() -> FakeStepTracker:
    """A dedicated-identity fake tracker with two labelled issues."""
    fake = FakeStepTracker()
    fake.inputs[40] = _issue(number=40, created_at="2026-09-01T00:00:00Z")
    fake.inputs[41] = _issue(number=41, created_at="2026-10-01T00:00:00Z")
    fake.labeled_events[(40, LABEL)] = _human_event(40)
    fake.labeled_events[(41, LABEL)] = _human_event(41)
    return fake


def test_selection_lists_eligible_inputs_in_claim_order(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """Eligible selection inputs list in the order the sweep would claim."""
    enumeration = list_eligible_inputs(tracker, tracker, ledger, _config(tracker))

    assert [(entry.number, entry.kind, entry.lane) for entry in enumeration.entries] == [
        (40, "issue", "selection"),
        (41, "issue", "selection"),
    ]
    assert enumeration.count == 2
    assert enumeration.complete is True


def test_selection_excludes_guarded_inputs(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """Closed, assigned and blocked candidates are not Eligible Inputs."""
    tracker.inputs[42] = _issue(number=42, is_open=False)
    tracker.labeled_events[(42, LABEL)] = _human_event(42)
    tracker.inputs[43] = _issue(number=43, assignees=("someone",))
    tracker.labeled_events[(43, LABEL)] = _human_event(43)
    tracker.inputs[44] = _issue(number=44)
    tracker.labeled_events[(44, LABEL)] = _human_event(44)
    tracker.blockers_open[44] = True

    enumeration = list_eligible_inputs(tracker, tracker, ledger, _config(tracker))

    assert [entry.number for entry in enumeration.entries] == [40, 41]
    assert enumeration.count == 2
    assert enumeration.complete is True


def test_queue_first_entry_is_what_the_sweep_would_claim(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """``queue list``'s first item is what the sweep would claim."""
    enumeration = list_eligible_inputs(tracker, tracker, ledger, _config(tracker))
    claimed = sweep_and_claim(tracker, tracker, ledger, _config(tracker))

    assert isinstance(claimed, ConfirmedClaim)
    assert [(entry.number, entry.kind) for entry in enumeration.entries][0] == (
        claimed.candidate.number,
        claimed.candidate.input_type,
    )
