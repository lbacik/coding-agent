"""Behaviour tests for the read-only Run Ledger reader (issue #435).

The reader opens its own connection in SQLite ``mode=ro``: it can never
write (a write attempt raises ``sqlite3.OperationalError``) and merely
opening it leaves the ledger file's schema and data unchanged. A ledger
written by an older version — one that lacks the ``step_executions``,
``step_effects`` and ``step_transitions`` tables — reads back with empty
step results through :func:`open_offline_ledger`, never with an error.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from coding_agent.ledger.offline import open_offline_ledger
from coding_agent.ledger.reader import RunLedgerReader
from coding_agent.ledger.store import RunLedger

STEP_TABLES = ("step_executions", "step_effects", "step_transitions")


def _snapshot(connection: sqlite3.Connection) -> dict[str, object]:
    """The schema plus row counts: the reader must leave both unchanged."""
    schema = connection.execute(
        "SELECT type, name, sql FROM sqlite_master ORDER BY name"
    ).fetchall()
    counts: dict[str, int] = {}
    tables = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    ]
    for table in tables:
        counts[str(table)] = int(
            connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        )
    return {"schema": [tuple(row) for row in schema], "counts": counts}


def _build_small_ledger(ledger_path: Path) -> None:
    """One open Attempt with a step execution, then close the writer."""
    ledger = RunLedger(ledger_path)
    try:
        ledger.open_attempt(
            "implement#1/1", effective_configuration={"workflow": {}}
        )
        ledger.open_step_execution(
            "implement#1/1", "plan", 1, entry_from_step=None, entry_result=None
        )
    finally:
        ledger.close()


def test_reader_cannot_write_and_leaves_file_unchanged(tmp_path: Path) -> None:
    """A write through the reader raises; schema and data are unchanged."""
    ledger_path = tmp_path / "run-ledger.sqlite3"
    _build_small_ledger(ledger_path)
    probe = sqlite3.connect(ledger_path)
    try:
        before = _snapshot(probe)
    finally:
        probe.close()

    with RunLedgerReader(ledger_path) as reader:
        assert reader.get_attempt("implement#1/1") is not None
        assert len(reader.list_step_executions("implement#1/1")) == 1
        with pytest.raises(sqlite3.OperationalError):
            reader.connection.execute(
                "UPDATE attempts SET state = 'finished'"
                " WHERE attempt_id = 'implement#1/1'"
            )

    probe = sqlite3.connect(ledger_path)
    try:
        after = _snapshot(probe)
    finally:
        probe.close()
    assert after == before


def _drop_step_tables(ledger_path: Path) -> None:
    """Simulate a volume written by an older version (no step tables)."""
    connection = sqlite3.connect(ledger_path)
    try:
        for table in STEP_TABLES:
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        connection.commit()
    finally:
        connection.close()


def _assert_steps_empty(reader: RunLedgerReader, attempt_id: str) -> None:
    """The Attempt reads back with empty step results, not an error."""
    assert reader.get_attempt(attempt_id) is not None
    assert reader.list_step_executions(attempt_id) == ()
    assert reader.list_step_effects(attempt_id) == ()
    assert reader.list_step_transitions(attempt_id) == ()


def test_reader_on_legacy_ledger_reads_empty_steps(tmp_path: Path) -> None:
    """A ledger without step tables reads back empty, not an error."""
    ledger_path = tmp_path / "run-ledger.sqlite3"
    _build_small_ledger(ledger_path)
    _drop_step_tables(ledger_path)

    with RunLedgerReader(ledger_path) as reader:
        _assert_steps_empty(reader, "implement#1/1")


def test_offline_ledger_on_legacy_volume_reads_empty_steps(
    tmp_path: Path,
) -> None:
    """Offline Read completes the schema: empty newer tables, no error."""
    ledger_path = tmp_path / "run-ledger.sqlite3"
    _build_small_ledger(ledger_path)
    _drop_step_tables(ledger_path)

    with open_offline_ledger(ledger_path) as reader:
        _assert_steps_empty(reader, "implement#1/1")


def test_reader_lists_step_effects_in_insertion_order_despite_timestamps(
    tmp_path: Path,
) -> None:
    """Effects read back in intent-insertion order, not key or time order."""
    ledger_path = tmp_path / "run-ledger.sqlite3"
    attempt_id = "implement#1/1"
    ledger = RunLedger(ledger_path)
    try:
        ledger.open_attempt(attempt_id, effective_configuration={"workflow": {}})
        for step_id, revision in (("push-merge", "1" * 40), ("push-fix", "2" * 40)):
            ledger.record_step_effect_intent(
                attempt_id,
                step_id,
                1,
                0,
                rendered_payload=f"push {revision}",
                expected_target={
                    "operation": "commit-and-push",
                    "branch": "feature",
                    "revision": revision,
                },
            )
            ledger.record_step_effect_receipt(
                attempt_id, step_id, 1, 0, remote_id=revision
            )
        assert [r.step_id for r in ledger.list_step_effects(attempt_id)] == [
            "push-merge",
            "push-fix",
        ]
    finally:
        ledger.close()

    # Equal, then backwards, created_at values must not change the order:
    # insertion (rowid) is the sequence, wall-clock time is not.
    connection = sqlite3.connect(ledger_path)
    try:
        connection.execute(
            "UPDATE step_effects SET created_at = '2026-01-01T00:00:00Z'"
        )
        connection.execute(
            "UPDATE step_effects SET created_at = '2025-01-01T00:00:00Z'"
            " WHERE step_id = 'push-fix'"
        )
        connection.commit()
    finally:
        connection.close()

    with RunLedgerReader(ledger_path) as reader:
        assert [r.step_id for r in reader.list_step_effects(attempt_id)] == [
            "push-merge",
            "push-fix",
        ]

    with RunLedgerReader(ledger_path) as reopened:
        assert [r.step_id for r in reopened.list_step_effects(attempt_id)] == [
            "push-merge",
            "push-fix",
        ]
