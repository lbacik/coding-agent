"""Live Round Handoff preparation from the Attempt run (contract §8).

Issue #612, acceptance bullet 3 (live wiring). The live finaliser builds
its preparation from the typed Workflow (enablement plus the taken Route's
annotation), the declared note document or the ledger's Execution
Summaries, the workspace HEAD, the Claim pin, the push receipt and the
remote read-back — then decides the offer or diagnostic through
:func:`decide_handoff` and settles it through :func:`finish_attempt`.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from coding_agent.ledger.store import AttemptPin, RunLedger
from coding_agent.runtime.ci_resume import CiResumeRecord
from coding_agent.runtime.graph.workflow_graph import WorkflowResult
from coding_agent.runtime.round_handoff import (
    HandoffAnnotation,
    HandoffAttempt,
    HandoffDiagnostic,
    HandoffRevision,
    LiveClaim,
    RoundHandoffOffer,
    build_live_preparation,
    decide_live_handoff,
)
from coding_agent.worker.attempt_run import (
    _decide_live_ci_resume,
    _decide_live_handoff,
    _live_push_evidence,
    _read_live_remote_evidence,
    _resolve_live_handoff_note,
)
from coding_agent.workflow.schema import (
    AttemptCeiling,
    CiResumeConfig,
    InputDecl,
    RoundHandoffAnnotation,
    RoundHandoffConfig,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

ATTEMPT = "implement#7/1"
NUMBER = 7
PINNED_LABEL = "agent:implement"
PICKUP_LABEL = "round-finished"
WORK = "a" * 40
BASE = "b" * 40
REF = "agent/implement-7-1-work"


def _workflow(
    *,
    enable_handoff: bool = True,
    kind: str | None = "hard",
    note: str | None = None,
) -> Workflow:
    annotation = (
        RoundHandoffAnnotation(kind=kind, note=note) if kind is not None else None
    )
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label=PINNED_LABEL),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="publish",
        defaults_routes={
            "error": RouteTarget(end="failed"),
        },
        steps={
            "publish": WorkflowStep(
                id="publish",
                agent=None,
                operation="commit-and-push",
                max_executions=1,
                routes={
                    "pushed": RouteTarget(end="unfinished", round_handoff=annotation),
                },
            ),
        },
        outcomes={"unfinished": ("stale-unfinished",)},
        round_handoff=(
            RoundHandoffConfig(max_automatic_pickups=2) if enable_handoff else None
        ),
    )


def _result(**overrides: Any) -> WorkflowResult:
    fields: dict[str, Any] = {
        "attempt_id": ATTEMPT,
        "outcome": "unfinished",
        "reason": "ended at end unfinished after result pushed of step publish",
        "ending_step": "publish",
        "step_result": "pushed",
        "workflow_end": "unfinished",
        "ended": True,
    }
    fields.update(overrides)
    return WorkflowResult(**fields)


def _pin(**overrides: Any) -> AttemptPin:
    fields: dict[str, Any] = {
        "attempt_id": ATTEMPT,
        "workflow_id": "implement",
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


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _open(ledger: RunLedger) -> None:
    ledger.open_attempt(ATTEMPT, effective_configuration={})


def _record_execution(
    ledger: RunLedger,
    *,
    step_id: str = "work",
    seq: int = 1,
    result: str = "done",
    payload: dict[str, object] | None = None,
    facts: dict[str, object] | None = None,
) -> None:
    ledger.open_step_execution(ATTEMPT, step_id, seq)
    ledger.end_step_execution(
        ATTEMPT,
        step_id,
        seq,
        result=result,
        payload=payload,
        facts=facts if facts is not None else {"changed_files": ["src/a.py"]},
    )


def _record_push_receipt(
    ledger: RunLedger,
    *,
    ref: str = REF,
    step_id: str = "publish",
    execution_number: int = 1,
    revision: str | None = WORK,
    remote_id: str | None = None,
) -> None:
    target: dict[str, object] = {
        "operation": "commit-and-push",
        "branch": ref,
    }
    if revision is not None:
        target["revision"] = revision
    ledger.record_step_effect_intent(
        ATTEMPT,
        step_id,
        execution_number,
        0,
        rendered_payload=f"commit-and-push {ATTEMPT}: push {revision} to {ref}",
        expected_target=target,
    )
    ledger.record_step_effect_receipt(
        ATTEMPT,
        step_id,
        execution_number,
        0,
        remote_id=remote_id if remote_id is not None else (revision or WORK),
    )


def _remote(
    monkeypatch: pytest.MonkeyPatch, *, work_sha: str | None = WORK, ancestor: bool = True
) -> None:
    from coding_agent.worker import attempt_run

    def _fake(**kwargs: Any) -> tuple[str | None, str | None, bool]:
        return WORK, work_sha, ancestor

    monkeypatch.setattr(attempt_run, "_read_live_remote_evidence", _fake)


def _claim_from_ledger(ledger: RunLedger) -> LiveClaim | None:
    try:
        pin = ledger.get_attempt_pin(ATTEMPT)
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


def _decide_via_module(
    ledger: RunLedger,
    workflow: Workflow,
    result: WorkflowResult,
    *,
    number: int = NUMBER,
    attempt_branch: str = REF,
    work_sha: str | None = WORK,
    ancestor: bool = True,
    calls: dict[str, int] | None = None,
) -> RoundHandoffOffer | HandoffDiagnostic | None:
    """Exercise the same live entry the Worker calls (§8)."""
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
        if calls is not None:
            calls["claim"] = calls.get("claim", 0) + 1
        return _claim_from_ledger(ledger)

    def resolve_note() -> str | None:
        if calls is not None:
            calls["note"] = calls.get("note", 0) + 1
        return _resolve_live_handoff_note(
            ledger=ledger,
            attempt_id=ATTEMPT,
            annotation_kind=annotation_kind,
            annotation_note=annotation_note,
            context=(result.reason,) if result.reason else (),
        )

    def push_evidence() -> tuple[bool, str | None]:
        if calls is not None:
            calls["push"] = calls.get("push", 0) + 1
        return _live_push_evidence(
            ledger=ledger, attempt_id=ATTEMPT, ref=attempt_branch
        )

    def read_remote(
        ref: str, base_revision: str | None
    ) -> tuple[str | None, str | None, bool]:
        if calls is not None:
            calls["remote"] = calls.get("remote", 0) + 1
        return WORK, work_sha, ancestor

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


# --- the pure preparation constructor --------------------------------------------------


def _preparation_kwargs(**overrides: Any) -> dict[str, Any]:
    """Group the flat publishing-path facts into the new parameter objects."""
    base: dict[str, Any] = {
        "workflow_id": "implement",
        "issue": NUMBER,
        "attempt": ATTEMPT,
        "outcome": "unfinished",
        "ending_step": "publish",
        "step_result": "pushed",
        "pickup_label": PICKUP_LABEL,
        "limit": 2,
        "annotation_kind": "hard",
        "note_text": "did the thing",
        "work_commit": WORK,
        "ref": REF,
        "base_revision": BASE,
        "push_landed": True,
        "remote_verified": True,
    }
    base.update(overrides)
    return {
        "attempt": HandoffAttempt(
            workflow_id=str(base["workflow_id"]),
            issue=int(base["issue"]),
            attempt=str(base["attempt"]),
            outcome=str(base["outcome"]),
            ending_step=str(base["ending_step"]),
            step_result=str(base["step_result"]),
        ),
        "annotation": HandoffAnnotation(
            pickup_label=base["pickup_label"],
            limit=base["limit"],
            annotation_kind=base["annotation_kind"],
            note_text=base["note_text"],
        ),
        "revision": HandoffRevision(
            work_commit=base["work_commit"],
            ref=base["ref"],
            base_revision=base["base_revision"],
            push_landed=bool(base["push_landed"]),
            remote_verified=bool(base["remote_verified"]),
        ),
    }


def test_live_preparation_needs_the_publishing_path() -> None:
    """Off the path there is no preparation and no diagnostic section."""

    assert build_live_preparation(**_preparation_kwargs()) is not None
    assert (
        build_live_preparation(**_preparation_kwargs(outcome="completed")) is None
    )
    assert (
        build_live_preparation(**_preparation_kwargs(pickup_label=None)) is None
    )
    assert build_live_preparation(**_preparation_kwargs(limit=None)) is None
    assert (
        build_live_preparation(**_preparation_kwargs(annotation_kind=None))
        is None
    )
    assert (
        build_live_preparation(**_preparation_kwargs(annotation_kind="soft"))
        is None
    )


# --- the note resolution ------------------------------------------------------------------


def test_ai_assisted_note_resolves_the_declared_document(ledger: RunLedger) -> None:
    """The published note is the declared Step Artifact, bounded with a pointer."""
    _open(ledger)
    _record_execution(
        ledger, step_id="note", result="ready", payload={"document": "the plan"}
    )

    note = _resolve_live_handoff_note(
        ledger=ledger,
        attempt_id=ATTEMPT,
        annotation_kind="ai-assisted",
        annotation_note="note.ready.document",
    )

    assert note == "the plan"


def test_ai_assisted_note_without_a_document_is_missing(ledger: RunLedger) -> None:
    """An unresolvable note reference is a missing note, never an empty offer."""
    _open(ledger)

    assert (
        _resolve_live_handoff_note(
            ledger=ledger,
            attempt_id=ATTEMPT,
            annotation_kind="ai-assisted",
            annotation_note="note.ready.document",
        )
        is None
    )
    assert (
        _resolve_live_handoff_note(
            ledger=ledger,
            attempt_id=ATTEMPT,
            annotation_kind="ai-assisted",
            annotation_note=None,
        )
        is None
    )


def test_hard_note_composes_execution_summaries(ledger: RunLedger) -> None:
    """The model-free note renders the ledger's available summaries."""
    _open(ledger)
    _record_execution(ledger)

    note = _resolve_live_handoff_note(
        ledger=ledger,
        attempt_id=ATTEMPT,
        annotation_kind="hard",
        annotation_note=None,
        context=["crossed hard at 90000 tokens"],
    )

    assert note is not None
    assert "src/a.py" in note
    assert "crossed hard" in note


