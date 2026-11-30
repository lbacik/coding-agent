"""Admission holds (worst-case usage accounting)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger.records import (
    AdmissionHoldRecord,
)
from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    ADMISSION_HOLD_CHARGED,
    ADMISSION_HOLD_HELD,
    ADMISSION_HOLD_SETTLED,
)

if TYPE_CHECKING:
    pass

__all__ = ['AdmissionHoldStore']


class AdmissionHoldStore:
    """Admission holds (worst-case usage accounting)."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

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
        """Hold the worst-case bound while a request is in flight (§11.4).

        Matrix row LIM-7: the hold is in force while the request runs, so
        concurrent Sub-agents cannot both pass on the same headroom. An
        existing ``hold_id`` returns its row: a retried admission holds
        nothing twice.
        """
        existing = self.get_admission_hold(hold_id)
        if existing is not None:
            return existing
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO admission_holds
                    (attempt_id, step_id, seq, hold_id, bound_tokens,
                     bound_cost_usd, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    step_id,
                    seq,
                    hold_id,
                    bound_tokens,
                    bound_cost_usd,
                    ADMISSION_HOLD_HELD,
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()
            row = self._ctx.connection.execute(
                "SELECT id FROM admission_holds WHERE hold_id = ?", (hold_id,)
            ).fetchone()
        assert row is not None
        record = self.get_admission_hold(hold_id)
        assert record is not None
        return record

    def settle_admission_hold(
        self, hold_id: str, *, status: str = ADMISSION_HOLD_SETTLED
    ) -> AdmissionHoldRecord | None:
        """Settle a hold with the actual usage, or charge its worst case.

        Matrix row LIM-8: a response without usage (successful or failed),
        and a hold still open after a crash, are each charged their
        admitted worst case (``charged``); the normal path settles
        (``settled``).
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                "UPDATE admission_holds SET status = ?, settled_at = ? WHERE hold_id = ?",
                (status, datetime.now(UTC).isoformat(), hold_id),
            )
            self._ctx.connection.commit()
        return self.get_admission_hold(hold_id)

    def get_admission_hold(self, hold_id: str) -> AdmissionHoldRecord | None:
        """Return one ``admission_holds`` row by its hold id."""
        with self._ctx.lock:
            row = self._ctx.connection.execute(
                """
                SELECT id, attempt_id, step_id, seq, hold_id, bound_tokens,
                       bound_cost_usd, status
                FROM admission_holds
                WHERE hold_id = ?
                """,
                (hold_id,),
            ).fetchone()
        if row is None:
            return None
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

    def list_open_admission_holds(
        self, attempt_id: str
    ) -> tuple[AdmissionHoldRecord, ...]:
        """Return every still-``held`` admission hold for one Attempt."""
        with self._ctx.lock:
            rows = self._ctx.connection.execute(
                """
                SELECT id, attempt_id, step_id, seq, hold_id, bound_tokens,
                       bound_cost_usd, status
                FROM admission_holds
                WHERE attempt_id = ? AND status = ?
                ORDER BY id
                """,
                (attempt_id, ADMISSION_HOLD_HELD),
            ).fetchall()
        return tuple(
            AdmissionHoldRecord(
                id=int(row[0]),
                attempt_id=str(row[1]),
                step_id=str(row[2]),
                seq=int(row[3]),
                hold_id=str(row[4]),
                bound_tokens=int(row[5]),
                bound_cost_usd=float(row[6]),
                status=str(row[7]),
            )
            for row in rows
        )

    def charge_open_admission_holds(self, attempt_id: str) -> int:
        """Charge every still-open hold its worst case (§11.4, §13.2).

        Restart settlement for holds a crash left open (matrix row LIM-8,
        owned by S5/S8; the ledger primitive lands here). Returns the count
        charged.
        """
        with self._ctx.lock:
            cursor = self._ctx.connection.execute(
                """
                UPDATE admission_holds
                SET status = ?, settled_at = ?
                WHERE attempt_id = ? AND status = ?
                """,
                (
                    ADMISSION_HOLD_CHARGED,
                    datetime.now(UTC).isoformat(),
                    attempt_id,
                    ADMISSION_HOLD_HELD,
                ),
            )
            self._ctx.connection.commit()
            return int(cursor.rowcount)
