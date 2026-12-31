"""Attempts and usage (lifecycle rows, usage flushes, state transitions)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger import queries as _ledger_queries
from coding_agent.ledger.records import (
    AttemptRecord,
    BudgetSnapshot,
    LedgerRecord,
    attempt_from_row,
)
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    OPEN,
    USAGE_KIND,
    AttemptState,
    digest_effective_configuration,
)
from coding_agent.operator import archive as attempt_archives
from coding_agent.operator.commands import (
    complete_pending_stop,
    count_stop_plan,
    resolve_matching_next_on_finalize,
)
from coding_agent.operator.runlog import (
    discard_pending_events,
    flush_pending_events,
)

if TYPE_CHECKING:
    from coding_agent.ledger.stores.events import EventStore

__all__ = ['AttemptStore']


class AttemptStore:
    """Attempts and usage (lifecycle rows, usage flushes, state transitions)."""

    def __init__(self, ctx: LedgerContext, events: EventStore) -> None:
        self._ctx = ctx
        self._events = events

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
        """Open ``#<issue>/<n>`` in state ``open`` with its pinned configuration.

        The configuration is what the Attempt was opened with: under
        ``agent run`` the full Effective Configuration record
        (``workflow.effective.build_effective_configuration``) the Worker's
        Claim pins (contract §2.10, §5, CFG-41). The
        digest is over the stored bytes' canonical JSON form, so the stored
        digest equals the Effective Configuration's own digest.
        """
        settings = dict(effective_configuration)
        digest = digest_effective_configuration(settings)
        content_refs = self._ctx.content_index_for(settings)
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO attempts
                    (attempt_id, state, effective_configuration,
                     effective_configuration_digest, fingerprint, base_revision,
                     agent_identity_id, assigned_by_us, content_refs, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    OPEN,
                    json.dumps(settings, sort_keys=True),
                    digest,
                    fingerprint,
                    base_revision,
                    agent_identity_id,
                    None if assigned_by_us is None else int(assigned_by_us),
                    json.dumps(content_refs, sort_keys=True),
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()
            self._ctx.emit_lifecycle_event(
                attempt_id,
                attempt_archives.EVENT_CLAIM_OPENED,
                f"claim opened {attempt_id}",
            )
        return self.get_attempt(attempt_id)

    def has_attempt(self, attempt_id: str) -> bool:
        """Whether ``attempt_id`` already has its ``attempts`` row (§5).

        The Worker's Claim opens the row before the graph runs; the graph's
        ``claim`` node then runs that Attempt instead of opening another.
        """
        with self._ctx.lock:
            row = self._ctx.connection.execute(
                "SELECT 1 FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
        return row is not None

    def get_attempt(self, attempt_id: str) -> AttemptRecord:
        with self._ctx.lock:
            try:
                row = self._ctx.connection.execute(
                    """
                    SELECT attempt_id, state, effective_configuration,
                           effective_configuration_digest, fingerprint, base_revision,
                           agent_identity_id, assigned_by_us, content_refs
                    FROM attempts WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                row = self._ctx.connection.execute(
                    """
                    SELECT attempt_id, state, effective_configuration,
                           effective_configuration_digest, fingerprint, base_revision,
                           agent_identity_id, assigned_by_us
                    FROM attempts WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
        assert row is not None, f"no attempts row for {attempt_id}"
        return attempt_from_row(row)

    def unfinished_attempts(self) -> tuple[AttemptRecord, ...]:
        """Every Attempt startup recovery must settle, in ledger order (§17).

        Contract: ``docs/contract/mvp-runtime-contract.md`` §17 (recovery
        runs at startup, before any selection, for every unfinished Attempt)
        and §3 (intake: while one exists the Worker selects no new work).

        MVP row ids: REC-CLM-1, REC-CLM-2, REC-WRK-1.

        An Attempt is unfinished while its state is neither ``finished`` nor
        ``released``. The ``effective_configuration`` JSON of a row the
        database corrupted raises here; the caller turns that into a startup
        refusal (REC-CFG-2) instead of guessing the configuration.
        """
        with self._ctx.lock:
            try:
                rows = self._ctx.connection.execute(
                    """
                    SELECT attempt_id, state, effective_configuration,
                           effective_configuration_digest, fingerprint, base_revision,
                           agent_identity_id, assigned_by_us, content_refs
                    FROM attempts
                    WHERE state NOT IN ('finished', 'released')
                    ORDER BY rowid
                    """
                ).fetchall()
            except sqlite3.OperationalError:
                rows = self._ctx.connection.execute(
                    """
                    SELECT attempt_id, state, effective_configuration,
                           effective_configuration_digest, fingerprint, base_revision,
                           agent_identity_id, assigned_by_us
                    FROM attempts
                    WHERE state NOT IN ('finished', 'released')
                    ORDER BY rowid
                    """
                ).fetchall()
        return tuple(attempt_from_row(row) for row in rows)

    def attempt_opened_at(self, attempt_id: str) -> datetime:
        """When the Attempt opened in the Run Ledger (§11, L3-IMP-7).

        The wall clock is measured from this timestamp, never from process
        start, so review time counts too. A missing or unparseable timestamp
        falls back to now, yielding a zero elapsed rather than a failure.
        """
        with self._ctx.lock:
            row = self._ctx.connection.execute(
                "SELECT created_at FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        if row is None:
            return datetime.now(UTC)
        try:
            parsed = datetime.fromisoformat(str(row[0]))
        except ValueError:
            return datetime.now(UTC)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed

    def record_usage(
        self, attempt_id: str, snapshot: BudgetSnapshot, *, detail: str | None = None
    ) -> LedgerRecord:
        """Flush cumulative usage as a readable ``usage`` record (§11, C-LIM-1).

        The payload carries the cumulative totals plus per-bucket tokens and
        dollars (``UsageTotals.as_readable``), so the terminal comment and an
        operator report the spend directly. Called after every model response
        and every tool result, and once more before the hard-ceiling
        finalization.
        """
        payload: dict[str, object] = {
            "usage": snapshot.usage.as_readable(),
            "elapsed_seconds": snapshot.elapsed_seconds,
        }
        if snapshot.context is not None:
            payload["context"] = dict(snapshot.context)
        if snapshot.by_origin is not None:
            payload["by_origin"] = {
                origin: cell.as_readable()
                for origin, cell in snapshot.by_origin.items()
            }
        return self._events.record(
            attempt_id,
            USAGE_KIND,
            snapshot,
            detail=detail or "attempt usage flush",
            payload=payload,
        )

    def set_attempt_state(
        self, attempt_id: str, state: AttemptState, *, reason: str | None = None
    ) -> None:
        """Mark an Attempt's lifecycle state, completing a pending stop.

        The transition to ``finished`` or ``released`` completes a pending
        ``stop`` in the same write transaction (#249): the drain holds
        across the normal loop, the infrastructure-failure path, the
        Claim read-back release and every recovery settling path. Intake
        stays closed; completing never reopens it. The same transaction
        also resolves a pending ``next`` priority for this Attempt's
        issue: a priority resolved by a failed Claim read-back is
        resolved here (#252). A ``finished`` with a recorded Terminal
        Outcome also counts toward a ``stop --after`` plan in the same
        transaction; a ``released`` Claim never counts. ``reason`` is
        carried only on a ``released`` transition's ``attempt_released``
        event; other states ignore it.

        A repeated terminal transition is a no-op: moving an Attempt to
        ``finished`` or ``released`` when it already holds that state
        emits no event, counts nothing toward a stop plan, resolves
        nothing and never reseals — the Worker finalises a live Attempt
        before the poll loop finalises it again, and the archive sealed
        by the first transition must never change.
        """
        with self._ctx.lock:
            self._ctx.connection.execute("BEGIN IMMEDIATE")
            try:
                # The idempotency read shares the write transaction: a read
                # failure rolls back and raises below like any other
                # database failure, so a transition we cannot prove is a
                # repeat never runs its terminal effects half-blind.
                current_row = self._ctx.connection.execute(
                    "SELECT state FROM attempts WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
                current_state: str | None = (
                    str(current_row[0])
                    if current_row is not None and current_row[0] is not None
                    else None
                )
                if state in ("finished", "released") and current_state == state:
                    self._ctx.connection.rollback()
                    return
                self._ctx.connection.execute(
                    "UPDATE attempts SET state = ? WHERE attempt_id = ?",
                    (state, attempt_id),
                )
                if state in ("finished", "released"):
                    complete_pending_stop(
                        self._ctx.connection, registry=self._ctx.registry
                    )
                    resolve_matching_next_on_finalize(
                        self._ctx.connection,
                        attempt_id,
                        registry=self._ctx.registry,
                    )
                if state == "finished":
                    count_stop_plan(
                        self._ctx.connection,
                        attempt_id,
                        registry=self._ctx.registry,
                    )
                self._ctx.connection.commit()
                try:

                    flush_pending_events(self._ctx.connection)
                except Exception:
                    pass
                if state == "finished":
                    self._ctx.emit_lifecycle_event(
                        attempt_id,
                        attempt_archives.EVENT_ATTEMPT_FINISHED,
                        f"attempt finished {attempt_id}",
                    )
                elif state == "released":
                    self._ctx.emit_lifecycle_event(
                        attempt_id,
                        attempt_archives.EVENT_ATTEMPT_RELEASED,
                        f"attempt released {attempt_id}: {reason}"
                        if reason
                        else f"attempt released {attempt_id}",
                        reason=reason,
                    )
                else:
                    self._ctx.emit_lifecycle_event(
                        attempt_id,
                        attempt_archives.EVENT_PHASE_CHANGED,
                        f"phase changed {attempt_id} to {state}",
                    )
            except Exception:
                try:
                    self._ctx.connection.rollback()
                except Exception:
                    pass
                try:

                    discard_pending_events(self._ctx.connection)
                except Exception:
                    pass
                raise
        if state in ("finished", "released"):
            self._ctx.maybe_seal(attempt_id)

    def has_unfinished_attempt(self) -> bool:
        """Whether intake must wait: an Attempt neither finished nor released (§3)."""
        with self._ctx.lock:
            return _ledger_queries.has_unfinished_attempt(self._ctx.connection)