def test_hard_note_without_content_is_missing(ledger: RunLedger) -> None:
    """No summaries and no context is a missing note."""
    _open(ledger)
    ledger.open_step_execution(ATTEMPT, "work", 1)
    ledger.end_step_execution(ATTEMPT, "work", 1, result="done", facts={})

    assert (
        _resolve_live_handoff_note(
            ledger=ledger,
            attempt_id=ATTEMPT,
            annotation_kind="hard",
            annotation_note=None,
        )
        is None
    )


# --- the push evidence ----------------------------------------------------------------------


def test_push_receipt_lands_the_revision(ledger: RunLedger) -> None:
    """The latest receipt for the Attempt branch is the landed revision."""
    _open(ledger)
    _record_push_receipt(ledger)

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        True,
        WORK,
    )


def test_push_evidence_ignores_other_branches(ledger: RunLedger) -> None:
    """A receipt for another ref is not this round's push."""
    _open(ledger)
    _record_push_receipt(ledger, ref="agent/other")

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        False,
        None,
    )


def test_no_receipt_is_no_push_evidence(ledger: RunLedger) -> None:
    """A clean-tree no-changes round records no receipt of its own."""
    _open(ledger)

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        False,
        None,
    )


def test_push_evidence_returns_last_push_regardless_of_step_names(
    ledger: RunLedger,
) -> None:
    """push-merge then push-fix: the later (fix) push is the landed revision."""
    _open(ledger)
    _record_push_receipt(ledger, step_id="push-merge", revision="1" * 40)
    _record_push_receipt(ledger, step_id="push-fix", revision="2" * 40)

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        True,
        "2" * 40,
    )


