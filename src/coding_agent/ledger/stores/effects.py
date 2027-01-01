"""Step effects: intents, receipts and not-performed records (§13, §14)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger import queries as _ledger_queries
from coding_agent.ledger.records import (
    StepEffectRecord,
)
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    STEP_EFFECT_STATUS_INTENT,
    STEP_EFFECT_STATUS_NOT_PERFORMED,
    STEP_EFFECT_STATUS_RECEIPT,
    digest_effect_payload,
)

if TYPE_CHECKING:
    pass

__all__ = ['StepEffectStore']


class StepEffectStore:
    """Step effects: intents, receipts and not-performed records (§13, §14)."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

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
        """Record one external write's intent, keyed ``(Attempt, step, n, ordinal)``.

        Step-workflow contract §14.1 (matrix row REC-4): written after the
        Gate, immediately before the write, carrying the exact rendered
        payload and the expected target state. Repeating the same key
        returns the existing row, so re-entering an intent writes nothing
        new; a row already at ``receipt`` stays a receipt.
        """
        existing = self.get_step_effect(attempt_id, step_id, execution_number, ordinal)
        if existing is not None:
            return existing
        redacted_payload = self._ctx.registry.redact(rendered_payload)
        redacted_target = self._ctx.redacted_payload(expected_target)
        digest = digest_effect_payload(
            {"rendered_payload": redacted_payload, **redacted_target}
        )
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO step_effects
                    (attempt_id, step_id, execution_number, ordinal, status,
                     rendered_payload, expected_target, payload_digest, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    step_id,
                    execution_number,
                    ordinal,
                    STEP_EFFECT_STATUS_INTENT,
                    redacted_payload,
                    json.dumps(redacted_target, sort_keys=True),
                    digest,
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()
        record = self.get_step_effect(attempt_id, step_id, execution_number, ordinal)
        assert record is not None
        return record

    def record_step_effect_receipt(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        remote_id: str | None = None,
    ) -> StepEffectRecord:
        """Record the receipt of one external write (§14.1).

        The remote sha, pull-request number, review id or comment id lands
        here when the write does. A receipt with no intent row inserts one,
        so a remote that already holds our key is recognised as ours.
        """
        existing = self.get_step_effect(attempt_id, step_id, execution_number, ordinal)
        if existing is not None and existing.status == STEP_EFFECT_STATUS_RECEIPT:
            # Re-entering a receipt pushes nothing, but a best-effort seal
            # may have failed earlier, so retry it before returning.
            self._ctx.maybe_seal(attempt_id)
            return existing
        with self._ctx.lock:
            if existing is None:
                digest = digest_effect_payload({})
                self._ctx.connection.execute(
                    """
                    INSERT INTO step_effects
                        (attempt_id, step_id, execution_number, ordinal, status,
                         rendered_payload, expected_target, remote_id, payload_digest,
                         created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        step_id,
                        execution_number,
                        ordinal,
                        STEP_EFFECT_STATUS_RECEIPT,
                        "",
                        "{}",
                        remote_id,
                        digest,
                        datetime.now(UTC).isoformat(),
                    ),
                )
            else:
                kept_remote = remote_id if remote_id is not None else existing.remote_id
                self._ctx.connection.execute(
                    """
                    UPDATE step_effects
                    SET status = ?, remote_id = ?
                    WHERE attempt_id = ? AND step_id = ?
                      AND execution_number = ? AND ordinal = ?
                    """,
                    (
                        STEP_EFFECT_STATUS_RECEIPT,
                        kept_remote,
                        attempt_id,
                        step_id,
                        execution_number,
                        ordinal,
                    ),
                )
            self._ctx.connection.commit()
        record = self.get_step_effect(attempt_id, step_id, execution_number, ordinal)
        assert record is not None
        self._ctx.maybe_seal(attempt_id)
        return record

    def record_step_effect_not_performed(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        reason: str,
    ) -> StepEffectRecord:
        """Record an intent settled as ``not-performed`` with its reason (§14.2)."""
        existing = self.get_step_effect(attempt_id, step_id, execution_number, ordinal)
        redacted_reason = self._ctx.registry.redact(reason)
        with self._ctx.lock:
            if existing is None:
                self._ctx.connection.execute(
                    """
                    INSERT INTO step_effects
                        (attempt_id, step_id, execution_number, ordinal, status,
                         rendered_payload, expected_target, remote_id, payload_digest,
                         created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        step_id,
                        execution_number,
                        ordinal,
                        STEP_EFFECT_STATUS_NOT_PERFORMED,
                        redacted_reason,
                        "{}",
                        None,
                        digest_effect_payload({"reason": redacted_reason}),
                        datetime.now(UTC).isoformat(),
                    ),
                )
            else:
                self._ctx.connection.execute(
                    """
                    UPDATE step_effects
                    SET status = ?, rendered_payload = ?
                    WHERE attempt_id = ? AND step_id = ?
                      AND execution_number = ? AND ordinal = ?
                    """,
                    (
                        STEP_EFFECT_STATUS_NOT_PERFORMED,
                        redacted_reason,
                        attempt_id,
                        step_id,
                        execution_number,
                        ordinal,
                    ),
                )
            self._ctx.connection.commit()
        record = self.get_step_effect(attempt_id, step_id, execution_number, ordinal)
        assert record is not None
        self._ctx.maybe_seal(attempt_id)
        return record

    def get_step_effect(
        self, attempt_id: str, step_id: str, execution_number: int, ordinal: int
    ) -> StepEffectRecord | None:
        """Return one ``step_effects`` row by its intent key."""
        with self._ctx.lock:
            for record in _ledger_queries.list_step_effects(
                self._ctx.connection, attempt_id
            ):
                if (
                    record.step_id == step_id
                    and record.execution_number == execution_number
                    and record.ordinal == ordinal
                ):
                    return record
        return None

    def list_step_effects(self, attempt_id: str) -> tuple[StepEffectRecord, ...]:
        """Return every ``step_effects`` row for one Attempt, in insertion order.

        Insertion order is intent order, not the remote landing time of a
        write settled later; see :func:`coding_agent.ledger.queries.list_step_effects`.
        """
        with self._ctx.lock:
            return _ledger_queries.list_step_effects(self._ctx.connection, attempt_id)
