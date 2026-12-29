"""The Run Ledger's shared vocabulary: frozen record dataclasses and row decoders.

Contract: ``docs/contract/mvp-runtime-contract.md`` §5 (the Fingerprint
travels with the Effective Configuration), §13 (the write sequence),
§14 ("Recording before publishing"), §17 ("Storage": one SQLite file on
the state volume) and the step-workflow contract §13.2 (matrix rows
REC-1, REC-2, REC-4) and §11.4 (matrix rows LIM-7, LIM-8).

This module depends on neither :mod:`coding_agent.ledger.store` nor
:mod:`coding_agent.ledger.queries` (nor ``reader``/``offline``): it owns
the record types both the writer and the single-query readers share, so
the store and the query modules import from here at module level with no
import cycle. It may depend only on the standard library and the same
low-level value types the records already use (the runtime
ceilings/budgets types behind :class:`BudgetSnapshot`).

MVP row ids: REC-OUT-1, REC-OUT-2, C-GRF-1, L3-DEL-19, L3-DEL-20,
L3-ERR-9, L3-ERR-10, P-DEL-1, P-DEL-10, L3-IMP-7, L3-ERR-11.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from coding_agent.runtime.ceilings import LoopCeilings, OriginCell, UsageTotals

__all__ = [
    "AdmissionHoldRecord",
    "AttemptPin",
    "AttemptRecord",
    "BudgetSnapshot",
    "LedgerRecord",
    "MergePending",
    "OutcomeRecord",
    "PinnedCommentSet",
    "StepEffectRecord",
    "StepExecutionRecord",
    "StepTransitionRecord",
    "admission_hold_from_row",
    "attempt_from_row",
    "outcome_from_row",
    "step_effect_from_row",
    "step_execution_from_row",
    "step_transition_from_row",
]


@dataclass(frozen=True)
class BudgetSnapshot:
    """The Attempt-wide meter values at one observable ledger boundary."""

    elapsed_seconds: float
    usage: UsageTotals
    context: dict[str, Any] | None = None
    """The main conversation's context (``used``/``peak``/``estimate``/
    ``conversation``) with its cache counters (``cache_read``/``cache_input``/
    ``responses_without_usage``) for the operator snapshot, if tracked.

    ``None`` where the flusher tracks no context (older call sites): the
    snapshot then reads the context figures ``unavailable``. ``Any`` values
    keep the payload JSON-shaped without importing the budgets layer.
    """
    by_origin: dict[str, OriginCell] | None = None
    """The Attempt spend per Usage Origin (``main``/``subagent``).

    ``None`` where per-origin tracking is disabled — the last flush carried
    no ``by_origin`` (an archived ledger) — so later flushes carry none and
    per-origin figures stay ``unavailable``.
    """

    def remaining(self, ceilings: LoopCeilings) -> dict[str, float | int | None]:
        """Return remaining capacity without inventing a limit for an unset meter."""
        return {
            "wall_clock_seconds": (
                max(0.0, ceilings.max_wall_clock_seconds - self.elapsed_seconds)
                if ceilings.max_wall_clock_seconds is not None
                else None
            ),
            "cost_usd": (
                max(0.0, ceilings.max_cost_usd - self.usage.cost_usd)
                if ceilings.max_cost_usd is not None
                else None
            ),
            "effective_tokens": (
                max(0, ceilings.max_effective_tokens - self.usage.effective_tokens)
                if ceilings.max_effective_tokens is not None
                else None
            ),
            "tool_calls": (
                max(0, ceilings.max_tool_calls - self.usage.tool_calls)
                if ceilings.max_tool_calls is not None
                else None
            ),
        }


@dataclass(frozen=True)
class LedgerRecord:
    """One durable Run Ledger event, including the budget at its boundary."""

    id: int
    attempt_id: str
    kind: str
    detail: str | None
    artifact_ref: str | None
    diff_ref: str | None
    remaining_budget: dict[str, float | int | None]
    payload: dict[str, object]


@dataclass(frozen=True)
class AttemptRecord:
    """One ``attempts`` row: the Attempt's lifecycle state and pinning.

    Contract §5: the Fingerprint recorded at Claim time travels with the
    Effective Configuration (L1-6 reads both back), and ``assigned_by_us``
    records whether the Agent Identity's assignment is the Worker's own —
    only then does ``terminal_writes`` remove it (C-OUT-1). At the Claim
    boundary the ledger also records the Effective Configuration core (the
    stored ``effective_configuration`` itself), its digest and the
    content-reference index: every prompt, activation delivery and delivered
    component digest the Attempt Archive holds, with ``not-delivered``
    digests pinned but unarchived.
    """

    attempt_id: str
    state: str
    effective_configuration: dict[str, object]
    effective_configuration_digest: str
    fingerprint: str | None = None
    base_revision: str | None = None
    agent_identity_id: int | None = None
    assigned_by_us: bool | None = None
    content_refs: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class OutcomeRecord:
    """One ``outcomes`` row: the recorded Terminal Outcome and its reason.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §14 ("Recording
    before publishing": the row carries the outcome, its reason, the rendered
    comment and pull-request bodies and the list of writes it calls for.
    ``pull_request_body`` is the rendered §15 body for a ready pull request
    and an empty string where the Attempt opens none; ``writes`` lists the
    §14 terminal writes in the order they are performed.

    MVP row ids: REC-OUT-1, REC-OUT-2, P-DEL-1, C-OUT-1.
    """

    attempt_id: str
    outcome: str
    reason: str
    pull_request_body: str = ""
    terminal_comment_body: str = ""
    writes: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepExecutionRecord:
    """One ``step_executions`` row: a Step Execution's opening and ending.

    Step-workflow contract §13.2 (matrix row REC-1): the opening — step,
    sequence number and entry Route (previous step, Step Result) — is
    written before the step starts; the end — the Step Result with its
    payload, execution facts, usage and any ``limit-exceeded`` fact — is
    committed before the router selects a successor. A Step Execution left
    open by a process loss is closed as ``interrupted`` by recovery: a
    runtime fact, never a Step Result, never routed.
    """

    attempt_id: str
    step_id: str
    seq: int
    entry_from_step: str | None
    entry_result: str | None
    state: str
    result: str | None = None
    payload: dict[str, object] | None = None
    facts: dict[str, object] | None = None
    usage: dict[str, object] | None = None
    limit_fact: dict[str, object] | None = None


@dataclass(frozen=True)
class StepTransitionRecord:
    """One ``step_transitions`` row: the Route taken, a refused entry or a Workflow End.

    Step-workflow contract §13.2 (matrix row REC-2, owned by S3): a refused
    entry (``execution-ceiling``) creates no Step Execution; the End row
    records the Workflow End the Attempt reached.
    """

    id: int
    attempt_id: str
    kind: str
    from_step: str | None
    result: str | None
    to_step: str | None
    to_end: str | None
    reason: str | None = None


@dataclass(frozen=True)
class AdmissionHoldRecord:
    """One ``admission_holds`` row: a worst-case hold and its settlement.

    Step-workflow contract §11.4, §13.2 (matrix rows LIM-7, LIM-8): the
    bound is held while the request is in flight so concurrent Sub-agents
    cannot both pass on the same headroom, and settled with the actual
    usage on response. A hold still open after a crash is charged its
    worst case.
    """

    id: int
    attempt_id: str
    step_id: str
    seq: int
    hold_id: str
    bound_tokens: int
    bound_cost_usd: float
    status: str


@dataclass(frozen=True)
class StepEffectRecord:
    """One ``step_effects`` row: the intent or receipt of one external write.

    Step-workflow contract §14.1 (matrix row REC-4): the key is
    ``(Attempt id, step, Step Execution number, write ordinal)``; Claim and
    finalisation writes, which belong to no step, use the reserved step
    ``""`` with execution number 0. Contents are the exact rendered payload
    and the expected target state, written after the Gate immediately
    before the write; the receipt carries the remote sha, pull-request
    number, review id or comment id. The key travels in the write's
    Attempt Marker.
    """

    attempt_id: str
    step_id: str
    execution_number: int
    ordinal: int
    status: str
    rendered_payload: str
    expected_target: dict[str, object]
    remote_id: str | None = None
    payload_digest: str = ""


@dataclass(frozen=True)
class AttemptPin:
    """The input state pinned at Claim (step-workflow contract §5.1, §6, §7).

    ``fingerprint`` is the digest of the read-back title and body; the same
    content the model sees. ``base_revision`` is the base-branch tip at Claim
    for an issue input, and the merge base of the pinned head and that tip
    for a pull-request input. ``input_head``, ``head_branch`` and
    ``base_branch`` are set only for pull-request inputs. ``selection_actor``
    (login, numeric id, account type and time) and ``identity_mode`` record
    the authorisation the Claim read-back checked (§5.1, INP-19, INP-20).
    """

    attempt_id: str
    workflow_id: str
    input_type: str
    input_number: int
    title: str
    body: str
    fingerprint: str
    base_revision: str
    base_tip: str | None = None
    input_head: str | None = None
    head_branch: str | None = None
    base_branch: str | None = None
    selection_actor: str | None = None
    selection_actor_id: int | None = None
    selection_actor_type: str | None = None
    selection_actor_at: str | None = None
    identity_mode: str | None = None
    relay_source_attempt: str | None = None
    """The source Attempt of the Relay this Claim consumed, if any (§22).

    ``None`` for ordinary selection and pickup Claims. For a relayed Attempt
    the ``selection_actor`` fields hold the originating human authorisation
    carried unchanged from the chain's first Claim.
    """
    relay_rounds: str | None = None
    """The bounded-edge round counters the claimed Relay record carries (§22).

    The ``rounds`` encoding of the consumed record (``edge=used/limit``),
    ``None`` where the record carried no counters or the Claim is no Relay.
    """
    pickup_source_attempt: str | None = None
    """The source Attempt of the pickup Claim this Continuation consumed, if any (§17).

    ``None`` for ordinary selection and relayed Claims. For a pickup Claim it
    names the offered source Attempt, so the round decision can reuse the
    claimed offer's named ref and carry its counter forward.
    """
    pickup_ref: str | None = None
    """The named remote ref the claimed offer serves its work commit at (§17)."""
    pickup_work_commit: str | None = None
    """The work commit the claimed offer publishes (§17)."""
    pickup_used: int | None = None
    """The pickups the claimed offer's series consumed before its round (§17)."""
    pickup_limit: int | None = None
    """The human-authorised limit the claimed offer's series keeps (§17)."""
    ci_status_result: str | None = None
    """The CI Status result the ``ci-status`` filter judged (ADR 0040, §5.3)."""
    ci_status_sha: str | None = None
    """The Input Head SHA the ``ci-status`` filter judged (ADR 0040, §5.3)."""
    resume_source_attempt: str | None = None
    resume_head_sha: str | None = None
    resume_used: int | None = None
    resume_limit: int | None = None
    resume_reason: str | None = None
    relay_note: str | None = None
    """The note the claimed Relay record carries, pinned at Claim (§22).

    The exact bounded text from the consumed record, ``None`` for a
    Selection, a CI Resume, and a Relay without a note."""
    relay_source_issue: int | None = None
    """The source issue the claimed Relay record names, pinned at Claim (§22).

    Set only where a Relay Claim takes a pull request, so the origin
    issue survives a chain whose Workflows hold separate ledgers; the
    rows of a ledger written before this column read as ``None``."""


@dataclass(frozen=True)
class PinnedCommentSet:
    """The whole-set record of the Trusted Comments pinned at Claim (§7.4).

    ``set_digest`` covers the canonical Archive blob; ``comment_count``
    counts the pinned comments; the three numeric identity ids are the
    selector inputs, kept so the terminal comment can disclose late
    Trusted Comments the Attempt never saw.
    """

    attempt_id: str
    set_digest: str
    comment_count: int
    issue_author_id: int | None = None
    owner_id: int | None = None
    agent_id: int | None = None


@dataclass(frozen=True)
class MergePending:
    """The pending second parent of a pull-request Attempt (§10.8, ADR 0034).

    Recorded by ``update-from-base`` after it merges the pinned Base Tip
    into the workspace without committing: the tip itself, the automatic
    merge result's tree, and the conflicted paths the model may resolve.
    The next ``commit-and-push`` that creates a commit consumes it as the
    merge commit's second parent. Durable in the Run Ledger, so recovery
    can see it.
    """

    attempt_id: str
    base_tip: str
    auto_tree: str
    conflicted_paths: tuple[str, ...]


def attempt_from_row(row: object) -> AttemptRecord:
    """Rebuild an :class:`AttemptRecord` from an ``attempts`` row tuple."""
    assert isinstance(row, tuple)

    def _content_refs() -> dict[str, object]:
        if len(row) <= 8 or row[8] is None:
            return {}
        try:
            parsed: object = json.loads(str(row[8]))
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}

    return AttemptRecord(
        attempt_id=str(row[0]),
        state=str(row[1]),
        effective_configuration=json.loads(str(row[2])),
        effective_configuration_digest=str(row[3]),
        fingerprint=str(row[4]) if row[4] is not None else None,
        base_revision=str(row[5]) if row[5] is not None else None,
        agent_identity_id=int(row[6]) if row[6] is not None else None,
        assigned_by_us=bool(row[7]) if row[7] is not None else None,
        content_refs=_content_refs(),
    )