def test_push_evidence_returns_last_push_in_reversed_order(
    ledger: RunLedger,
) -> None:
    """push-fix then push-merge: the later (merge) push is the landed revision."""
    _open(ledger)
    _record_push_receipt(ledger, step_id="push-fix", revision="2" * 40)
    _record_push_receipt(ledger, step_id="push-merge", revision="1" * 40)

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        True,
        "1" * 40,
    )


def test_push_evidence_returns_second_execution_of_one_step(
    ledger: RunLedger,
) -> None:
    """One push step running twice: the second execution's SHA wins."""
    _open(ledger)
    _record_push_receipt(ledger, step_id="publish", execution_number=1, revision="1" * 40)
    _record_push_receipt(ledger, step_id="publish", execution_number=2, revision="2" * 40)

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        True,
        "2" * 40,
    )


def test_push_evidence_alternating_steps_returns_final_push(
    ledger: RunLedger,
) -> None:
    """push-merge#1, push-merge#2, push-fix#1: the final fix push wins."""
    _open(ledger)
    _record_push_receipt(
        ledger, step_id="push-merge", execution_number=1, revision="1" * 40
    )
    _record_push_receipt(
        ledger, step_id="push-merge", execution_number=2, revision="2" * 40
    )
    _record_push_receipt(
        ledger, step_id="push-fix", execution_number=1, revision="3" * 40
    )

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        True,
        "3" * 40,
    )


