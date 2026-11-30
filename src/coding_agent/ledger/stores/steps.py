"""Step executions and transitions (contract §13.2, §14.1)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger import queries as _ledger_queries
from coding_agent.ledger.records import (
    BudgetSnapshot,
    StepExecutionRecord,
    StepTransitionRecord,
)
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    STEP_EXECUTION_ENDED,
    STEP_EXECUTION_INTERRUPTED,
    STEP_EXECUTION_OPEN,
    STEP_TRANSITION_END,
    STEP_TRANSITION_REFUSED,
    STEP_TRANSITION_ROUTE,
)
from coding_agent.runtime.ceilings import UsageTotals

if TYPE_CHECKING:
    from coding_agent.ledger.stores.events import EventStore

__all__ = ['StepStore']


class StepStore:
    """Step executions and transitions (contract §13.2, §14.1)."""

    def __init__(self, ctx: LedgerContext, events: EventStore) -> None:
        self._ctx = ctx
        self._events = events

    def open_step_execution(
        self,
        attempt_id: str,
        step_id: str,
        seq: int,
        *,
        entry_from_step: str | None = None,
        entry_result: str | None = None,
    ) -> StepExecutionRecord:
        """Write a Step Execution opening before the step starts (§13.2).

        Matrix row REC-1: the opening (step, sequence number, entry Route)
        is committed before the step runs. Re-opening an existing key
        returns the stored row, so a retried open writes nothing new.
        """
        existing = self.get_step_execution(attempt_id, step_id, seq)
        if existing is not None:
            return existing
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO step_executions
                    (attempt_id, step_id, seq, entry_from_step, entry_result,
                     state, opened_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    step_id,
                    seq,
                    entry_from_step,
                    entry_result,
                    STEP_EXECUTION_OPEN,
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()
        record = self.get_step_execution(attempt_id, step_id, seq)
        assert record is not None
        return record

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
        """Commit a Step Execution end before the router runs (§13.2).

        Matrix row REC-1: the end (result with payload, facts, usage, any
        ``limit-exceeded`` fact) is committed before the router selects a
        successor, so a crash between the end and the transition still
        records what the step decided.
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                UPDATE step_executions
                SET state = ?, result = ?, payload = ?, facts = ?,
                    usage = ?, limit_fact = ?, ended_at = ?
                WHERE attempt_id = ? AND step_id = ? AND seq = ?
                """,
                (
                    STEP_EXECUTION_ENDED,
                    result,
                    json.dumps(self._ctx.redacted_payload(payload), sort_keys=True)
                    if payload is not None
                    else None,
                    json.dumps(self._ctx.redacted_payload(facts), sort_keys=True)
                    if facts is not None
                    else None,
                    json.dumps(self._ctx.redacted_payload(usage), sort_keys=True)
                    if usage is not None
                    else None,
                    json.dumps(self._ctx.redacted_payload(limit_fact), sort_keys=True)
                    if limit_fact is not None
                    else None,
                    datetime.now(UTC).isoformat(),
                    attempt_id,
                    step_id,
                    seq,
                ),
            )
            self._ctx.connection.commit()
        record = self.get_step_execution(attempt_id, step_id, seq)
        assert record is not None, f"no step_executions row for {attempt_id}/{step_id}/{seq}"
        return record

    def get_step_execution(
        self, attempt_id: str, step_id: str, seq: int
    ) -> StepExecutionRecord | None:
        """Return one ``step_executions`` row by its ``(Attempt, step, n)`` key."""
        with self._ctx.lock:
            for record in _ledger_queries.list_step_executions(
                self._ctx.connection, attempt_id
            ):
                if record.step_id == step_id and record.seq == seq:
                    return record
        return None

    def list_step_executions(self, attempt_id: str) -> tuple[StepExecutionRecord, ...]:
        """Return every ``step_executions`` row for one Attempt, in open order."""
        with self._ctx.lock:
            return _ledger_queries.list_step_executions(self._ctx.connection, attempt_id)

    def close_interrupted_step_executions(
        self, attempt_id: str, *, reason: str = "process-loss"
    ) -> int:
        """Close every open Step Execution as interrupted (§13.2, §16.1).

        Recovery, never routing: the rows become a runtime fact — never a
        Step Result — and no Workflow Step runs (matrix row REC-12, owned by
        S8; the ledger primitive lands here). Returns the count closed.
        """
        with self._ctx.lock:
            cursor = self._ctx.connection.execute(
                """
                UPDATE step_executions
                SET state = ?, ended_at = ?
                WHERE attempt_id = ? AND state = ?
                """,
                (
                    STEP_EXECUTION_INTERRUPTED,
                    datetime.now(UTC).isoformat(),
                    attempt_id,
                    STEP_EXECUTION_OPEN,
                ),
            )
            self._ctx.connection.commit()
            closed = cursor.rowcount
        if closed:
            self._events.record(
                attempt_id,
                "step_execution_interrupted",
                BudgetSnapshot(elapsed_seconds=0.0, usage=UsageTotals()),
                detail=f"{closed} Step Execution(s) interrupted by {reason}",
                payload={"reason": self._ctx.registry.redact(reason)},
            )
        return int(closed)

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
        """Record the Route taken, a refused entry or a Workflow End (§13.2).

        Matrix row REC-2 (owned by S3): a refused ``execution-ceiling``
        entry creates no Step Execution — it records only this transition
        fact naming the step and the reason.
        """
        redacted_reason = self._ctx.registry.redact(reason) if reason is not None else None
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO step_transitions
                    (attempt_id, from_step, result, to_step, to_end, kind,
                     reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    from_step,
                    result,
                    to_step,
                    to_end,
                    kind,
                    redacted_reason,
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()
            row = self._ctx.connection.execute("SELECT last_insert_rowid()").fetchone()
        assert row is not None
        return StepTransitionRecord(
            id=int(row[0]),
            attempt_id=attempt_id,
            kind=kind,
            from_step=from_step,
            result=result,
            to_step=to_step,
            to_end=to_end,
            reason=redacted_reason,
        )

    def record_route_taken(
        self, attempt_id: str, *, from_step: str, result: str, to_step: str
    ) -> StepTransitionRecord:
        """Record the Route taken from ``from_step`` on ``result`` (§13.2)."""
        return self.record_step_transition(
            attempt_id,
            kind=STEP_TRANSITION_ROUTE,
            from_step=from_step,
            result=result,
            to_step=to_step,
        )

    def record_refused_entry(
        self, attempt_id: str, *, step_id: str, reason: str
    ) -> StepTransitionRecord:
        """Record a refused entry with no Step Execution (§8.3, §13.2).

        A Route into a step at its Execution Ceiling creates no Step
        Execution and the sequence does not advance; routing continues
        along that step's ``limit-exceeded`` Route.
        """
        return self.record_step_transition(
            attempt_id,
            kind=STEP_TRANSITION_REFUSED,
            to_step=step_id,
            reason=reason,
        )

    def record_workflow_end(
        self, attempt_id: str, *, from_step: str, result: str, end: str
    ) -> StepTransitionRecord:
        """Record the Workflow End reached (§8.2, §13.2)."""
        return self.record_step_transition(
            attempt_id,
            kind=STEP_TRANSITION_END,
            from_step=from_step,
            result=result,
            to_end=end,
        )

    def list_step_transitions(self, attempt_id: str) -> tuple[StepTransitionRecord, ...]:
        """Return every ``step_transitions`` row for one Attempt, in order."""
        with self._ctx.lock:
            return _ledger_queries.list_step_transitions(self._ctx.connection, attempt_id)
