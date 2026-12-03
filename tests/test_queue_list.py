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

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    attempt_claim,
    sweep_and_claim,
)
from coding_agent.inputs.pickup import PickupConfig
from coding_agent.inputs.port import (
    CiActionsJob,
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.queue import (
    EligibleInput,
    TrackerUnavailable,
    list_eligible_inputs,
)
from coding_agent.inputs.relay import RelayConfig
from coding_agent.inputs.resume import ResumeConfig
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.ci_resume import CiResumeRecord, ResumeOriginAuthorisation
from coding_agent.runtime.relay import OriginAuthorisation, RelayRecord
from coding_agent.runtime.round_handoff import RoundHandoffOffer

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
    head = next((entry.number, entry.kind) for entry in enumeration.entries)
    assert head == (
        claimed.input_number,
        claimed.pin.input_type,
    )


# --- Lane fixtures -----------------------------------------------------------
#
# An issue worker reaches Claims through Pickup, Relay and Selection; a
# pull-request worker through Relay, CI Resume and Selection. The seeds
# below mirror the intake tests' trusted records so the enumeration reads
# exactly what the sweep would claim.

PICKUP_LABEL = "round-finished"
RELAY_LABEL = "triaged"
RESUME_LABEL = "resume:review"
WORK = "a" * 40
BASE = "b" * 40
TIP = "c" * 40
HEAD = "d" * 40


def _pickup_offer(number: int, attempt: str) -> RoundHandoffOffer:
    return RoundHandoffOffer(
        workflow_id="implement",
        issue=number,
        attempt=attempt,
        work_commit=WORK,
        ref=f"agent/implement-{number}-1-work",
        base_revision=BASE,
        note_kind="hard",
        note="did the thing",
        pickup_label=PICKUP_LABEL,
        used=0,
        limit=2,
        selection_actor="human",
        selection_actor_id=7,
        selection_actor_type="User",
        selection_actor_at="2026-11-01T00:00:00Z",
    )


def _post_pickup_offer(
    tracker: FakeStepTracker, number: int, attempt: str
) -> InputComment:
    from support.markers import terminal_marker_text

    from coding_agent.runtime.round_handoff import render_handoff_section
    from coding_agent.runtime.step_finalisation import render_terminal_comment

    offer = _pickup_offer(number, attempt)
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=render_terminal_comment(
            attempt_id=attempt,
            outcome="unfinished",
            marker_text=terminal_marker_text(attempt),
            ending_step="publish",
            step_result="pushed",
            workflow_end="unfinished",
            handoff_section=render_handoff_section(offer),
        ),
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _pickup_config(tracker: FakeStepTracker) -> PickupConfig:
    effective: Mapping[str, object] = {"workflow": "implement"}
    return PickupConfig(
        workflow_id="implement",
        pickup_label=PICKUP_LABEL,
        limit=2,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=effective,
    )


def _relay_effective() -> Mapping[str, object]:
    return {
        "workflow": {
            "id": "implement",
            "input": {"relay_label": RELAY_LABEL},
            "relay_sources": {"triage": ["completed"]},
        }
    }


def _relay_record(number: int, attempt: str) -> RelayRecord:
    return RelayRecord(
        source_attempt=attempt,
        source_workflow="triage",
        target_workflow="implement",
        issue=number,
        outcome="completed",
        relay_label=RELAY_LABEL,
        origin=OriginAuthorisation(
            actor="alice",
            actor_id=42,
            actor_type="User",
            actor_at="2026-11-01T00:00:00Z",
        ),
        identity_mode="dedicated",
    )


def _post_relay_record(
    tracker: FakeStepTracker, number: int, attempt: str
) -> InputComment:
    from support.markers import terminal_marker_text

    from coding_agent.runtime.relay import render_relay_section
    from coding_agent.runtime.step_finalisation import render_terminal_comment

    record = _relay_record(number, attempt)
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=render_terminal_comment(
            attempt_id=attempt,
            outcome="completed",
            marker_text=terminal_marker_text(attempt),
            ending_step="work",
            step_result="done",
            workflow_end="completed",
            handoff_section=render_relay_section(record),
        ),
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _relay_config(
    tracker: FakeStepTracker,
    effective: Mapping[str, object] | None = None,
) -> RelayConfig:
    return RelayConfig(
        workflow_id="implement",
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=dict(effective if effective is not None else _relay_effective()),
    )


def _issue_tracker() -> FakeStepTracker:
    """One tracker with a pickup, a relay and a selection candidate."""
    tracker = FakeStepTracker()
    tracker.inputs[9] = _issue(
        number=9,
        labels=(LABEL, PICKUP_LABEL),
        created_at="2026-11-02T00:00:00Z",
    )
    tracker.labeled_events[(9, LABEL)] = _human_event(9)
    _post_pickup_offer(tracker, 9, "implement#9/1")
    tracker.inputs[10] = _issue(
        number=10,
        labels=(RELAY_LABEL,),
        created_at="2026-11-03T00:00:00Z",
    )
    _post_relay_record(tracker, 10, "triage#10/1")
    tracker.inputs[12] = _issue(
        number=12,
        created_at="2026-11-04T00:00:00Z",
    )
    tracker.labeled_events[(12, LABEL)] = _human_event(12)
    return tracker


def test_queue_lists_pickup_relay_and_selection_in_claim_order(
    ledger: RunLedger,
) -> None:
    """Pickup, Relay and Selection list lane by lane in Claim order."""
    tracker = _issue_tracker()
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        pickup=_pickup_config(tracker),
        relay=_relay_config(tracker),
    )

    assert [(entry.number, entry.kind, entry.lane) for entry in enumeration.entries] == [
        (9, "issue", "pickup"),
        (10, "issue", "relay"),
        (12, "issue", "selection"),
    ]
    assert enumeration.count == 3
    assert enumeration.complete is True