@pytest.mark.parametrize("revision", ["", None])
def test_push_evidence_falls_back_to_remote_id_without_revision(
    ledger: RunLedger, revision: str | None
) -> None:
    """A receipt with no usable revision falls back to its remote id."""
    _open(ledger)
    _record_push_receipt(ledger, revision=revision, remote_id="c" * 40)

    assert _live_push_evidence(ledger=ledger, attempt_id=ATTEMPT, ref=REF) == (
        True,
        "c" * 40,
    )


def test_ci_resume_offer_records_last_push_head(ledger: RunLedger) -> None:
    """Through the real ledger, the Resume Offer head is the last push."""
    _open(ledger)
    ledger.record_attempt_pin(
        _pin(input_type="pull-request", head_branch=REF, input_head="f" * 40)
    )
    _record_push_receipt(ledger, step_id="push-merge", revision="1" * 40)
    _record_push_receipt(ledger, step_id="push-fix", revision="2" * 40)
    workflow = Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="pull-request", label=PINNED_LABEL),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="ci",
        defaults_routes={"error": RouteTarget(end="failed")},
        steps={
            "ci": WorkflowStep(
                id="ci",
                operation="read-ci-status",
                max_executions=1,
                routes={"none": RouteTarget(end="unfinished")},
            ),
        },
        outcomes={"unfinished": ("ready-for-human",)},
        ci_resume=CiResumeConfig(
            max_resumes=2, label="ci-resume:merge", entry="ci"
        ),
    )
    result = _result(
        ending_step="ci", step_result="none", reason="ended at end unfinished"
    )

    record = _decide_live_ci_resume(
        ledger=ledger,
        workflow=workflow,
        result=result,
        number=NUMBER,
        attempt_branch=REF,
    )

    assert isinstance(record, CiResumeRecord)
    assert record.head_sha == "2" * 40


# --- the live decision through the Round Handoff interface ------------------------------------


