"""Intake, claims and next commands (durable intake boundary, #249, #252)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger.records import (
    AttemptRecord,
)
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    CLAIM_CONFIRMED,
    OPEN,
    RELEASED,
    digest_effective_configuration,
)
from coding_agent.operator import archive as attempt_archives
from coding_agent.operator.commands import (
    complete_pending_stop,
    get_pending_next_command,
    read_intake,
    reconcile_accepted,
)
from coding_agent.operator.commands import (
    resolve_next_command as _resolve,
)
from coding_agent.operator.runlog import (
    discard_pending_events,
    flush_pending_events,
)

if TYPE_CHECKING:
    from coding_agent.ledger.stores.attempts import AttemptStore
    from coding_agent.operator.commands import CommandRecord

__all__ = ['IntakeStore']


class IntakeStore:
    """Intake, claims and next commands (durable intake boundary, #249, #252)."""

    def __init__(self, ctx: LedgerContext, attempts: AttemptStore) -> None:
        self._ctx = ctx
        self._attempts = attempts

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
        """Open ``#<issue>/<n>`` only where durable Intake is open (#249).

        The Intake check and the commit of the new Attempt row happen in
        one immediate write transaction (the Claim boundary): a ``stop``
        committed before the boundary prevents the Claim from opening,
        while one committed after stays ``accepted`` until this Attempt
        finalizes. Returns ``None`` where Intake is closed, having
        written nothing. The GitHub assignment and its read-back stay in
        ``worker.claim``.
        """
        settings = dict(effective_configuration)
        digest = digest_effective_configuration(settings)
        content_refs = self._ctx.content_index_for(settings)
        with self._ctx.lock:
            self._ctx.connection.execute("BEGIN IMMEDIATE")
            try:
                intake = read_intake(self._ctx.connection)
                if intake.get("state") != "open":
                    self._ctx.connection.rollback()
                    return None
                try:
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
                except sqlite3.OperationalError:
                    self._ctx.connection.execute(
                        """
                        INSERT INTO attempts
                            (attempt_id, state, effective_configuration,
                             effective_configuration_digest, fingerprint, base_revision,
                             agent_identity_id, assigned_by_us, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            datetime.now(UTC).isoformat(),
                        ),
                    )
                self._ctx.connection.commit()
                self._ctx.emit_lifecycle_event(
                    attempt_id,
                    attempt_archives.EVENT_CLAIM_OPENED,
                    f"claim opened {attempt_id}",
                )
            except Exception:
                try:
                    self._ctx.connection.rollback()
                except Exception:
                    pass
                raise
        return self._attempts.get_attempt(attempt_id)

    def intake_is_open(self) -> bool:
        """Whether durable Intake is open (absent means open, #249)."""
        with self._ctx.lock:
            return read_intake(self._ctx.connection).get("state") == "open"

    def reconcile_accepted_commands(self) -> None:
        """Resolve ``accepted`` commands left by an earlier process (#249).

        Runs before the first Claim boundary: every ``accepted`` command
        whose Attempt is already final becomes ``completed``. A pending
        stop with an unfinished Attempt stays pending so the drain still
        holds after a restart. A pending ``next`` priority stays
        ``accepted`` until a Claim boundary tries it (#252).
        """
        with self._ctx.lock:
            self._ctx.connection.execute("BEGIN IMMEDIATE")
            try:
                reconcile_accepted(self._ctx.connection, registry=self._ctx.registry)
                self._ctx.connection.commit()
                try:

                    flush_pending_events(self._ctx.connection)
                except Exception:
                    pass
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

    def pending_next_command(self) -> CommandRecord | None:
        """The pending ``next issue N`` priority, if any (#252).

        Returns the newest ``accepted`` ``next`` command record, or
        ``None`` where no priority waits for the next Claim boundary.
        """
        with self._ctx.lock:
            return get_pending_next_command(self._ctx.connection)

    def resolve_next_command(
        self, request_id: str, acknowledgement: str, *, detail: str
    ) -> bool:
        """Resolve one accepted priority in its own write transaction (#252).

        Emits ``command_resolved`` beside the update. Returns ``True``
        where an ``accepted`` row was resolved.
        """
        with self._ctx.lock:
            self._ctx.connection.execute("BEGIN IMMEDIATE")
            try:
                resolved = _resolve(
                    self._ctx.connection,
                    request_id,
                    acknowledgement,
                    detail=detail,
                    registry=self._ctx.registry,
                )
                self._ctx.connection.commit()
                try:

                    flush_pending_events(self._ctx.connection)
                except Exception:
                    pass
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
        return resolved

    def confirm_priority_claim(
        self, attempt_id: str, request_id: str, *, detail: str
    ) -> None:
        """Confirm a priority Claim and complete its priority at once (#252).

        One write transaction marks the Attempt ``claim-confirmed`` and
        resolves the priority ``completed`` with its ``command_resolved``
        event, so a confirmed Claim never leaves its priority pending.
        """
        with self._ctx.lock:
            self._ctx.connection.execute("BEGIN IMMEDIATE")
            try:
                self._ctx.connection.execute(
                    "UPDATE attempts SET state = ? WHERE attempt_id = ?",
                    (CLAIM_CONFIRMED, attempt_id),
                )
                _resolve(
                    self._ctx.connection,
                    request_id,
                    "completed",
                    detail=detail,
                    registry=self._ctx.registry,
                )
                self._ctx.connection.commit()
                try:

                    flush_pending_events(self._ctx.connection)
                except Exception:
                    pass
                self._ctx.emit_lifecycle_event(
                    attempt_id,
                    attempt_archives.EVENT_PHASE_CHANGED,
                    f"phase changed {attempt_id} to claim-confirmed",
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

    def release_priority_claim(
        self, attempt_id: str, request_id: str, *, detail: str, reason: str | None = None
    ) -> None:
        """Release a priority Claim and resolve it ``not_fulfilled`` (#252).

        One write transaction — the finalization transaction the Claim
        read-back releases in — marks the Attempt ``released``,
        completes a pending ``stop`` like every other release, and
        resolves the priority ``not_fulfilled`` with its
        ``command_resolved`` event.
        """
        with self._ctx.lock:
            self._ctx.connection.execute("BEGIN IMMEDIATE")
            try:
                self._ctx.connection.execute(
                    "UPDATE attempts SET state = ? WHERE attempt_id = ?",
                    (RELEASED, attempt_id),
                )
                complete_pending_stop(
                    self._ctx.connection, registry=self._ctx.registry
                )
                _resolve(
                    self._ctx.connection,
                    request_id,
                    "not_fulfilled",
                    detail=detail,
                    registry=self._ctx.registry,
                )
                self._ctx.connection.commit()
                try:

                    flush_pending_events(self._ctx.connection)
                except Exception:
                    pass
                self._ctx.emit_lifecycle_event(
                    attempt_id,
                    attempt_archives.EVENT_ATTEMPT_RELEASED,
                    f"attempt released {attempt_id}: {reason}"
                    if reason
                    else f"attempt released {attempt_id}",
                    reason=reason,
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
        self._ctx.maybe_seal(attempt_id)

    def set_assigned_by_us(self, attempt_id: str, assigned: bool) -> None:
        """Record whether the Agent Identity's assignment is ours (§5).

        Written only after the Worker performs the assignment, so the
        Attempt row exists before the assignment is made and recovery can
        still release an unconfirmed Claim (REC-CLM-1).
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                "UPDATE attempts SET assigned_by_us = ? WHERE attempt_id = ?",
                (int(assigned), attempt_id),
            )
            self._ctx.connection.commit()

    def set_attempt_claim_pins(
        self, attempt_id: str, *, fingerprint: str, base_revision: str
    ) -> None:
        """Carry the Claim read-back pins on the ``attempts`` row (§7).

        Step-workflow contract §7: the Fingerprint and Base Revision pinned
        at Claim travel with the Attempt, beside the Effective Configuration
        the Claim already records. Additive: one ``UPDATE`` over existing
        columns, so ledgers and readers from earlier slices are untouched.
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                "UPDATE attempts SET fingerprint = ?, base_revision = ?"
                " WHERE attempt_id = ?",
                (fingerprint, base_revision, attempt_id),
            )
            self._ctx.connection.commit()

    def next_workflow_attempt_number(
        self, workflow_id: str, input_number: int
    ) -> int:
        """One more than the highest ``n`` for a (Workflow, input) (§6.3).

        Step-workflow contract §6.3: an Attempt is ``<workflow>#<N>/<n>`` and
        ``n`` counts per (Workflow, input) over every recorded Attempt.
        Numbers are never reused, not even after a ``released`` Claim.
        After a ledger loss the caller takes the maximum of this, the
        Attempt branches and the Attempt Markers on GitHub (§16.5, REC-22).
        """
        prefix = f"{workflow_id}#{input_number}/"
        with self._ctx.lock:
            rows = self._ctx.connection.execute(
                "SELECT attempt_id FROM attempts"
            ).fetchall()
        highest = 0
        for row in rows:
            stored = str(row[0])
            if not stored.startswith(prefix):
                continue
            suffix = stored[len(prefix):]
            if suffix.isdigit():
                highest = max(highest, int(suffix))
        return highest + 1
