"""Shared Run Ledger state: one connection and one transaction discipline."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from coding_agent.ledger.stores.types import (
    STEP_EFFECT_STATUS_NOT_PERFORMED,
    STEP_EFFECT_STATUS_RECEIPT,
)
from coding_agent.operator import archive as attempt_archives
from coding_agent.operator.runlog import print_contract_event
from coding_agent.operator.store import read_instance_repository
from coding_agent.runtime.ceilings import LoopCeilings

__all__ = ["LedgerContext"]


@dataclass
class LedgerContext:
    """The single SQLite connection and transaction discipline every store shares."""

    path: Path
    ceilings: LoopCeilings
    connection: sqlite3.Connection
    lock: threading.RLock = field(default_factory=threading.RLock)
    registry: Any = None

    def _archive_dir_for(self, attempt_id: str) -> Path | None:
        """The Attempt Archive directory, or ``None`` where it cannot resolve.

        Resolution needs the Target Repository from the operator instance row
        and a well-formed Attempt id; unit-test ledgers without an instance
        row get ``None`` and the caller falls back to the database event
        alone. Never raises: archive evidence must not fail a lifecycle
        transition.
        """
        target_repository = read_instance_repository(self.connection)
        if not target_repository:
            return None
        try:
            return attempt_archives.archive_dir_for(
                self.path.parent, target_repository, attempt_id
            )
        except ValueError:
            return None

    def archive_dir_for(self, attempt_id: str) -> Path | None:
        """The Attempt Archive directory, or ``None`` where it cannot resolve.

        The public form of :meth:`_archive_dir_for` for the step-workflow
        graph node (contract §4.5, S9) and the Worker: the node persists
        the Execution Summary and Step Artifacts into the archive the
        ledger resolves, and the Worker resolves ``AgentStepDeps.archive_dir``
        once per Attempt from it. Never raises.
        """
        try:
            return self._archive_dir_for(attempt_id)
        except Exception:
            return None

    def phase_for_event(self, attempt_id: str, text: str) -> str | None:
        """The phase for a ``phase_changed`` event, best-effort."""
        try:
            row = self.connection.execute(
                "SELECT state FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is not None and row[0]:
                return str(row[0])
        except Exception:
            pass
        marker = " to "
        if marker in text:
            candidate = text.rsplit(marker, 1)[-1].strip()
            if candidate:
                return candidate
        return None

    def outcome_for_event(self, attempt_id: str) -> tuple[str | None, str | None]:
        """The outcome and reason for an ``outcome_recorded`` event."""
        try:
            row = self.connection.execute(
                "SELECT outcome, reason FROM outcomes WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if row is not None:
                outcome = str(row[0]) if row[0] is not None else None
                reason = str(row[1]) if row[1] is not None else None
                return (outcome, reason if reason else "")
        except Exception:
            pass
        return (None, None)

    def emit_lifecycle_event(
        self,
        attempt_id: str,
        event_type: str,
        text: str,
        *,
        phase: str | None = None,
        outcome: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Record one Attempt-scoped Contract Event, best-effort.

        The database row goes through the ledger's own redaction registry via
        the single producer and the same record is appended to the Attempt's
        ``events.jsonl``. Never raises: a lifecycle transition already
        committed must not fail for its evidence. Contract ``v1.0.4`` extras
        are filled here so every event validates: ``claim_opened`` carries
        ``issue``, ``phase_changed`` carries ``phase``, ``outcome_recorded``
        carries ``outcome`` and ``reason``, and the finished/released/sealed
        events carry ``attempt_id`` (via the archive producer).
        """
        try:
            archive = self._archive_dir_for(attempt_id)
            if archive is not None:
                attempt_archives.ensure_attempt_archive(archive)
            issue: int | None = None
            resolved_phase = phase
            resolved_outcome = outcome
            resolved_reason = reason
            if event_type == attempt_archives.EVENT_CLAIM_OPENED:
                from coding_agent.attempt_id import AttemptId

                parsed_issue = AttemptId.try_parse(attempt_id)
                issue = parsed_issue.input_number if parsed_issue is not None else None
            elif event_type == attempt_archives.EVENT_PHASE_CHANGED and resolved_phase is None:
                resolved_phase = self.phase_for_event(attempt_id, text)
            elif event_type == attempt_archives.EVENT_OUTCOME_RECORDED and (
                resolved_outcome is None or resolved_reason is None
            ):
                    out, rsn = self.outcome_for_event(attempt_id)
                    if resolved_outcome is None:
                        resolved_outcome = out
                    if resolved_reason is None:
                        resolved_reason = rsn
            from coding_agent.operator.events import ContractEventScope as _Scope

            record = attempt_archives.emit_attempt_event(
                self.connection,
                archive_dir=archive,
                attempt_id=attempt_id,
                event_type=event_type,
                text=text,
                registry=self.registry,
                scope=_Scope(
                    phase=resolved_phase,
                    issue=issue,
                    outcome=resolved_outcome,
                    reason=resolved_reason,
                ),
            )
            self.connection.commit()
            try:
                print_contract_event(record)
            except Exception:
                pass
        except Exception:
            try:
                self.connection.rollback()
            except Exception:
                pass

    def maybe_seal(self, attempt_id: str) -> None:
        """Seal ``attempt_id`` where it is final and fully settled (#256).

        Sealing happens once the Attempt is ``finished`` or ``released``
        and every recorded step effect is settled — each ``step_effects``
        row at ``receipt`` or ``not-performed`` (ADR 0028) — including
        late backfills. The readiness check reads the ledger's own tables
        here under the ledger lock; the sealing mechanics (the sealed-event
        write, the manifest build and its atomic write) live in
        :mod:`coding_agent.operator.archive`. An archive is Sealed exactly
        when its sealed manifest exists. Never raises: sealing is
        best-effort evidence and must not fail the finalization or receipt
        it follows.
        """
        try:
            with self.lock:
                archive = self._archive_dir_for(attempt_id)
                if archive is None:
                    return
                try:
                    row = self.connection.execute(
                        "SELECT state FROM attempts WHERE attempt_id = ?",
                        (attempt_id,),
                    ).fetchone()
                except sqlite3.Error:
                    return
                if row is None or str(row[0]) not in ("finished", "released"):
                    return
                try:
                    step_effect_rows = self.connection.execute(
                        "SELECT status FROM step_effects WHERE attempt_id = ?",
                        (attempt_id,),
                    ).fetchall()
                except sqlite3.Error:
                    return
                for step_effect_row in step_effect_rows:
                    if str(step_effect_row[0]) not in (
                        STEP_EFFECT_STATUS_RECEIPT,
                        STEP_EFFECT_STATUS_NOT_PERFORMED,
                    ):
                        return
                record = attempt_archives.seal_archive(
                    self.connection,
                    archive,
                    attempt_id,
                    self.registry,
                )
                if record is not None:
                    try:
                        print_contract_event(record)
                    except Exception:
                        pass
        except Exception:
            pass

    def redacted_payload(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """The payload with every registered secret replaced (§18, L3-ERR-11)."""
        return dict(self.registry.redact_json(dict(payload or {})))

    @staticmethod
    def content_index_for(settings: Mapping[str, object]) -> dict[str, object]:
        """The content-reference index for ``settings``, best-effort.

        The ledger records the Effective Configuration core (the stored
        record itself), its digest and this index at the Claim boundary.
        A record that is not a full v2 shape indexes nothing instead of
        refusing: the Claim still opens and recovery still applies the
        pinned-values rules.
        """
        try:
            from coding_agent.workflow.effective import content_index_for_record

            index = content_index_for_record(settings)
            json.dumps(index, sort_keys=True)
            return index
        except Exception:
            return {"prompts": {}, "activations": {}, "components": {}}