def test_live_decision_offers_a_verified_hard_round(ledger: RunLedger) -> None:
    """The happy path carries the exact label and the pinned evidence."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _record_push_receipt(ledger)

    decided = _decide_via_module(
        ledger, _workflow(), _result(),
    )

    assert isinstance(decided, RoundHandoffOffer)
    assert decided.pickup_label == PICKUP_LABEL
    assert (decided.work_commit, decided.base_revision) == (WORK, BASE)
    assert decided.selection_actor_id == 123


def test_live_decision_stays_ordinary_off_the_path(ledger: RunLedger) -> None:
    """Disabled, unannotated and non-unfinished rounds stay ordinary."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _record_push_receipt(ledger)

    for workflow, result in [
        (_workflow(enable_handoff=False), _result()),
        (_workflow(kind=None), _result()),
        (
            _workflow(),
            _result(outcome="completed", ending_step="work", step_result="done"),
        ),
    ]:
        calls: dict[str, int] = {}
        assert (
            _decide_via_module(ledger, workflow, result, calls=calls) is None
        )
        assert calls == {}, calls


@pytest.mark.parametrize(
    "overrides",
    [
        {"pickup_label": None, "deployed_limit": None},
        {"ended": False},
        {"outcome": "completed"},
        {"route_end": None},
        {"route_end": "failed"},
        {"annotation_kind": None},
        {"annotation_kind": "soft"},
    ],
)
def test_live_decision_off_path_invokes_no_evidence_accessors(
    overrides: dict[str, Any],
) -> None:
    """An ending that cannot publish follows its ordinary path with no lookup."""

    def _boom() -> Any:
        raise AssertionError("evidence must not be read off the publishing path")

    def _boom_remote(ref: str, base: str | None) -> Any:
        raise AssertionError("remote must not be read off the publishing path")

    facts: dict[str, Any] = {
        "workflow_id": "implement",
        "issue": NUMBER,
        "attempt": ATTEMPT,
        "attempt_branch": REF,
        "outcome": "unfinished",
        "ended": True,
        "ending_step": "publish",
        "step_result": "pushed",
        "route_end": "unfinished",
        "annotation_kind": "hard",
        "pickup_label": PICKUP_LABEL,
        "deployed_limit": 2,
    }
    facts.update(overrides)
    decided = decide_live_handoff(
        workflow_id=facts["workflow_id"],
        issue=facts["issue"],
        attempt=facts["attempt"],
        attempt_branch=facts["attempt_branch"],
        outcome=facts["outcome"],
        ended=facts["ended"],
        ending_step=facts["ending_step"],
        step_result=facts["step_result"],
        route_end=facts["route_end"],
        annotation_kind=facts["annotation_kind"],
        pickup_label=facts["pickup_label"],
        deployed_limit=facts["deployed_limit"],
        read_claim=_boom,
        resolve_note=_boom,
        push_evidence=_boom,
        read_remote=_boom_remote,
    )
    assert decided is None


def test_live_decision_diagnoses_a_failed_push(ledger: RunLedger) -> None:
    """No receipt and no remote commit is a failed push with no pickup."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)

    decided = _decide_via_module(
        ledger, _workflow(), _result(), work_sha=None,
    )

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == "failed-push"


def test_live_decision_serving_remote_covers_a_missing_receipt(
    ledger: RunLedger,
) -> None:
    """A no-changes round the remote already serves still publishes."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)

    decided = _decide_via_module(
        ledger, _workflow(), _result(step_result="pushed"),
    )

    assert isinstance(decided, RoundHandoffOffer)


def test_live_decision_diagnoses_a_missing_note(ledger: RunLedger) -> None:
    """An unresolvable note document is a missing-note diagnostic."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_push_receipt(ledger)

    decided = _decide_via_module(
        ledger,
        _workflow(kind="ai-assisted", note="note.ready.document"),
        _result(),
    )

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == "missing-note"


def test_live_decision_diagnoses_an_unavailable_revision(ledger: RunLedger) -> None:
    """A remote serving another sha leaves an unavailable-revision diagnostic."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _record_push_receipt(ledger)

    decided = _decide_via_module(
        ledger, _workflow(), _result(), work_sha="c" * 40,
    )

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == "unavailable-revision"


