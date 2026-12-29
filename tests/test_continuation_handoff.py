"""A Continuation's Round Handoff reuses the claimed ref and carries the counter (§17).

A Continuation ending on a publishing ``no-changes`` Route reuses the
incoming trusted offer's named ref where the remote still serves it at
exactly the workspace HEAD, and every Continuation offer carries the
claimed ``used + 1`` under the claimed limit — whichever Worker claimed
it, on its own state volume. A lost Claim or refused pickup consumes
nothing, terminal recovery replays the recorded decision, and a fresh
human-authorised Attempt starts a new series at zero.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.markers import claim_marker_text, terminal_marker_text

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    claim_comment_body,
    sweep_and_claim,
)
from coding_agent.inputs.pickup import (
    PickupConfig,
    attempt_pickup_claim,
    pickup_exclusion_reason,
    sweep_pickup,
)
from coding_agent.inputs.port import (
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.ledger.store import AttemptPin, RunLedger
from coding_agent.runtime.graph.workflow_graph import WorkflowResult
from coding_agent.runtime.round_handoff import (
    HandoffDiagnostic,
    LiveClaim,
    RoundHandoffOffer,
    decide_live_handoff,
    parse_handoff_block,
    render_handoff_section,
)
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
    render_terminal_comment,
)
from coding_agent.worker import attempt_run as attempt_run_module
from coding_agent.workflow.schema import (
    AttemptCeiling,
    InputDecl,
    RoundHandoffAnnotation,
    RoundHandoffConfig,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

WORKFLOW = "implement"
SELECTION_LABEL = "agent:implement"
PICKUP_LABEL = "round-finished"
CONFIGURED_UNFINISHED = ("stale-unfinished",)
NUMBER = 7
ONE = f"{WORKFLOW}#{NUMBER}/1"
TWO = f"{WORKFLOW}#{NUMBER}/2"
THREE = f"{WORKFLOW}#{NUMBER}/3"
FOUR = f"{WORKFLOW}#{NUMBER}/4"
WORK = "a" * 40
OTHER = "d" * 40
BASE = "b" * 40
TIP = "c" * 40
REF_ONE = "agent/implement-7-1-work"
REF_TWO = "agent/implement-7-2-work"
REF_THREE = "agent/implement-7-3-work"


def _workflow(*, limit: int = 2) -> Workflow:
    routes: dict[str, RouteTarget] = {
        "pushed": RouteTarget(
            end="unfinished", round_handoff=RoundHandoffAnnotation(kind="hard")
        ),
        "no-changes": RouteTarget(
            end="unfinished", round_handoff=RoundHandoffAnnotation(kind="hard")
        ),
    }
    return Workflow(
        id=WORKFLOW,
        model="sonnet",
        input=InputDecl(type="issue", label=SELECTION_LABEL),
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
        outcomes={"unfinished": CONFIGURED_UNFINISHED},
        round_handoff=RoundHandoffConfig(max_automatic_pickups=limit),
    )


def _result(attempt: str, step_result: str) -> WorkflowResult:
    return WorkflowResult(
        attempt_id=attempt,
        outcome="unfinished",
        reason=f"ended at end unfinished after result {step_result} of step publish",
        ending_step="publish",
        step_result=step_result,
        workflow_end="unfinished",
        ended=True,
    )


def _pin(attempt: str, **overrides: Any) -> AttemptPin:
    fields: dict[str, Any] = {
        "attempt_id": attempt,
        "workflow_id": WORKFLOW,
        "input_type": "issue",
        "input_number": NUMBER,
        "title": "Add a greeting",
        "body": "a body",
        "fingerprint": "fp",
        "base_revision": BASE,
        "base_tip": BASE,
        "input_head": None,
        "head_branch": None,
        "base_branch": "main",
        "selection_actor": "alice",
        "selection_actor_id": 123,
        "selection_actor_type": "User",
        "selection_actor_at": "2026-11-23T16:00:00+00:00",
        "identity_mode": "org-member",
    }
    fields.update(overrides)
    return AttemptPin(**fields)


def _offer(
    attempt: str, ref: str, *, used: int = 0, limit: int = 2, **overrides: object
) -> RoundHandoffOffer:
    fields: dict[str, object] = {
        "workflow_id": WORKFLOW,
        "issue": NUMBER,
        "attempt": attempt,
        "work_commit": WORK,
        "ref": ref,
        "base_revision": BASE,
        "note_kind": "hard",
        "note": "did the thing",
        "pickup_label": PICKUP_LABEL,
        "used": used,
        "limit": limit,
        "selection_actor": "human",
        "selection_actor_id": 7,
        "selection_actor_type": "User",
        "selection_actor_at": "2026-11-02T00:00:00Z",
    }
    fields.update(overrides)
    return RoundHandoffOffer(**fields)  # type: ignore[arg-type]


def _ledger(path: Path) -> RunLedger:
    return RunLedger(path / "run-ledger.sqlite3")


def _tracker() -> FakeStepTracker:
    fake = FakeStepTracker()
    fake.base_tip = TIP
    fake.inputs[NUMBER] = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(SELECTION_LABEL, PICKUP_LABEL),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    fake.labeled_events[(NUMBER, SELECTION_LABEL)] = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-11-02T00:00:00Z",
    )
    return fake


def _claim_config(tracker: FakeStepTracker) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": WORKFLOW}
    return ClaimConfig(
        workflow_id=WORKFLOW,
        input_type="issue",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=effective,
    )


def _pickup_config(tracker: FakeStepTracker, **overrides: object) -> PickupConfig:
    effective: Mapping[str, object] = {"workflow": WORKFLOW}
    fields: dict[str, object] = {
        "workflow_id": WORKFLOW,
        "pickup_label": PICKUP_LABEL,
        "limit": 2,
        "agent_login": tracker.agent_login,
        "agent_id": tracker.agent_id,
        "base_branch": "main",
        "effective_configuration": effective,
        "verify_remote": lambda offer: True,
    }
    fields.update(overrides)
    return PickupConfig(**fields)  # type: ignore[arg-type]


def _terminal_body(attempt: str, offer: RoundHandoffOffer | None) -> str:
    section = render_handoff_section(offer) if offer is not None else ""
    return render_terminal_comment(
        attempt_id=attempt,
        outcome="unfinished",
        marker_text=terminal_marker_text(attempt),
        ending_step="publish",
        step_result="pushed",
        workflow_end="unfinished",
        handoff_section=section,
    )


def _trusted_comment(
    tracker: FakeStepTracker, attempt: str, offer: RoundHandoffOffer | None
) -> InputComment:
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=_terminal_body(attempt, offer),
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _open(ledger: RunLedger, attempt: str, workflow: Workflow) -> None:
    ledger.open_attempt(
        attempt, effective_configuration=full_effective_configuration(workflow)
    )


def _record_execution(ledger: RunLedger, attempt: str) -> None:
    ledger.open_step_execution(attempt, "work", 1)
    ledger.end_step_execution(
        attempt,
        "work",
        1,
        result="done",
        payload={},
        facts={"changed_files": ["src/a.py"]},
    )


def _record_push_receipt(
    ledger: RunLedger, attempt: str, *, ref: str, revision: str
) -> None:
    ledger.record_step_effect_intent(
        attempt,
        "publish",
        1,
        0,
        rendered_payload=f"commit-and-push {attempt}: push {revision} to {ref}",
        expected_target={
            "operation": "commit-and-push",
            "branch": ref,
            "revision": revision,
        },
    )
    ledger.record_step_effect_receipt(attempt, "publish", 1, 0, remote_id=revision)


def _remote_for(
    monkeypatch: pytest.MonkeyPatch,
    mapping: Mapping[str, tuple[str | None, str | None, bool]],
    *,
    default: tuple[str | None, str | None, bool] = (WORK, None, True),
) -> None:
    """Fake the remote read-back per ref: HEAD, served sha, ancestry."""

    def _fake(**kwargs: Any) -> tuple[str | None, str | None, bool]:
        ref = kwargs.get("ref")
        assert isinstance(ref, str)
        return mapping.get(ref, default)

    monkeypatch.setattr(attempt_run_module, "_read_live_remote_evidence", _fake)


def _decide_via_module(
    *,
    ledger: RunLedger,
    workflow: Workflow,
    result: WorkflowResult,
    number: int = NUMBER,
    workspace_path: Path = Path("/nonexistent"),
    attempt_branch: str,
    canonical_remote: str = "https://example.com/o/r.git",
) -> RoundHandoffOffer | HandoffDiagnostic | None:
    """Exercise the same Round Handoff live entry the Worker calls (§8)."""
    from coding_agent.worker.attempt_run import (
        _live_push_evidence,
        _resolve_live_handoff_note,
    )

    step = workflow.steps.get(result.ending_step)
    route = step.routes.get(result.step_result) if step is not None else None
    route_end = route.end if route is not None else None
    annotation_kind = (
        route.round_handoff.kind
        if route is not None and route.round_handoff is not None
        else None
    )
    annotation_note = (
        route.round_handoff.note
        if route is not None and route.round_handoff is not None
        else None
    )
    enablement = workflow.round_handoff
    pickup_label = enablement.pickup_label if enablement is not None else None
    deployed_limit = (
        enablement.max_automatic_pickups if enablement is not None else None
    )

    def read_claim() -> LiveClaim | None:
        try:
            pin = ledger.get_attempt_pin(result.attempt_id)
        except Exception:
            return None
        if pin is None:
            return None
        return LiveClaim(
            base_revision=pin.base_revision,
            pickup_source_attempt=pin.pickup_source_attempt,
            pickup_ref=pin.pickup_ref,
            pickup_work_commit=pin.pickup_work_commit,
            pickup_used=pin.pickup_used,
            pickup_limit=pin.pickup_limit,
            selection_actor=pin.selection_actor,
            selection_actor_id=pin.selection_actor_id,
            selection_actor_type=pin.selection_actor_type,
            selection_actor_at=pin.selection_actor_at,
            identity_mode=pin.identity_mode,
        )

    def resolve_note() -> str | None:
        return _resolve_live_handoff_note(
            ledger=ledger,
            attempt_id=result.attempt_id,
            annotation_kind=annotation_kind,
            annotation_note=annotation_note,
            context=(result.reason,) if result.reason else (),
        )

    def push_evidence() -> tuple[bool, str | None]:
        return _live_push_evidence(
            ledger=ledger, attempt_id=result.attempt_id, ref=attempt_branch
        )

    def read_remote(
        ref: str, base_revision: str | None
    ) -> tuple[str | None, str | None, bool]:
        return attempt_run_module._read_live_remote_evidence(
            workspace_path=workspace_path,
            canonical_remote=canonical_remote,
            ref=ref,
            base_revision=base_revision,
            helper=None,
            redact=None,
        )

    return decide_live_handoff(
        workflow_id=workflow.id,
        issue=number,
        attempt=result.attempt_id,
        attempt_branch=attempt_branch,
        outcome=result.outcome,
        ended=result.ended,
        ending_step=result.ending_step,
        step_result=result.step_result,
        route_end=route_end,
        annotation_kind=annotation_kind,
        pickup_label=pickup_label,
        deployed_limit=deployed_limit,
        read_claim=read_claim,
        resolve_note=resolve_note,
        push_evidence=push_evidence,
        read_remote=read_remote,
    )


def _target() -> FinalisationTarget:
    return FinalisationTarget(
        number=NUMBER, input_type="issue", selection_label=SELECTION_LABEL
    )


def _decision(step_result: str) -> WorkflowEnded:
    return WorkflowEnded(
        category="unfinished",
        reason=f"ended at end unfinished after result {step_result} of step publish",
        ending_step="publish",
        step_result=step_result,
        workflow_end="unfinished",
    )


# --- the claimed facts behind the decision -------------------------------------------


def test_incomplete_claim_starts_a_fresh_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relayed Attempt or a Claim missing any pickup fact starts at zero (§17).

    Only a pickup Claim carrying all five facts counts as a Continuation;
    anything else decides through the module as a fresh series under the
    deployed limit, while the complete Claim advances the counter.
    """
    full: dict[str, Any] = {
        "pickup_source_attempt": ONE,
        "pickup_ref": REF_ONE,
        "pickup_work_commit": WORK,
        "pickup_used": 0,
        "pickup_limit": 2,
    }
    variants: list[dict[str, Any]] = [
        {},
        {"relay_source_attempt": "implement#7/0", "pickup_used": 0},
    ]
    for fact in (
        "pickup_source_attempt",
        "pickup_ref",
        "pickup_work_commit",
        "pickup_used",
        "pickup_limit",
    ):
        partial = dict(full)
        del partial[fact]
        variants.append(partial)

    ledger = _ledger(tmp_path)
    workflow = _workflow()
    _remote_for(monkeypatch, {REF_TWO: (WORK, WORK, True)})
    for index, overrides in enumerate(variants):
        attempt = f"{WORKFLOW}#{NUMBER}/{10 + index}"
        _open(ledger, attempt, workflow)
        ledger.record_attempt_pin(_pin(attempt, **overrides))
        _record_execution(ledger, attempt)
        _record_push_receipt(ledger, attempt, ref=REF_TWO, revision=WORK)

        decided = _decide_via_module(
            ledger=ledger,
            workflow=workflow,
            result=_result(attempt, "pushed"),
            number=NUMBER,
            workspace_path=Path("/nonexistent"),
            attempt_branch=REF_TWO,
            canonical_remote="https://example.com/o/r.git",
        )

        assert isinstance(decided, RoundHandoffOffer), overrides
        assert (decided.used, decided.limit) == (0, 2), overrides

    attempt = f"{WORKFLOW}#{NUMBER}/{10 + len(variants)}"
    _open(ledger, attempt, workflow)
    ledger.record_attempt_pin(_pin(attempt, **full))
    _record_execution(ledger, attempt)
    _record_push_receipt(ledger, attempt, ref=REF_TWO, revision=WORK)

    decided = _decide_via_module(
        ledger=ledger,
        workflow=workflow,
        result=_result(attempt, "pushed"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )

    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.used, decided.limit) == (1, 2)