def test_queue_pickup_wins_over_selection_on_the_same_issue(
    ledger: RunLedger,
) -> None:
    """An input eligible in two lanes lists once, under the first lane."""
    tracker = _issue_tracker()
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        pickup=_pickup_config(tracker),
        relay=_relay_config(tracker),
    )

    assert [entry.number for entry in enumeration.entries].count(9) == 1
    assert enumeration.entries[0].lane == "pickup"
    assert enumeration.count == len(enumeration.entries)


def test_queue_pickup_skips_remote_verification(
    ledger: RunLedger,
) -> None:
    """The enumeration never fetches the target mirror (§7.7)."""
    tracker = _issue_tracker()
    calls: list[RoundHandoffOffer] = []
    config = _pickup_config(tracker)
    def _record_verify(offer: RoundHandoffOffer) -> bool:
        calls.append(offer)
        return True

    object.__setattr__(config, "verify_remote", _record_verify)

    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        pickup=config,
        relay=_relay_config(tracker),
    )

    assert calls == []
    assert enumeration.entries[0] == EligibleInput(number=9, kind="issue", lane="pickup")


def test_queue_first_entry_is_what_the_pickup_sweep_would_claim(
    ledger: RunLedger,
) -> None:
    """With lanes configured, the sweep claims the enumeration's head."""
    tracker = _issue_tracker()
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        pickup=_pickup_config(tracker),
        relay=_relay_config(tracker),
    )
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        pickup=_pickup_config(tracker),
        relay=_relay_config(tracker),
    )

    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.input_number == enumeration.entries[0].number == 9


# --- CI Resume lane (pull-request worker) ------------------------------------


def _resume_effective() -> Mapping[str, object]:
    return {
        "workflow": {
            "id": "review",
            "input": {"label": "agent:review"},
            "ci_resume": {"label": RESUME_LABEL, "max_resumes": 2, "entry": "ci"},
        }
    }


def _resume_record(number: int, attempt: str) -> CiResumeRecord:
    return CiResumeRecord(
        source_attempt=attempt,
        workflow="review",
        pull_request=number,
        head_sha=HEAD,
        resume_label=RESUME_LABEL,
        origin=ResumeOriginAuthorisation(
            actor="alice",
            actor_id=42,
            actor_type="User",
            actor_at="2026-11-01T00:00:00Z",
        ),
        used=0,
        limit=2,
        identity_mode="dedicated",
    )


def _post_resume_record(
    tracker: FakeStepTracker, number: int, attempt: str
) -> InputComment:
    from support.markers import terminal_marker_text

    from coding_agent.runtime.ci_resume import render_ci_resume_section
    from coding_agent.runtime.step_finalisation import render_terminal_comment

    record = _resume_record(number, attempt)
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=render_terminal_comment(
            attempt_id=attempt,
            outcome="unfinished",
            marker_text=terminal_marker_text(attempt),
            ending_step="ci",
            step_result="pending",
            workflow_end="unfinished",
            handoff_section=render_ci_resume_section(record),
        ),
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _resume_config(
    tracker: FakeStepTracker,
    effective: Mapping[str, object] | None = None,
) -> ResumeConfig:
    return ResumeConfig(
        workflow_id="review",
        resume_label=RESUME_LABEL,
        entry="ci",
        limit=2,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=dict(
            effective if effective is not None else _resume_effective()
        ),
    )


