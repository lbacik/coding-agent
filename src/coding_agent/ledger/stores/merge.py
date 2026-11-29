"""Pending second-parent state for pull-request Attempts (§10.8)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from coding_agent.ledger.records import (
    MergePending,
)
from coding_agent.ledger.stores.context import LedgerContext

if TYPE_CHECKING:
    pass

__all__ = ['MergePendingStore']


class MergePendingStore:
    """Pending second-parent state for pull-request Attempts (§10.8)."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

    def record_merge_pending(
        self,
        attempt_id: str,
        *,
        base_tip: str,
        auto_tree: str,
        conflicted_paths: tuple[str, ...] | list[str],
    ) -> None:
        """Record the pending second parent of a pull-request Attempt (§10.8).

        Written by ``update-from-base`` after the merge; read back by
        ``commit-and-push`` and by recovery. One row per Attempt: recording
        again replaces the earlier row.
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT INTO attempt_merge_state
                    (attempt_id, base_tip, auto_tree, conflicted_paths, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id) DO UPDATE SET
                    base_tip = excluded.base_tip,
                    auto_tree = excluded.auto_tree,
                    conflicted_paths = excluded.conflicted_paths,
                    created_at = excluded.created_at
                """,
                (
                    attempt_id,
                    base_tip,
                    auto_tree,
                    json.dumps(list(conflicted_paths)),
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()

    def get_merge_pending(self, attempt_id: str) -> MergePending | None:
        """Return the pending second parent of one Attempt, if any (§10.8)."""
        with self._ctx.lock:
            row = self._ctx.connection.execute(
                """
                SELECT attempt_id, base_tip, auto_tree, conflicted_paths
                FROM attempt_merge_state WHERE attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()
        if row is None:
            return None
        assert isinstance(row, tuple)
        try:
            raw_paths = json.loads(str(row[3]))
        except (json.JSONDecodeError, TypeError, ValueError):
            raw_paths = []
        paths = tuple(str(entry) for entry in raw_paths) if isinstance(raw_paths, list) else ()
        return MergePending(
            attempt_id=str(row[0]),
            base_tip=str(row[1]),
            auto_tree=str(row[2]),
            conflicted_paths=paths,
        )

    def clear_merge_pending(self, attempt_id: str) -> None:
        """Discard the pending second parent of one Attempt (§10.8).

        Used when the merge commit that consumes it is created. An Attempt
        that ends without pushing leaves its row behind; a new Attempt id
        never reuses it.
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                "DELETE FROM attempt_merge_state WHERE attempt_id = ?",
                (attempt_id,),
            )
            self._ctx.connection.commit()