# --- the clean Continuation on a second Worker's state volume ------------------------


def test_clean_continuation_reuses_inherited_ref_and_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean Continuation republishes the claimed ref, commit, base and used+1.

    Worker A publishes the first offer; Worker B, on its own state volume,
    claims the pickup and ends clean. Its offer names the incoming ref and
    commit with the counter carried forward — no new commit, no new branch —
    and Worker C picks that offer up at the same commit.
    """
    ledger_a = _ledger(tmp_path / "a")
    tracker = _tracker()
    workflow = _workflow()
    _open(ledger_a, ONE, workflow)
    ledger_a.record_attempt_pin(_pin(ONE))
    _record_execution(ledger_a, ONE)
    _record_push_receipt(ledger_a, ONE, ref=REF_ONE, revision=WORK)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})

    first = _decide_via_module(
        ledger=ledger_a,
        workflow=workflow,
        result=_result(ONE, "pushed"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_ONE,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(first, RoundHandoffOffer)
    assert (first.ref, first.work_commit, first.used, first.limit) == (
        REF_ONE,
        WORK,
        0,
        2,
    )
    finish_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger_a,
        attempt_id=ONE,
        target=_target(),
        decision=_decision("pushed"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=first,
        uncommitted_count=0,
    )

    ledger_b = _ledger(tmp_path / "b")
    claimed = sweep_pickup(
        tracker, tracker,
        ledger_b,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.attempt_id == TWO
    assert claimed.pickup_offer is not None
    assert claimed.pickup_offer.work_commit == WORK
    pin_b = ledger_b.get_attempt_pin(TWO)
    assert pin_b is not None
    assert pin_b.base_revision == BASE
    assert pin_b.pickup_source_attempt == ONE
    assert pin_b.pickup_ref == REF_ONE
    assert pin_b.pickup_work_commit == WORK
    assert (pin_b.pickup_used, pin_b.pickup_limit) == (0, 2)

    _record_execution(ledger_b, TWO)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    second = _decide_via_module(
        ledger=ledger_b,
        workflow=workflow,
        result=_result(TWO, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(second, RoundHandoffOffer)
    assert second.attempt == TWO
    assert (second.ref, second.work_commit, second.base_revision) == (
        REF_ONE,
        WORK,
        BASE,
    )
    assert (second.used, second.limit) == (1, 2)
    assert not second.exhausted

    finish_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger_b,
        attempt_id=TWO,
        target=_target(),
        decision=_decision("no-changes"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=second,
        uncommitted_count=0,
    )
    ledger_c = _ledger(tmp_path / "c")
    onward = sweep_pickup(
        tracker, tracker,
        ledger_c,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(onward, ConfirmedClaim)
    assert onward.attempt_id == THREE
    assert onward.pickup_offer is not None
    assert onward.pickup_offer.work_commit == WORK
    assert onward.pickup_offer.ref == REF_ONE
    pin_c = ledger_c.get_attempt_pin(THREE)
    assert pin_c is not None
    assert pin_c.base_revision == BASE
    assert (pin_c.pickup_used, pin_c.pickup_limit) == (1, 2)


def test_clean_continuation_diagnoses_a_lost_moved_or_unverifiable_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted ref, a moved ref or a lost Base Revision offers no pickup."""
    cases: dict[str, Mapping[str, tuple[str | None, str | None, bool]]] = {
        "deleted": {REF_ONE: (WORK, None, True)},
        "moved": {REF_ONE: (WORK, OTHER, True)},
        "unverifiable-base": {REF_ONE: (WORK, WORK, False)},
    }
    for name, mapping in cases.items():
        tracker = _tracker()
        _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE))
        ledger = _ledger(tmp_path / name)
        claimed = sweep_pickup(
            tracker, tracker,
            ledger,
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        assert isinstance(claimed, ConfirmedClaim), name
        _record_execution(ledger, claimed.attempt_id)
        _remote_for(monkeypatch, mapping)

        decided = _decide_via_module(
            ledger=ledger,
            workflow=_workflow(),
            result=_result(claimed.attempt_id, "no-changes"),
            number=NUMBER,
            workspace_path=Path("/nonexistent"),
            attempt_branch=REF_TWO,
            canonical_remote="https://example.com/o/r.git",
        )

        assert isinstance(decided, HandoffDiagnostic), name
        assert decided.reason == "unavailable-revision", name

    fresh = FakeStepTracker()
    fresh.inputs[NUMBER] = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(SELECTION_LABEL,),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    ledger = _ledger(tmp_path / "labels")
    _open(ledger, TWO, _workflow())
    ledger.record_attempt_pin(_pin(TWO))
    finish_attempt(
        inputs=fresh, code_host=fresh,
        ledger=ledger,
        attempt_id=TWO,
        target=_target(),
        decision=_decision("no-changes"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=HandoffDiagnostic(reason="unavailable-revision", detail="gone"),
        uncommitted_count=0,
    )
    assert PICKUP_LABEL not in fresh.inputs[NUMBER].labels
    assert CONFIGURED_UNFINISHED[0] in fresh.inputs[NUMBER].labels


def test_continuation_push_publishes_its_own_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New work on a Continuation publishes the new Attempt branch and commit."""
    tracker = _tracker()
    _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE))
    ledger = _ledger(tmp_path / "b")
    claimed = sweep_pickup(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    new_work = "e" * 40
    _record_execution(ledger, claimed.attempt_id)
    _record_push_receipt(ledger, claimed.attempt_id, ref=REF_TWO, revision=new_work)
    _remote_for(monkeypatch, {REF_TWO: (new_work, new_work, True)})

    decided = _decide_via_module(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(claimed.attempt_id, "pushed"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )

    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.ref, decided.work_commit, decided.base_revision) == (
        REF_TWO,
        new_work,
        BASE,
    )
    assert (decided.used, decided.limit) == (1, 2)


# --- the pickup ceiling across one series --------------------------------------------


def test_pickup_ceiling_bounds_one_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offers in one series read 0/2, 1/2 and an exhausted 2/2 with no pickup."""
    tracker = _tracker()
    workflow = _workflow(limit=2)
    ledger_a = _ledger(tmp_path / "a")
    _open(ledger_a, ONE, workflow)
    ledger_a.record_attempt_pin(_pin(ONE))
    _record_execution(ledger_a, ONE)
    _record_push_receipt(ledger_a, ONE, ref=REF_ONE, revision=WORK)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    first = _decide_via_module(
        ledger=ledger_a,
        workflow=workflow,
        result=_result(ONE, "pushed"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_ONE,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(first, RoundHandoffOffer)
    assert (first.used, first.limit, first.exhausted) == (0, 2, False)
    finish_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger_a,
        attempt_id=ONE,
        target=_target(),
        decision=_decision("pushed"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=first,
        uncommitted_count=0,
    )

    ledger_b = _ledger(tmp_path / "b")
    claimed_two = sweep_pickup(
        tracker, tracker,
        ledger_b,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed_two, ConfirmedClaim)
    _record_execution(ledger_b, TWO)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    second = _decide_via_module(
        ledger=ledger_b,
        workflow=workflow,
        result=_result(TWO, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(second, RoundHandoffOffer)
    assert (second.used, second.limit, second.exhausted) == (1, 2, False)
    finish_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger_b,
        attempt_id=TWO,
        target=_target(),
        decision=_decision("no-changes"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=second,
        uncommitted_count=0,
    )

    ledger_c = _ledger(tmp_path / "c")
    claimed_three = sweep_pickup(
        tracker, tracker,
        ledger_c,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed_three, ConfirmedClaim)
    _record_execution(ledger_c, THREE)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    third = _decide_via_module(
        ledger=ledger_c,
        workflow=workflow,
        result=_result(THREE, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_THREE,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(third, RoundHandoffOffer)
    assert (third.used, third.limit, third.exhausted) == (2, 2, True)
    assert third.exhaustion_reason == "pickup-limit-reached"
    assert (third.ref, third.work_commit, third.base_revision) == (
        REF_ONE,
        WORK,
        BASE,
    )

    fresh = FakeStepTracker()
    fresh.inputs[NUMBER] = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(SELECTION_LABEL,),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    finish_attempt(
        inputs=fresh, code_host=fresh,
        ledger=ledger_c,
        attempt_id=THREE,
        target=_target(),
        decision=_decision("no-changes"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=third,
        uncommitted_count=0,
    )
    assert PICKUP_LABEL not in fresh.inputs[NUMBER].labels
    assert CONFIGURED_UNFINISHED[0] in fresh.inputs[NUMBER].labels

    newest = parse_handoff_block(
        render_terminal_comment(
            attempt_id=THREE,
            outcome="unfinished",
            marker_text=terminal_marker_text(THREE),
            ending_step="publish",
            step_result="no-changes",
            workflow_end="unfinished",
            handoff_section=render_handoff_section(third),
        )
    )
    assert newest is not None
    signalled = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(SELECTION_LABEL, PICKUP_LABEL),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    assert (
        pickup_exclusion_reason(
            signalled,
            offer=newest,
            pickup_label=PICKUP_LABEL,
            blocker_open=False,
            claim_in_force=False,
        )
        == "pickup-exhausted"
    )
    ledger_d = _ledger(tmp_path / "d")
    _trusted_comment(tracker, THREE, third)
    assert (
        sweep_pickup(
            tracker, tracker,
            ledger_d,
            _claim_config(tracker),
            _pickup_config(tracker),
            identity_mode="dedicated",
        )
        is None
    )


# --- exactly-once counting ------------------------------------------------------------


def test_refused_pickup_consumes_no_pickup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused pickup records no pin, so the retry still carries used+1 once."""
    tracker = _tracker()
    _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE))
    ledger = _ledger(tmp_path / "b")

    refused = attempt_pickup_claim(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker, verify_remote=lambda offer: False),
        TrackedInput(
            number=NUMBER,
            input_type="issue",
            title="Add a greeting",
            body="a body",
            is_open=True,
            labels=(SELECTION_LABEL, PICKUP_LABEL),
            assignees=(),
            created_at="2026-11-02T00:00:00Z",
            author_login="human",
            author_id=7,
            merged=False,
        ),
        identity_mode="dedicated",
        offer=_offer(ONE, REF_ONE),
        source_comment=tracker.comments[-1],
    )

    assert isinstance(refused, ReleasedClaim)
    assert refused.reason == "pickup-unavailable"

    claimed = sweep_pickup(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    pin = ledger.get_attempt_pin(claimed.attempt_id)
    assert pin is not None
    assert (pin.pickup_used, pin.pickup_limit) == (0, 2)
    _record_execution(ledger, claimed.attempt_id)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    decided = _decide_via_module(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(claimed.attempt_id, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.used, decided.limit) == (1, 2)


def test_terminal_recovery_replays_counter_and_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered terminal write replays the same used/limit, ref and commit."""
    tracker = _tracker()
    _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE))
    ledger = _ledger(tmp_path / "b")
    claimed = sweep_pickup(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    _record_execution(ledger, claimed.attempt_id)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    decided = _decide_via_module(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(claimed.attempt_id, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(decided, RoundHandoffOffer)
    finish_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id=claimed.attempt_id,
        target=_target(),
        decision=_decision("no-changes"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=decided,
        uncommitted_count=0,
    )
    recorded = ledger.get_outcome(claimed.attempt_id)
    assert recorded is not None

    replayed = finish_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id=claimed.attempt_id,
        target=_target(),
        decision=_decision("no-changes"),
        end_labels_for={"unfinished": CONFIGURED_UNFINISHED},
        handoff=None,
        uncommitted_count=0,
    )
    assert replayed.outcome == "unfinished"
    again = ledger.get_outcome(claimed.attempt_id)
    assert again is not None
    assert again.terminal_comment_body == recorded.terminal_comment_body
    offer = parse_handoff_block(again.terminal_comment_body)
    assert offer is not None
    assert (offer.used, offer.limit) == (1, 2)
    assert (offer.ref, offer.work_commit, offer.base_revision) == (
        REF_ONE,
        WORK,
        BASE,
    )


def test_fresh_attempt_after_reset_starts_at_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A human-authorised Attempt after an exhausted series starts a new series."""
    ledger = _ledger(tmp_path / "a")
    tracker = _tracker()
    tracker.inputs[NUMBER] = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(SELECTION_LABEL,),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    claimed = sweep_and_claim(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        pickup=_pickup_config(tracker),
    )
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pickup_offer is None
    pin = ledger.get_attempt_pin(claimed.attempt_id)
    assert pin is not None
    assert pin.pickup_source_attempt is None

    _record_execution(ledger, claimed.attempt_id)
    _record_push_receipt(ledger, claimed.attempt_id, ref=REF_TWO, revision=OTHER)
    _remote_for(monkeypatch, {REF_TWO: (OTHER, OTHER, True)})
    decided = _decide_via_module(
        ledger=ledger,
        workflow=_workflow(limit=5),
        result=_result(claimed.attempt_id, "pushed"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.used, decided.limit) == (0, 5)
    assert (decided.ref, decided.work_commit) == (REF_TWO, OTHER)


def test_lost_claim_consumes_no_pickup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost race records no pin, so the retry still carries used+1 once."""
    tracker = _tracker()
    source = _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE))
    ledger = _ledger(tmp_path / "b")
    candidate = TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="Add a greeting",
        body="a body",
        is_open=True,
        labels=(SELECTION_LABEL, PICKUP_LABEL),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )
    rival = InputComment(
        comment_id=0,
        body=claim_comment_body(
            f"{WORKFLOW}#{NUMBER}/9",
            "rival-intent",
            claim_marker_text(f"{WORKFLOW}#{NUMBER}/9"),
        ),
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    real_list = tracker.list_comments
    injected = False

    def _racing_list(number: int, input_type: InputType) -> list[InputComment]:
        """A rival Claim lands between intake and the read-back, and wins."""
        nonlocal injected
        comments = real_list(number, input_type)
        if not injected and any(
            claim_marker_text(TWO) in comment.body for comment in comments
        ):
            injected = True
            return [*comments, rival]
        return comments

    tracker.list_comments = _racing_list  # type: ignore[method-assign]
    try:
        lost = attempt_pickup_claim(
            tracker, tracker,
            ledger,
            _claim_config(tracker),
            _pickup_config(tracker),
            candidate,
            identity_mode="dedicated",
            offer=_offer(ONE, REF_ONE),
            source_comment=source,
        )
    finally:
        tracker.list_comments = real_list  # type: ignore[method-assign]
    assert injected
    assert isinstance(lost, ReleasedClaim)
    assert lost.reason == "claim-lost"
    assert ledger.get_attempt_pin(TWO) is None

    claimed = sweep_pickup(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    pin = ledger.get_attempt_pin(claimed.attempt_id)
    assert pin is not None
    assert (pin.pickup_used, pin.pickup_limit) == (0, 2)
    _record_execution(ledger, claimed.attempt_id)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    decided = _decide_via_module(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(claimed.attempt_id, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.used, decided.limit) == (1, 2)


def test_continuation_keeps_claimed_limit_when_deployed_limit_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed deployed limit applies only to the next human-authorised series."""
    tracker = _tracker()
    _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE, used=0, limit=2))
    ledger = _ledger(tmp_path / "b")
    claimed = sweep_pickup(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    _record_execution(ledger, claimed.attempt_id)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})
    decided = _decide_via_module(
        ledger=ledger,
        workflow=_workflow(limit=5),
        result=_result(claimed.attempt_id, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )
    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.used, decided.limit) == (1, 2)
    assert (decided.ref, decided.work_commit) == (REF_ONE, WORK)


def test_worker_wiring_delegates_to_the_round_handoff_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Worker's production wiring publishes the module's offer."""
    from coding_agent.worker.attempt_run import _decide_live_handoff

    tracker = _tracker()
    _trusted_comment(tracker, ONE, _offer(ONE, REF_ONE))
    ledger = _ledger(tmp_path / "wiring")
    claimed = sweep_pickup(
        tracker, tracker,
        ledger,
        _claim_config(tracker),
        _pickup_config(tracker),
        identity_mode="dedicated",
    )
    assert isinstance(claimed, ConfirmedClaim)
    _record_execution(ledger, claimed.attempt_id)
    _remote_for(monkeypatch, {REF_ONE: (WORK, WORK, True)})

    decided = _decide_live_handoff(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(claimed.attempt_id, "no-changes"),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF_TWO,
        canonical_remote="https://example.com/o/r.git",
    )

    assert isinstance(decided, RoundHandoffOffer)
    assert (decided.used, decided.limit) == (1, 2)