def _pull_request(
    *,
    number: int,
    labels: tuple[str, ...] = (),
    head_sha: str = HEAD,
    created_at: str = "2026-11-02T00:00:00Z",
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="pull-request",
        title="Fix the bug",
        body="a body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at=created_at,
        author_login="human",
        author_id=7,
        head_sha=head_sha,
        head_branch="fix-branch",
        base_branch="main",
    )


def _review_config(tracker: FakeStepTracker) -> ClaimConfig:
    effective: Mapping[str, object] = dict(_resume_effective())
    return ClaimConfig(
        workflow_id="review",
        input_type="pull-request",
        selection_label="agent:review",
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=effective,
    )


def _review_tracker() -> FakeStepTracker:
    """One tracker with a CI Resume and a selection pull request."""
    tracker = FakeStepTracker()
    tracker.base_tip = TIP
    tracker.inputs[11] = _pull_request(number=11, labels=(RESUME_LABEL,))
    tracker.ci_jobs = [
        CiActionsJob(
            job_id=1,
            run_id=11,
            workflow_name="ci",
            job_name="test",
            status="completed",
            conclusion="success",
            head_sha=HEAD,
            details_url="https://example.test/run/11",
        )
    ]
    _post_resume_record(tracker, 11, "review#11/1")
    tracker.inputs[13] = _pull_request(
        number=13, labels=("agent:review",), created_at="2026-11-04T00:00:00Z"
    )
    tracker.labeled_events[(13, "agent:review")] = LabeledEvent(
        label="agent:review",
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-11-04T00:00:00Z",
    )
    return tracker


def test_queue_lists_resume_before_selection_for_pull_requests(
    ledger: RunLedger,
) -> None:
    """A pull-request worker lists resume candidates before selection."""
    tracker = _review_tracker()
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _review_config(tracker),
        resume=_resume_config(tracker),
    )

    assert [(entry.number, entry.kind, entry.lane) for entry in enumeration.entries] == [
        (11, "pull_request", "resume"),
        (13, "pull_request", "selection"),
    ]
    assert enumeration.count == 2
    assert enumeration.complete is True


def test_queue_first_entry_is_what_the_resume_sweep_would_claim(
    ledger: RunLedger,
) -> None:
    """The resume sweep claims the enumeration's head."""
    tracker = _review_tracker()
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _review_config(tracker),
        resume=_resume_config(tracker),
    )
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _review_config(tracker),
        merge_base_resolver=lambda _head, _tip: TIP,
        resume=_resume_config(tracker),
    )

    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.input_number == enumeration.entries[0].number == 11


# --- What the count ignores ---------------------------------------------------
#
# The count looks only at each item's own eligibility (§7.7): Intake closed,
# an unfinished Attempt and a pending ``next issue`` change nothing, while
# an item held by a Claim in force is excluded.


def _commit(
    ledger: RunLedger,
    *,
    request_id: str,
    kind: str,
    issue: int | None = None,
) -> None:
    from coding_agent.operator import commands as operator_commands

    connection = operator_commands.open_ledger_connection(
        ledger.path, timeout_seconds=2.0
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if kind == "next":
                assert issue is not None
                record, _replayed, error = operator_commands.commit_next(
                    connection,
                    request_id=request_id,
                    expect_repo=REPO,
                    target_repository=REPO,
                    issue_number=issue,
                )
            elif kind == "stop":
                record, _replayed, error = operator_commands.commit_stop(
                    connection,
                    request_id=request_id,
                    expect_repo=REPO,
                    target_repository=REPO,
                )
            else:
                raise AssertionError(f"unknown command kind {kind!r}")
            assert error is None
            assert record is not None
            connection.commit()
            try:
                from coding_agent.operator.runlog import flush_pending_events

                flush_pending_events(connection)
            except Exception:
                pass
        except Exception:
            try:
                connection.rollback()
            except Exception:
                pass
            raise
    finally:
        connection.close()


def _count(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    config: ClaimConfig | None = None,
    **lanes: object,
) -> int:
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        config if config is not None else _config(tracker),
        **lanes,  # type: ignore[arg-type]
    )
    return enumeration.count