def test_live_decision_without_a_pin_has_no_authorisation(ledger: RunLedger) -> None:
    """No Claim pin is missing authorisation, with ordinary labels."""
    _open(ledger)
    _record_execution(ledger)
    _record_push_receipt(ledger)

    decided = _decide_via_module(ledger, _workflow(), _result())

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == "missing-authorisation"


def test_live_decision_refuses_a_rebased_base(ledger: RunLedger) -> None:
    """A Base Revision outside the work history is unavailable."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _record_push_receipt(ledger)

    decided = _decide_via_module(
        ledger, _workflow(), _result(), ancestor=False,
    )

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == "unavailable-revision"


def test_worker_wiring_offers_a_verified_hard_round(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Worker's production wiring publishes the module's offer."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _record_push_receipt(ledger)
    _remote(monkeypatch)

    decided = _decide_live_handoff(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF,
        canonical_remote="https://example.com/o/r.git",
    )

    assert isinstance(decided, RoundHandoffOffer)
    assert decided.pickup_label == PICKUP_LABEL


def test_worker_wiring_stays_ordinary_without_a_remote_lookup(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off-path finalisation performs no remote ref lookup."""
    from coding_agent.worker import attempt_run as worker_attempt_run

    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _record_push_receipt(ledger)

    def _boom(**kwargs: Any) -> tuple[str | None, str | None, bool]:
        raise AssertionError("no remote lookup off the publishing path")

    monkeypatch.setattr(worker_attempt_run, "_read_live_remote_evidence", _boom)

    assert (
        _decide_live_handoff(
            ledger=ledger,
            workflow=_workflow(enable_handoff=False),
            result=_result(),
            number=NUMBER,
            workspace_path=Path("/nonexistent"),
            attempt_branch=REF,
            canonical_remote="https://example.com/o/r.git",
        )
        is None
    )


def test_worker_wiring_diagnoses_a_failed_push(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Worker's production wiring surfaces the module's diagnostic."""
    _open(ledger)
    ledger.record_attempt_pin(_pin())
    _record_execution(ledger)
    _remote(monkeypatch, work_sha=None)

    decided = _decide_live_handoff(
        ledger=ledger,
        workflow=_workflow(),
        result=_result(),
        number=NUMBER,
        workspace_path=Path("/nonexistent"),
        attempt_branch=REF,
        canonical_remote="https://example.com/o/r.git",
    )

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == "failed-push"


# --- the git read-back -------------------------------------------------------------------------------


def _git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"], cwd=path, check=True
    )
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "f.txt").write_text("hi\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "one"], cwd=path, check=True)
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True,
        check=True,
    )
    return completed.stdout.strip()


def test_remote_evidence_reads_the_workspace_head(tmp_path: Path) -> None:
    """The reader reports HEAD, a missing remote ref and a true ancestry."""
    repo = tmp_path / "ws"
    head = _git_repo(repo)

    work, remote_sha, ancestor = _read_live_remote_evidence(
        workspace_path=repo,
        canonical_remote="https://example.com/o/r.git",
        ref="agent/implement-7-1-work",
        base_revision=head,
        helper=None,
        redact=None,
    )

    assert work == head
    assert remote_sha is None
    assert ancestor is True


def test_remote_evidence_degrades_on_an_unreadable_tree(tmp_path: Path) -> None:
    """A missing checkout diagnoses the round instead of failing finalisation."""
    work, remote_sha, ancestor = _read_live_remote_evidence(
        workspace_path=tmp_path / "absent",
        canonical_remote="https://example.com/o/r.git",
        ref="agent/implement-7-1-work",
        base_revision=BASE,
        helper=None,
        redact=None,
    )

    assert (work, remote_sha, ancestor) == (None, None, False)
