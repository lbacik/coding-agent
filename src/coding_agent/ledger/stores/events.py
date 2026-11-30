"""Generic Run Ledger events and Attempt-scoped contract events."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger.records import (
    BudgetSnapshot,
    LedgerRecord,
)
from coding_agent.ledger.stores.context import LedgerContext

if TYPE_CHECKING:
    pass

__all__ = ['EventStore']


class EventStore:
    """Generic Run Ledger events and Attempt-scoped contract events."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

    def emit_attempt_event(
        self,
        attempt_id: str,
        event_type: str,
        text: str,
        *,
        phase: str | None = None,
    ) -> None:
        """Record one Attempt-scoped Contract Event from the running graph.

        The native-event path (a Review starting or ending, a Gate
        diversion): the database row and the ``events.jsonl``
        line in one call under the ledger lock, through the ledger's own
        registry. Best-effort like every archive write — never raises, so
        evidence can never fail the Attempt it describes.

        ``phase`` carries the step phase (``<step>#<seq>``) where the
        emitter knows it: the step graph passes its own phase for
        ``phase_changed`` events so the record matches the live view,
        instead of resolving the Attempt's lifecycle state.
        """
        with self._ctx.lock:
            self._ctx.emit_lifecycle_event(attempt_id, event_type, text, phase=phase)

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
        remaining = snapshot.remaining(self._ctx.ceilings)
        event_payload = self._ctx.redacted_payload(payload)
        redacted_detail = self._ctx.registry.redact(detail) if detail is not None else None
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO run_ledger_events
                    (attempt_id, kind, detail, artifact_ref, diff_ref,
                     remaining_budget, payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    kind,
                    redacted_detail,
                    artifact_ref,
                    diff_ref,
                    json.dumps(remaining, sort_keys=True),
                    json.dumps(event_payload, sort_keys=True),
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()
            row = self._ctx.connection.execute("SELECT last_insert_rowid()").fetchone()
        assert row is not None
        return LedgerRecord(
            id=int(row[0]),
            attempt_id=attempt_id,
            kind=kind,
            detail=redacted_detail,
            artifact_ref=artifact_ref,
            diff_ref=diff_ref,
            remaining_budget=remaining,
            payload=event_payload,
        )

    def records(self, attempt_id: str) -> tuple[LedgerRecord, ...]:
        with self._ctx.lock:
            rows = self._ctx.connection.execute(
                """
                SELECT id, attempt_id, kind, detail, artifact_ref, diff_ref,
                       remaining_budget, payload
                FROM run_ledger_events
                WHERE attempt_id = ?
                ORDER BY id
                """,
                (attempt_id,),
            ).fetchall()
        return tuple(
            LedgerRecord(
                id=int(row[0]),
                attempt_id=str(row[1]),
                kind=str(row[2]),
                detail=row[3],
                artifact_ref=row[4],
                diff_ref=row[5],
                remaining_budget=json.loads(row[6]),
                payload=json.loads(row[7]),
            )
            for row in rows
        )