def test_queue_count_ignores_closed_intake_unfinished_attempt_and_next_issue(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """Intake state, Attempts and priorities never change the count."""
    before = _count(tracker, ledger)
    assert before == 2

    _commit(ledger, request_id="req-stop-1", kind="stop")
    assert ledger.intake_is_open() is False
    assert _count(tracker, ledger) == before

    ledger.open_attempt(
        "implement#42/1", effective_configuration={"workflow": "implement"}
    )
    assert ledger.has_unfinished_attempt() is True
    assert _count(tracker, ledger) == before

    _commit(ledger, request_id="req-next-1", kind="next", issue=41)
    assert ledger.pending_next_command() is not None
    assert _count(tracker, ledger) == before
    # Nothing was settled by the read.
    assert ledger.pending_next_command() is not None


def test_queue_excludes_the_item_a_claim_holds(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """An item held by a Claim in force is not an Eligible Input."""
    claimed = attempt_claim(
        tracker, tracker, ledger, _config(tracker), tracker.inputs[40],
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)

    enumeration = list_eligible_inputs(tracker, tracker, ledger, _config(tracker))

    # The fake tracker lists every input's comments together, so the one
    # in-force Claim Comment reads as holding every candidate here; a real
    # tracker scopes comments per input and only the held item is excluded.
    assert 40 not in [entry.number for entry in enumeration.entries]


# --- Queue Read edge semantics (§7.7) -----------------------------------------
#
# The producer budget, pagination cuts, tracker failures, prefetching and
# side-effect freedom all live at this seam so the listener and agentctl
# layers can rely on them.


def test_queue_pagination_cut_marks_incomplete_with_partial_count(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """A cut pagination answers ``complete: false`` with what was seen."""
    tracker.queue_pagination_truncated = True
    enumeration = list_eligible_inputs(tracker, tracker, ledger, _config(tracker))
    assert enumeration.complete is False
    assert enumeration.count == len(enumeration.entries) == 2
    assert [entry.number for entry in enumeration.entries] == [40, 41]


def test_queue_expired_budget_marks_incomplete_without_listing(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """An already-expired budget answers empty and incomplete, never zero-count."""
    import time

    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        deadline=time.monotonic() - 1.0,
    )
    assert enumeration.complete is False
    assert enumeration.entries == ()
    assert enumeration.count == 0


def test_queue_tracker_unreachable_raises_instead_of_zero_count(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """A tracker that cannot be read raises, never a zero count."""
    tracker.fail_on = "list_issue_candidates"
    tracker.fail_with = RuntimeError("boom")
    try:
        list_eligible_inputs(tracker, tracker, ledger, _config(tracker))
    except TrackerUnavailable as exc:
        assert exc.reason == "tracker_unreachable"
    else:
        raise AssertionError("expected TrackerUnavailable")


def test_queue_credential_and_rate_limit_reasons(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """Credential and rate-limit failures map to their ``unavailable`` reasons."""
    from coding_agent.inputs.errors import CredentialFailure, RateLimitExhausted

    tracker.fail_on = "fetch_repository_owner_id"
    tracker.fail_with = CredentialFailure("GET", "/user")
    try:
        list_eligible_inputs(tracker, tracker, ledger, _config(tracker))
    except TrackerUnavailable as exc:
        assert exc.reason == "credentials_missing"
    else:
        raise AssertionError("expected TrackerUnavailable")

    tracker2 = FakeStepTracker()
    tracker2.inputs[40] = _issue(number=40, created_at="2026-09-01T00:00:00Z")
    tracker2.labeled_events[(40, LABEL)] = _human_event(40)
    tracker2.fail_on = "fetch_agent_identity"
    tracker2.fail_with = RateLimitExhausted("GET", "/user", 429, attempts=3, waited_seconds=1.0)
    try:
        list_eligible_inputs(tracker2, tracker2, ledger, _config(tracker2))
    except TrackerUnavailable as exc:
        assert exc.reason == "rate_limited"
    else:
        raise AssertionError("expected TrackerUnavailable")


def test_queue_fetches_open_pr_list_once_per_read(
    ledger: RunLedger,
) -> None:
    """Within one read the open-PR scan hits the code host exactly once."""
    import dataclasses

    fake = FakeStepTracker()
    for number in (40, 41, 42):
        fake.inputs[number] = _issue(number=number)
        fake.labeled_events[(number, LABEL)] = _human_event(number)
    config = _config(fake)
    config = dataclasses.replace(config, skip_open_agent_pr=True)
    enumeration = list_eligible_inputs(fake, fake, ledger, config, identity_mode="dedicated")
    assert enumeration.count == 3
    assert fake.call_names().count("list_open_pull_requests") == 1


def test_queue_read_has_no_side_effects(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """The read writes nothing: no ledger Claim, no comment, no assignment."""
    comments_before = len(tracker.comments)
    calls_before = list(tracker.call_names())
    pending_before = ledger.pending_next_command()
    enumeration = list_eligible_inputs(
        tracker, tracker, ledger, _config(tracker), identity_mode="dedicated"
    )
    assert enumeration.count == 2
    assert len(tracker.comments) == comments_before
    assert ledger.pending_next_command() == pending_before
    assert ledger.has_unfinished_attempt() is False
    writes = {
        "assign_input",
        "unassign_input",
        "post_claim_comment",
        "delete_claim_comment",
    }
    assert not (set(tracker.call_names()[len(calls_before):]) & writes)


def test_queue_pickup_never_calls_remote_verifier(
    ledger: RunLedger,
) -> None:
    """Pickup eligibility counts a Round Handoff without the mirror fetch."""
    import dataclasses

    tracker = FakeStepTracker()
    tracker.inputs[50] = _issue(number=50, labels=(LABEL, PICKUP_LABEL))
    tracker.labeled_events[(50, LABEL)] = _human_event(50)
    _post_pickup_offer(tracker, 50, "implement#50/1")
    pickup = _pickup_config(tracker)
    calls: list[str] = []

    def _verifier(_offer: object) -> bool:
        calls.append("verify")
        return False

    pickup = dataclasses.replace(pickup, verify_remote=_verifier)
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        pickup=pickup,
        identity_mode="dedicated",
    )
    assert [entry.number for entry in enumeration.entries] == [50]
    assert calls == []


def test_queue_first_entry_is_what_the_relay_sweep_would_claim(
    ledger: RunLedger,
) -> None:
    """The relay sweep claims the enumeration's head for the relay lane."""
    from coding_agent.inputs.relay import sweep_relay

    tracker = FakeStepTracker()
    tracker.inputs[60] = _issue(number=60, labels=(RELAY_LABEL,))
    tracker.labeled_events[(60, RELAY_LABEL)] = _human_event(60, label=RELAY_LABEL)
    tracker.inputs[61] = _issue(number=61, labels=(RELAY_LABEL,))
    tracker.labeled_events[(61, RELAY_LABEL)] = _human_event(61, label=RELAY_LABEL)
    _post_relay_record(tracker, 60, "triage#60/1")
    _post_relay_record(tracker, 61, "triage#61/1")
    relay = _relay_config(tracker)
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        relay=relay,
        identity_mode="dedicated",
    )
    assert [entry.lane for entry in enumeration.entries] == ["relay", "relay"]
    claimed = sweep_relay(
        tracker,
        tracker,
        ledger,
        _config(tracker),
        relay,
        identity_mode="dedicated",
    )
    assert claimed is not None
    assert claimed.input_number == enumeration.entries[0].number


def test_queue_result_validates_against_contract_schema(
    tracker: FakeStepTracker, ledger: RunLedger
) -> None:
    """The QueueList built from the enumeration validates upstream."""
    from coding_agent.conformance.schemas import validate_result

    enumeration = list_eligible_inputs(
        tracker, tracker, ledger, _config(tracker), identity_mode="dedicated"
    )
    result = {
        "items": [
            {
                "repository": REPO,
                "kind": entry.kind,
                "number": entry.number,
                "lane": entry.lane,
            }
            for entry in enumeration.entries
        ],
        "count": {"value": enumeration.count, "unit": "count", "basis": "measured"},
        "complete": enumeration.complete,
        "observed_at": "2026-11-06T08:00:00Z",
    }
    assert validate_result("queue-list", result) == []
    try:
        from agent_operator_contract import documents as upstream

        assert upstream.validate_queue_list(result) == []
    except ImportError:
        pytest.skip("agent-operator-contract documents not installed")
