"""Provider response evidence (truthful-usage counters and usage reads)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

from coding_agent.ledger import queries as _ledger_queries
from coding_agent.ledger.stores.context import LedgerContext

if TYPE_CHECKING:
    pass

__all__ = ['ProviderEvidenceStore']


class ProviderEvidenceStore:
    """Provider response evidence (truthful-usage counters and usage reads)."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

    def record_response_without_usage(self, attempt_id: str) -> int:
        """Count one model response that settled at its worst case (§11.4).

        Truthful-usage accounting: every model response without usage
        metadata — or with partial usage — is charged its Admission hold's
        worst case, and increments this Attempt's durable counter, so the
        Status Snapshot reports its token and cost figures as
        ``upper-bound`` with a reason instead of a measured zero. The
        counter lives on the ``attempts`` row, so a Worker restart reads
        back the same count from the ledger file.
        """
        with self._ctx.lock:
            try:
                self._ctx.connection.execute(
                    "UPDATE attempts SET responses_without_usage = "
                    "COALESCE(responses_without_usage, 0) + 1 "
                    "WHERE attempt_id = ?",
                    (attempt_id,),
                )
                self._ctx.connection.commit()
            except sqlite3.OperationalError:
                try:
                    self._ctx.connection.execute(
                        "ALTER TABLE attempts ADD COLUMN responses_without_usage"
                        " INTEGER NOT NULL DEFAULT 0"
                    )
                    self._ctx.connection.execute(
                        "UPDATE attempts SET responses_without_usage = "
                        "COALESCE(responses_without_usage, 0) + 1 "
                        "WHERE attempt_id = ?",
                        (attempt_id,),
                    )
                    self._ctx.connection.commit()
                except sqlite3.Error:
                    try:
                        self._ctx.connection.rollback()
                    except sqlite3.Error:
                        pass
            row = self._ctx.connection.execute(
                "SELECT responses_without_usage FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        if row is None or row[0] is None:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    def get_responses_without_usage(self, attempt_id: str) -> int:
        """How many model responses for ``attempt_id`` settled at worst case.

        Zero where the Attempt is unknown or predates truthful-usage
        accounting: an old row without the counter reads back as complete,
        never as a failure.
        """
        with self._ctx.lock:
            return _ledger_queries.get_responses_without_usage(
                self._ctx.connection, attempt_id
            )

    def record_response_with_unreported_cache_write(self, attempt_id: str) -> int:
        """Count one gateway response with an unreported cache write (§11.4).

        The response keeps its reported token buckets — effective tokens stay
        true — while its uncached remainder prices at max(input, cache-write).
        The counter is the ledger marker the Status Snapshot reads: any
        positive count reports the Attempt's token and cost figures as
        ``upper-bound``. The counter lives on the ``attempts`` row, so a
        Worker restart reads back the same count from the ledger file.
        """
        with self._ctx.lock:
            try:
                self._ctx.connection.execute(
                    "UPDATE attempts SET responses_with_unreported_cache_write = "
                    "COALESCE(responses_with_unreported_cache_write, 0) + 1 "
                    "WHERE attempt_id = ?",
                    (attempt_id,),
                )
                self._ctx.connection.commit()
            except sqlite3.OperationalError:
                try:
                    self._ctx.connection.execute(
                        "ALTER TABLE attempts ADD COLUMN "
                        "responses_with_unreported_cache_write"
                        " INTEGER NOT NULL DEFAULT 0"
                    )
                    self._ctx.connection.execute(
                        "UPDATE attempts SET responses_with_unreported_cache_write = "
                        "COALESCE(responses_with_unreported_cache_write, 0) + 1 "
                        "WHERE attempt_id = ?",
                        (attempt_id,),
                    )
                    self._ctx.connection.commit()
                except sqlite3.Error:
                    try:
                        self._ctx.connection.rollback()
                    except sqlite3.Error:
                        pass
            try:
                row = self._ctx.connection.execute(
                    "SELECT responses_with_unreported_cache_write FROM attempts"
                    " WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
            except sqlite3.Error:
                return 0
        if row is None or row[0] is None:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    def get_responses_with_unreported_cache_write(self, attempt_id: str) -> int:
        """How many gateway responses left their cache write unreported.

        Zero where the Attempt is unknown or predates the gateway metering:
        an old row without the counter reads back as exact, never as a bound.
        """
        with self._ctx.lock:
            return _ledger_queries.get_responses_with_unreported_cache_write(
                self._ctx.connection, attempt_id
            )

    def get_latest_usage(self, attempt_id: str) -> dict[str, Any] | None:
        """The newest ``usage`` record payload for one Attempt, if any.

        The durable read-back of the Attempt usage flush
        (:meth:`record_usage`): a Worker restart resumes the Attempt meter
        from the last flush instead of restarting from zero.
        """
        with self._ctx.lock:
            return _ledger_queries.get_latest_usage(self._ctx.connection, attempt_id)
