"""Terminal outcomes, halts and contract events."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger import queries as _ledger_queries
from coding_agent.ledger.records import (
    OutcomeRecord,
    outcome_from_row,
)
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    OUTCOME_RECORDED,
)
from coding_agent.operator import archive as attempt_archives
from coding_agent.operator.contract import to_z, utc_now_z
from coding_agent.operator.events import (
    EVENT_HALTED,
    LEVEL_ERROR,
    MAX_EVENT_TEXT_LEN,
    emit_contract_event,
)
from coding_agent.operator.runlog import (
    print_contract_event,
)
from coding_agent.operator.store import (
    read_process_started_at,
)

if TYPE_CHECKING:
    pass

__all__ = ['OutcomeStore']


class OutcomeStore:
    """Terminal outcomes, halts and contract events."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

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
        """Record the Terminal Outcome **before** any tracker write (§14).

        Moves the Attempt to ``outcome-recorded`` and inserts its ``outcomes``
        row in the same transaction discipline as every later slice: recovery
        finishes a recorded outcome and never re-decides it. The row carries
        the rendered comment and pull-request bodies and the list of writes it
        calls for, so a retried or recovered write sends the same bytes. At
        most one outcome row exists per Attempt; a second call leaves the
        first in place and returns it, so a retried record sends the same
        bytes.

        Also records the ``outcome_recorded`` Attempt-scoped Contract Event
        (adoption step 4, #255): the database row plus the Attempt's
        ``events.jsonl`` line, best-effort so evidence never fails the
        transition.
        """
        with self._ctx.lock:
            existing = self._ctx.connection.execute(
                "SELECT attempt_id, outcome, reason, pull_request_body,"
                " terminal_comment_body, writes FROM outcomes WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if existing is not None:
                return outcome_from_row(existing)
            ordered_writes = list(writes)
            redacted_reason = self._ctx.registry.redact(reason)
            redacted_pr_body = self._ctx.registry.redact(pull_request_body)
            redacted_comment = self._ctx.registry.redact(terminal_comment_body)
            self._ctx.connection.execute(
                """
                INSERT INTO outcomes
                    (attempt_id, outcome, reason, pull_request_body,
                     terminal_comment_body, writes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    outcome,
                    redacted_reason,
                    redacted_pr_body,
                    redacted_comment,
                    json.dumps(ordered_writes, sort_keys=True),
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.execute(
                "UPDATE attempts SET state = ? WHERE attempt_id = ?",
                (OUTCOME_RECORDED, attempt_id),
            )
            self._ctx.connection.commit()
            self._ctx.emit_lifecycle_event(
                attempt_id,
                attempt_archives.EVENT_OUTCOME_RECORDED,
                f"outcome recorded {attempt_id} {outcome}: {redacted_reason}",
            )
        return OutcomeRecord(
            attempt_id=attempt_id,
            outcome=outcome,
            reason=redacted_reason,
            pull_request_body=redacted_pr_body,
            terminal_comment_body=redacted_comment,
            writes=tuple(ordered_writes),
        )

    def record_halt(
        self, *, reason: str, detail: str, occurred_at: str | None = None
    ) -> dict[str, object]:
        """Record the durable Halt and its ``halted`` event before exiting (#250).

        Every non-zero exit the Worker decides on after taking the volume lock
        records here: the reason, the redacted detail (capped at 300
        characters) and the time, plus a ``halted`` Contract Event in the
        same file. A restart keeps the row, reporting it as
        ``instance.last_halt``. Contract shape (``v1.0.4``): ``{reason,
        detail, at}`` with ``at`` in RFC 3339 UTC; stored rows from older
        volumes (``+00:00``) convert on read. Uses this ledger's redaction
        registry.
        """
        moment_z = to_z(occurred_at) if occurred_at is not None else utc_now_z()
        if moment_z is None:
            moment_z = utc_now_z()
        redacted = self._ctx.registry.redact(detail)
        if len(redacted) > MAX_EVENT_TEXT_LEN:
            redacted = redacted[:MAX_EVENT_TEXT_LEN]
        process_started = moment_z
        try:
            stored_started = read_process_started_at(self._ctx.connection)
            if stored_started:
                process_started = stored_started
        except Exception:
            pass
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS operator_halt (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    reason TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                )
                """
            )
            self._ctx.connection.execute(
                """
                INSERT INTO operator_halt (id, reason, detail, occurred_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    reason = excluded.reason,
                    detail = excluded.detail,
                    occurred_at = excluded.occurred_at
                """,
                (reason, redacted, moment_z),
            )
            halt_record: dict[str, object] | None = None
            try:
                from coding_agent.operator.events import ContractEventScope as _Scope

                halt_record = dict(
                    emit_contract_event(
                        self._ctx.connection,
                        process_started_at=process_started,
                        event_type=EVENT_HALTED,
                        text=f"halted {reason}: {redacted}",
                        registry=self._ctx.registry,
                        level=LEVEL_ERROR,
                        scope=_Scope(reason=reason),
                    )
                )
            except Exception:
                halt_record = None
            try:
                self._ctx.connection.commit()
            except Exception:
                halt_record = None
            if halt_record is not None:
                try:
                    print_contract_event(halt_record)
                except Exception:
                    pass
        return {
            "reason": reason,
            "detail": redacted,
            "at": moment_z,
        }

    def emit_contract_event(
        self,
        *,
        process_started_at: str,
        event_type: str,
        text: str,
    ) -> dict[str, object]:
        """Record one Contract Event through this ledger's registry (#250)."""
        with self._ctx.lock:
            record = emit_contract_event(
                self._ctx.connection,
                process_started_at=process_started_at,
                event_type=event_type,
                text=text,
                registry=self._ctx.registry,
            )
            self._ctx.connection.commit()
            try:
                print_contract_event(record)
            except Exception:
                pass
        return dict(record)

    def get_outcome(self, attempt_id: str) -> OutcomeRecord | None:
        with self._ctx.lock:
            return _ledger_queries.get_outcome(self._ctx.connection, attempt_id)