def outcome_from_row(row: object) -> OutcomeRecord:
    """Rebuild an :class:`OutcomeRecord` from an ``outcomes`` row tuple."""
    assert isinstance(row, tuple)
    raw_writes = str(row[5]) if len(row) > 5 and row[5] is not None else "[]"
    try:
        parsed = json.loads(raw_writes)
    except json.JSONDecodeError:
        parsed = []
    writes = tuple(str(item) for item in parsed) if isinstance(parsed, list) else ()
    return OutcomeRecord(
        attempt_id=str(row[0]),
        outcome=str(row[1]),
        reason=str(row[2]),
        pull_request_body=str(row[3]) if len(row) > 3 and row[3] is not None else "",
        terminal_comment_body=str(row[4]) if len(row) > 4 and row[4] is not None else "",
        writes=writes,
    )


def step_execution_from_row(row: object) -> StepExecutionRecord:
    """Rebuild a :class:`StepExecutionRecord` from a row tuple."""
    assert isinstance(row, tuple)

    def _maybe_json(index: int) -> dict[str, object] | None:
        if len(row) <= index or row[index] is None:
            return None
        parsed: object = json.loads(str(row[index]))
        return parsed if isinstance(parsed, dict) else None

    return StepExecutionRecord(
        attempt_id=str(row[0]),
        step_id=str(row[1]),
        seq=int(row[2]),
        entry_from_step=str(row[3]) if row[3] is not None else None,
        entry_result=str(row[4]) if row[4] is not None else None,
        state=str(row[5]),
        result=str(row[6]) if row[6] is not None else None,
        payload=_maybe_json(7),
        facts=_maybe_json(8),
        usage=_maybe_json(9),
        limit_fact=_maybe_json(10),
    )


