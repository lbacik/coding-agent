"""The Run Ledger facade: one file, one connection, per-concern stores.

Contract: ``docs/contract/mvp-runtime-contract.md`` §10, §13, §14, §15 and
§17 (the review snapshot, the write sequence keyed by
``(attempt_id, write_kind)``, recording before publishing, the terminal
comment bodies and one SQLite file on the state volume in WAL mode with
``synchronous=FULL``) and §5 (the Claim records the Fingerprint beside the
Effective Configuration) and §18 (the ledger is an output surface: every
stored row passes through the redaction registry).

The durable logic lives in :mod:`coding_agent.ledger.stores`: each store
owns its tables and queries while sharing the one connection and
transaction discipline held here. This facade opens the connection, runs
the schema setup and exposes the stores, so existing construction sites
keep working; every other ``RunLedger`` method resolves to its store.
Callers that need one area type against the narrow protocols in
:mod:`coding_agent.ledger.protocols` instead of this class.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coding_agent.ledger.records import (
    AdmissionHoldRecord,
    AttemptPin,
    AttemptRecord,
    BudgetSnapshot,
    LedgerRecord,
    MergePending,
    OutcomeRecord,
    PinnedCommentSet,
    StepEffectRecord,
    StepExecutionRecord,
    StepTransitionRecord,
)
from coding_agent.ledger.stores.attempts import AttemptStore
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.effects import StepEffectStore
from coding_agent.ledger.stores.events import EventStore
from coding_agent.ledger.stores.evidence import ProviderEvidenceStore
from coding_agent.ledger.stores.holds import AdmissionHoldStore
from coding_agent.ledger.stores.intake import IntakeStore
from coding_agent.ledger.stores.merge import MergePendingStore
from coding_agent.ledger.stores.outcomes import OutcomeStore
from coding_agent.ledger.stores.pins import PinStore
from coding_agent.ledger.stores.schema import SchemaStore
from coding_agent.ledger.stores.steps import StepStore
from coding_agent.ledger.stores.types import (
    ADMISSION_HOLD_CHARGED,
    ADMISSION_HOLD_HELD,
    ADMISSION_HOLD_SETTLED,
    CLAIM_CONFIRMED,
    FINISHED,
    LEDGER_SCHEMA_VERSION,
    OPEN,
    OUTCOME_RECORDED,
    RELEASED,
    STEP_EFFECT_STATUS_INTENT,
    STEP_EFFECT_STATUS_NOT_PERFORMED,
    STEP_EFFECT_STATUS_RECEIPT,
    STEP_EXECUTION_ENDED,
    STEP_EXECUTION_INTERRUPTED,
    STEP_EXECUTION_OPEN,
    STEP_TRANSITION_END,
    STEP_TRANSITION_REFUSED,
    STEP_TRANSITION_ROUTE,
    AttemptState,
    digest_effect_payload,
    digest_effective_configuration,
    legacy_unfinished_attempts,
    malformed_unfinished_attempts,
    step_effect_key,
)
from coding_agent.operator.runlog import reset_pending_events
from coding_agent.runtime.ceilings import LoopCeilings
from coding_agent.runtime.redaction import Redactable, SecretRegistry, registry_from

if TYPE_CHECKING:
    from coding_agent.inputs.comments import PinnedComment
    from coding_agent.inputs.linked_issue import (
        LinkedIssueCommentsPin,
        LinkedIssuePin,
    )
    from coding_agent.operator.commands import CommandRecord

__all__ = [
    "ADMISSION_HOLD_CHARGED",
    "ADMISSION_HOLD_HELD",
    "ADMISSION_HOLD_SETTLED",
    "CLAIM_CONFIRMED",
    "FINISHED",
    "LEDGER_SCHEMA_VERSION",
    "OPEN",
    "OUTCOME_RECORDED",
    "RELEASED",
    "STEP_EFFECT_STATUS_INTENT",
    "STEP_EFFECT_STATUS_NOT_PERFORMED",
    "STEP_EFFECT_STATUS_RECEIPT",
    "STEP_EXECUTION_ENDED",
    "STEP_EXECUTION_INTERRUPTED",
    "STEP_EXECUTION_OPEN",
    "STEP_TRANSITION_END",
    "STEP_TRANSITION_REFUSED",
    "STEP_TRANSITION_ROUTE",
    "AdmissionHoldRecord",
    "AttemptPin",
    "AttemptRecord",
    "AttemptState",
    "BudgetSnapshot",
    "LedgerRecord",
    "MergePending",
    "OutcomeRecord",
    "PinnedCommentSet",
    "RunLedger",
    "StepEffectRecord",
    "StepExecutionRecord",
    "StepTransitionRecord",
    "digest_effect_payload",
    "digest_effective_configuration",
    "legacy_unfinished_attempts",
    "malformed_unfinished_attempts",
    "step_effect_key",
]


class RunLedger:
    """One SQLite file holding the Worker's events, Attempts and outcomes.

    Opened in WAL mode with ``synchronous=FULL`` (§17). Every table is
    created with ``CREATE TABLE IF NOT EXISTS`` and additive migrations run
    on open, so an existing state volume opens without migration. The
    per-concern stores in :mod:`coding_agent.ledger.stores` share this
    handle's connection and writer lock.
    """

    def __init__(
        self,
        path: Path,
        *,
        ceilings: LoopCeilings | None = None,
        registry: Redactable = None,
    ) -> None:
        """Open the ledger, holding the redaction registry (§18, L3-ERR-11).

        Contract: ``docs/contract/mvp-runtime-contract.md`` §18 (the ledger
        is an output surface: every detail, reason, body and payload passes
        through the redaction registry before it is stored). ``registry``
        accepts any :data:`Redactable` form; callers never redact on their
        own. The default holds no secrets, so scripted tests without one
        stay green.

        MVP row ids: L3-ERR-11.

        Concurrency (contract §8, ADR 0020): concurrent Sub-agents share this
        handle across threads. The connection opens with
        ``check_same_thread=False`` and every method touching it holds the
        one re-entrant writer lock, so ledger writes from concurrent
        Sub-agents serialise instead of interleaving.
        """
        self.path = path
        self.ceilings = ceilings or LoopCeilings()
        self._registry = (
            registry if isinstance(registry, SecretRegistry) else registry_from(registry)
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        try:
            reset_pending_events(self._connection)
        except Exception:
            pass
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._ctx = LedgerContext(
            path=self.path,
            ceilings=self.ceilings,
            connection=self._connection,
            lock=self._lock,
            registry=self._registry,
        )
        self._schema = SchemaStore(self._ctx)
        self._schema.ensure_all()
        self._events = EventStore(self._ctx)
        self._attempts = AttemptStore(self._ctx, self._events)
        self._intake = IntakeStore(self._ctx, self._attempts)
        self._pins = PinStore(self._ctx)
        self._merge = MergePendingStore(self._ctx)
        self._outcomes = OutcomeStore(self._ctx)
        self._steps = StepStore(self._ctx, self._events)
        self._holds = AdmissionHoldStore(self._ctx)
        self._effects = StepEffectStore(self._ctx)
        self._evidence = ProviderEvidenceStore(self._ctx)
        self._stores = (
            self._events,
            self._attempts,
            self._intake,
            self._pins,
            self._merge,
            self._outcomes,
            self._steps,
            self._holds,
            self._effects,
            self._evidence,
            self._schema,
        )

    @property
    def registry(self) -> SecretRegistry:
        """The redaction registry every stored row passes through (§18)."""
        return self._registry

    def close(self) -> None:
        with self._ctx.lock:
            self._ctx.connection.close()

    def checkpoint(self) -> None:
        """Checkpoint the WAL with ``TRUNCATE`` after the last write (§17).

        Contract: ``docs/contract/mvp-runtime-contract.md`` §17 (one SQLite
        file on the state volume, in WAL mode). Every orderly Worker exit
        calls this after its last write, so a restarted or offline reader
        finds the committed state in the database file itself: the normal
        exit, the SIGTERM shutdown, and later the Halt paths. The call
        replays committed WAL frames into the database and truncates the
        ``-wal`` file to zero bytes. Settings (WAL, ``synchronous=FULL``)
        are unchanged.

        Raises :class:`sqlite3.OperationalError` where the checkpoint did
        not finish (``busy`` set or frames left uncheckpointed), so a
        best-effort caller swallows consciously instead of assuming
        success. Uncontended — the Worker exiting with its own connection
        — the checkpoint completes.
        """
        with self._ctx.lock:
            row = self._ctx.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert row is not None
        busy, log_frames, checkpointed = int(row[0]), int(row[1]), int(row[2])
        if busy != 0 or checkpointed != log_frames:
            raise sqlite3.OperationalError(
                f"wal_checkpoint(TRUNCATE) incomplete: busy={busy} "
                f"checkpointed={checkpointed}/{log_frames}"
            )

    def journal_mode(self) -> str:
        with self._ctx.lock:
            row = self._ctx.connection.execute("PRAGMA journal_mode").fetchone()
        assert row is not None
        return str(row[0]).lower()

    def synchronous(self) -> str:
        with self._ctx.lock:
            row = self._ctx.connection.execute("PRAGMA synchronous").fetchone()
        assert row is not None
        return str(row[0])

    @property
    def events(self) -> EventStore:
        """The generic event log."""
        return self._events

    @property
    def attempts(self) -> AttemptStore:
        """Attempts and usage."""
        return self._attempts

    @property
    def intake(self) -> IntakeStore:
        """Intake, claims and next commands."""
        return self._intake

    @property
    def pins(self) -> PinStore:
        """Attempt pins and pinned comments."""
        return self._pins

    @property
    def merge(self) -> MergePendingStore:
        """Pending second-parent state."""
        return self._merge

    @property
    def outcomes(self) -> OutcomeStore:
        """Terminal outcomes, halts and contract events."""
        return self._outcomes

    @property
    def steps(self) -> StepStore:
        """Step executions and transitions."""
        return self._steps

    @property
    def holds(self) -> AdmissionHoldStore:
        """Admission holds."""
        return self._holds

    @property
    def effects(self) -> StepEffectStore:
        """Step effects."""
        return self._effects

    @property
    def evidence(self) -> ProviderEvidenceStore:
        """Provider response evidence."""
        return self._evidence

    @property
    def schema(self) -> SchemaStore:
        """Schema setup and migrations."""
        return self._schema

    def archive_dir_for(self, attempt_id: str) -> Path | None:
        """The Attempt Archive directory, or ``None`` where it cannot resolve."""
        return self._ctx.archive_dir_for(attempt_id)

    def schema_version(self) -> int:
        """The explicit ledger schema version (§13.1)."""
        return self._schema.schema_version()

    def table_names(self) -> tuple[str, ...]:
        """Every table in the ledger file, ordered by name."""
        return self._schema.table_names()

    def emit_attempt_event(
        self,
        attempt_id: str,
        event_type: str,
        text: str,
        *,
        phase: str | None = None,
    ) -> None:
        """Delegate to :class:`EventStore`."""
        return self._events.emit_attempt_event(attempt_id, event_type, text, phase=phase)

    def record(
        self,
        attempt_id: str,
        kind: str,
        snapshot: BudgetSnapshot,
        *,
        detail: str | None = None,
        artifact_ref: str | None = None,
        diff_ref: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> LedgerRecord:
        """Delegate to :class:`EventStore`."""
        return self._events.record(attempt_id, kind, snapshot, detail=detail, artifact_ref=artifact_ref, diff_ref=diff_ref, payload=payload)

    def records(self, attempt_id: str) -> tuple[LedgerRecord, ...]:
        """Delegate to :class:`EventStore`."""
        return self._events.records(attempt_id)

    def open_attempt(
        self,
        attempt_id: str,
        *,
        effective_configuration: Mapping[str, object],
        fingerprint: str | None = None,
        base_revision: str | None = None,
        agent_identity_id: int | None = None,
        assigned_by_us: bool | None = None,
    ) -> AttemptRecord:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.open_attempt(attempt_id, effective_configuration=effective_configuration, fingerprint=fingerprint, base_revision=base_revision, agent_identity_id=agent_identity_id, assigned_by_us=assigned_by_us)

    def has_attempt(self, attempt_id: str) -> bool:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.has_attempt(attempt_id)

    def get_attempt(self, attempt_id: str) -> AttemptRecord:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.get_attempt(attempt_id)

    def unfinished_attempts(self) -> tuple[AttemptRecord, ...]:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.unfinished_attempts()

    def attempt_opened_at(self, attempt_id: str) -> datetime:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.attempt_opened_at(attempt_id)

    def record_usage(
        self, attempt_id: str, snapshot: BudgetSnapshot, *, detail: str | None = None
    ) -> LedgerRecord:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.record_usage(attempt_id, snapshot, detail=detail)

    def set_attempt_state(
        self, attempt_id: str, state: AttemptState, *, reason: str | None = None
    ) -> None:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.set_attempt_state(attempt_id, state, reason=reason)

    def has_unfinished_attempt(self) -> bool:
        """Delegate to :class:`AttemptStore`."""
        return self._attempts.has_unfinished_attempt()

    def open_attempt_if_intake_open(
        self,
        attempt_id: str,
        *,
        effective_configuration: Mapping[str, object],
        fingerprint: str | None = None,
        base_revision: str | None = None,
        agent_identity_id: int | None = None,
        assigned_by_us: bool | None = None,
    ) -> AttemptRecord | None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.open_attempt_if_intake_open(attempt_id, effective_configuration=effective_configuration, fingerprint=fingerprint, base_revision=base_revision, agent_identity_id=agent_identity_id, assigned_by_us=assigned_by_us)

    def intake_is_open(self) -> bool:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.intake_is_open()

    def reconcile_accepted_commands(self) -> None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.reconcile_accepted_commands()

    def pending_next_command(self) -> CommandRecord | None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.pending_next_command()

    def resolve_next_command(
        self, request_id: str, acknowledgement: str, *, detail: str
    ) -> bool:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.resolve_next_command(request_id, acknowledgement, detail=detail)

    def confirm_priority_claim(
        self, attempt_id: str, request_id: str, *, detail: str
    ) -> None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.confirm_priority_claim(attempt_id, request_id, detail=detail)

    def release_priority_claim(
        self, attempt_id: str, request_id: str, *, detail: str, reason: str | None = None
    ) -> None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.release_priority_claim(attempt_id, request_id, detail=detail, reason=reason)

    def set_assigned_by_us(self, attempt_id: str, assigned: bool) -> None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.set_assigned_by_us(attempt_id, assigned)

    def set_attempt_claim_pins(
        self, attempt_id: str, *, fingerprint: str, base_revision: str
    ) -> None:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.set_attempt_claim_pins(attempt_id, fingerprint=fingerprint, base_revision=base_revision)

    def next_workflow_attempt_number(
        self, workflow_id: str, input_number: int
    ) -> int:
        """Delegate to :class:`IntakeStore`."""
        return self._intake.next_workflow_attempt_number(workflow_id, input_number)

    def record_attempt_pin(self, pin: AttemptPin) -> AttemptPin:
        """Delegate to :class:`PinStore`."""
        return self._pins.record_attempt_pin(pin)

    def get_attempt_pin(self, attempt_id: str) -> AttemptPin | None:
        """Delegate to :class:`PinStore`."""
        return self._pins.get_attempt_pin(attempt_id)

    def record_pinned_comments(
        self,
        attempt_id: str,
        comments: Sequence[PinnedComment],
        *,
        issue_author_id: int | None,
        owner_id: int | None,
        agent_id: int | None,
    ) -> str:
        """Delegate to :class:`PinStore`."""
        return self._pins.record_pinned_comments(attempt_id, comments, issue_author_id=issue_author_id, owner_id=owner_id, agent_id=agent_id)

    def get_pinned_comment_set(self, attempt_id: str) -> PinnedCommentSet | None:
        """Delegate to :class:`PinStore`."""
        return self._pins.get_pinned_comment_set(attempt_id)

    def get_pinned_comments(self, attempt_id: str) -> list[PinnedComment] | None:
        """Delegate to :class:`PinStore`."""
        return self._pins.get_pinned_comments(attempt_id)

    def record_pinned_linked_issue(
        self, attempt_id: str, pin: LinkedIssuePin
    ) -> None:
        """Delegate to :class:`PinStore`."""
        return self._pins.record_pinned_linked_issue(attempt_id, pin)

    def get_pinned_linked_issue(
        self, attempt_id: str
    ) -> LinkedIssuePin | None:
        """Delegate to :class:`PinStore`."""
        return self._pins.get_pinned_linked_issue(attempt_id)

    def record_pinned_linked_issue_comments(
        self, attempt_id: str, pin: LinkedIssueCommentsPin
    ) -> LinkedIssueCommentsPin:
        """Delegate to :class:`PinStore`."""
        return self._pins.record_pinned_linked_issue_comments(attempt_id, pin)

    def get_pinned_linked_issue_comments(
        self, attempt_id: str
    ) -> LinkedIssueCommentsPin | None:
        """Delegate to :class:`PinStore`."""
        return self._pins.get_pinned_linked_issue_comments(attempt_id)

    def record_merge_pending(
        self,
        attempt_id: str,
        *,
        base_tip: str,
        auto_tree: str,
        conflicted_paths: tuple[str, ...] | list[str],
    ) -> None:
        """Delegate to :class:`MergePendingStore`."""
        return self._merge.record_merge_pending(attempt_id, base_tip=base_tip, auto_tree=auto_tree, conflicted_paths=conflicted_paths)

    def get_merge_pending(self, attempt_id: str) -> MergePending | None:
        """Delegate to :class:`MergePendingStore`."""
        return self._merge.get_merge_pending(attempt_id)

    def clear_merge_pending(self, attempt_id: str) -> None:
        """Delegate to :class:`MergePendingStore`."""
        return self._merge.clear_merge_pending(attempt_id)

    def record_terminal_outcome(
        self,
        attempt_id: str,
        *,
        outcome: str,
        reason: str,
        pull_request_body: str = "",
        terminal_comment_body: str = "",
        writes: tuple[str, ...] | list[str] = (),
    ) -> OutcomeRecord:
        """Delegate to :class:`OutcomeStore`."""
        return self._outcomes.record_terminal_outcome(attempt_id, outcome=outcome, reason=reason, pull_request_body=pull_request_body, terminal_comment_body=terminal_comment_body, writes=writes)

    def record_halt(
        self, *, reason: str, detail: str, occurred_at: str | None = None
    ) -> dict[str, object]:
        """Delegate to :class:`OutcomeStore`."""
        return self._outcomes.record_halt(reason=reason, detail=detail, occurred_at=occurred_at)

    def emit_contract_event(
        self,
        *,
        process_started_at: str,
        event_type: str,
        text: str,
    ) -> dict[str, object]:
        """Delegate to :class:`OutcomeStore`."""
        return self._outcomes.emit_contract_event(process_started_at=process_started_at, event_type=event_type, text=text)

    def get_outcome(self, attempt_id: str) -> OutcomeRecord | None:
        """Delegate to :class:`OutcomeStore`."""
        return self._outcomes.get_outcome(attempt_id)

    def open_step_execution(
        self,
        attempt_id: str,
        step_id: str,
        seq: int,
        *,
        entry_from_step: str | None = None,
        entry_result: str | None = None,
    ) -> StepExecutionRecord:
        """Delegate to :class:`StepStore`."""
        return self._steps.open_step_execution(attempt_id, step_id, seq, entry_from_step=entry_from_step, entry_result=entry_result)

    def end_step_execution(
        self,
        attempt_id: str,
        step_id: str,
        seq: int,
        *,
        result: str,
        payload: Mapping[str, object] | None = None,
        facts: Mapping[str, object] | None = None,
        usage: Mapping[str, object] | None = None,
        limit_fact: Mapping[str, object] | None = None,
    ) -> StepExecutionRecord:
        """Delegate to :class:`StepStore`."""
        return self._steps.end_step_execution(attempt_id, step_id, seq, result=result, payload=payload, facts=facts, usage=usage, limit_fact=limit_fact)

    def get_step_execution(
        self, attempt_id: str, step_id: str, seq: int
    ) -> StepExecutionRecord | None:
        """Delegate to :class:`StepStore`."""
        return self._steps.get_step_execution(attempt_id, step_id, seq)

    def list_step_executions(self, attempt_id: str) -> tuple[StepExecutionRecord, ...]:
        """Delegate to :class:`StepStore`."""
        return self._steps.list_step_executions(attempt_id)

    def close_interrupted_step_executions(
        self, attempt_id: str, *, reason: str = "process-loss"
    ) -> int:
        """Delegate to :class:`StepStore`."""
        return self._steps.close_interrupted_step_executions(attempt_id, reason=reason)

    def record_step_transition(
        self,
        attempt_id: str,
        *,
        kind: str,
        from_step: str | None = None,
        result: str | None = None,
        to_step: str | None = None,
        to_end: str | None = None,
        reason: str | None = None,
    ) -> StepTransitionRecord:
        """Delegate to :class:`StepStore`."""
        return self._steps.record_step_transition(attempt_id, kind=kind, from_step=from_step, result=result, to_step=to_step, to_end=to_end, reason=reason)

    def record_route_taken(
        self, attempt_id: str, *, from_step: str, result: str, to_step: str
    ) -> StepTransitionRecord:
        """Delegate to :class:`StepStore`."""
        return self._steps.record_route_taken(attempt_id, from_step=from_step, result=result, to_step=to_step)

    def record_refused_entry(
        self, attempt_id: str, *, step_id: str, reason: str
    ) -> StepTransitionRecord:
        """Delegate to :class:`StepStore`."""
        return self._steps.record_refused_entry(attempt_id, step_id=step_id, reason=reason)

    def record_workflow_end(
        self, attempt_id: str, *, from_step: str, result: str, end: str
    ) -> StepTransitionRecord:
        """Delegate to :class:`StepStore`."""
        return self._steps.record_workflow_end(attempt_id, from_step=from_step, result=result, end=end)

    def list_step_transitions(self, attempt_id: str) -> tuple[StepTransitionRecord, ...]:
        """Delegate to :class:`StepStore`."""
        return self._steps.list_step_transitions(attempt_id)

    def record_admission_hold(
        self,
        attempt_id: str,
        step_id: str,
        seq: int,
        hold_id: str,
        *,
        bound_tokens: int,
        bound_cost_usd: float,
    ) -> AdmissionHoldRecord:
        """Delegate to :class:`AdmissionHoldStore`."""
        return self._holds.record_admission_hold(attempt_id, step_id, seq, hold_id, bound_tokens=bound_tokens, bound_cost_usd=bound_cost_usd)

    def settle_admission_hold(
        self, hold_id: str, *, status: str = ADMISSION_HOLD_SETTLED
    ) -> AdmissionHoldRecord | None:
        """Delegate to :class:`AdmissionHoldStore`."""
        return self._holds.settle_admission_hold(hold_id, status=status)

    def get_admission_hold(self, hold_id: str) -> AdmissionHoldRecord | None:
        """Delegate to :class:`AdmissionHoldStore`."""
        return self._holds.get_admission_hold(hold_id)

    def list_open_admission_holds(
        self, attempt_id: str
    ) -> tuple[AdmissionHoldRecord, ...]:
        """Delegate to :class:`AdmissionHoldStore`."""
        return self._holds.list_open_admission_holds(attempt_id)

    def charge_open_admission_holds(self, attempt_id: str) -> int:
        """Delegate to :class:`AdmissionHoldStore`."""
        return self._holds.charge_open_admission_holds(attempt_id)

    def record_step_effect_intent(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        rendered_payload: str,
        expected_target: Mapping[str, object],
    ) -> StepEffectRecord:
        """Delegate to :class:`StepEffectStore`."""
        return self._effects.record_step_effect_intent(attempt_id, step_id, execution_number, ordinal, rendered_payload=rendered_payload, expected_target=expected_target)

    def record_step_effect_receipt(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        remote_id: str | None = None,
    ) -> StepEffectRecord:
        """Delegate to :class:`StepEffectStore`."""
        return self._effects.record_step_effect_receipt(attempt_id, step_id, execution_number, ordinal, remote_id=remote_id)

    def record_step_effect_not_performed(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        reason: str,
    ) -> StepEffectRecord:
        """Delegate to :class:`StepEffectStore`."""
        return self._effects.record_step_effect_not_performed(attempt_id, step_id, execution_number, ordinal, reason=reason)

    def get_step_effect(
        self, attempt_id: str, step_id: str, execution_number: int, ordinal: int
    ) -> StepEffectRecord | None:
        """Delegate to :class:`StepEffectStore`."""
        return self._effects.get_step_effect(attempt_id, step_id, execution_number, ordinal)

    def list_step_effects(self, attempt_id: str) -> tuple[StepEffectRecord, ...]:
        """Delegate to :class:`StepEffectStore`."""
        return self._effects.list_step_effects(attempt_id)

    def record_response_without_usage(self, attempt_id: str) -> int:
        """Delegate to :class:`ProviderEvidenceStore`."""
        return self._evidence.record_response_without_usage(attempt_id)

    def get_responses_without_usage(self, attempt_id: str) -> int:
        """Delegate to :class:`ProviderEvidenceStore`."""
        return self._evidence.get_responses_without_usage(attempt_id)

    def record_response_with_unreported_cache_write(self, attempt_id: str) -> int:
        """Delegate to :class:`ProviderEvidenceStore`."""
        return self._evidence.record_response_with_unreported_cache_write(attempt_id)

    def get_responses_with_unreported_cache_write(self, attempt_id: str) -> int:
        """Delegate to :class:`ProviderEvidenceStore`."""
        return self._evidence.get_responses_with_unreported_cache_write(attempt_id)

    def get_latest_usage(self, attempt_id: str) -> dict[str, Any] | None:
        """Delegate to :class:`ProviderEvidenceStore`."""
        return self._evidence.get_latest_usage(attempt_id)