def step_effect_from_row(row: object) -> StepEffectRecord:
    """Rebuild a :class:`StepEffectRecord` from a ``step_effects`` row tuple."""
    assert isinstance(row, tuple)
    raw_target = str(row[6]) if row[6] is not None else "{}"
    try:
        parsed: object = json.loads(raw_target)
    except json.JSONDecodeError:
        parsed = {}
    expected = parsed if isinstance(parsed, dict) else {}
    return StepEffectRecord(
        attempt_id=str(row[0]),
        step_id=str(row[1]),
        execution_number=int(row[2]),
        ordinal=int(row[3]),
        status=str(row[4]),
        rendered_payload=str(row[5]),
        expected_target={str(key): value for key, value in expected.items()},
        remote_id=str(row[7]) if row[7] is not None else None,
        payload_digest=str(row[8]),
    )


def step_transition_from_row(row: object) -> StepTransitionRecord:
    """Rebuild a :class:`StepTransitionRecord` from a row tuple."""
    assert isinstance(row, tuple)
    return StepTransitionRecord(
        id=int(row[0]),
        attempt_id=str(row[1]),
        kind=str(row[2]),
        from_step=str(row[3]) if row[3] is not None else None,
        result=str(row[4]) if row[4] is not None else None,
        to_step=str(row[5]) if row[5] is not None else None,
        to_end=str(row[6]) if row[6] is not None else None,
        reason=str(row[7]) if row[7] is not None else None,
    )


def admission_hold_from_row(row: object) -> AdmissionHoldRecord:
    """Rebuild an :class:`AdmissionHoldRecord` from a row tuple."""
    assert isinstance(row, tuple)
    return AdmissionHoldRecord(
        id=int(row[0]),
        attempt_id=str(row[1]),
        step_id=str(row[2]),
        seq=int(row[3]),
        hold_id=str(row[4]),
        bound_tokens=int(row[5]),
        bound_cost_usd=float(row[6]),
        status=str(row[7]),
    )
