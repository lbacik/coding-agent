"""Run Ledger schema setup and migrations (contract §13.1, §17)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from coding_agent.ledger.stores.context import LedgerContext
from coding_agent.ledger.stores.types import (
    LEDGER_SCHEMA_VERSION,
)

if TYPE_CHECKING:
    pass

__all__ = ['SchemaStore']


class SchemaStore:
    """Run Ledger schema setup and migrations (contract §13.1, §17)."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

    def ensure_outcomes_columns(self) -> None:
        """Add the M4 body columns to ``outcomes`` rows written before M4.

        Tables are created with ``CREATE TABLE IF NOT EXISTS`` and there is no
        schema version (§17): a ledger file opened by an earlier slice holds an
        ``outcomes`` table with only ``(attempt_id, outcome, reason,
        created_at)``. The new columns carry defaults, so old rows read back
        as an empty pull-request body and no writes.
        """
        existing = {
            str(row[1])
            for row in self._ctx.connection.execute("PRAGMA table_info(outcomes)").fetchall()
        }
        for column, default in (
            ("pull_request_body", "''"),
            ("terminal_comment_body", "''"),
            ("writes", "'[]'"),
        ):
            if column not in existing:
                self._ctx.connection.execute(
                    f"ALTER TABLE outcomes ADD COLUMN {column} TEXT NOT NULL DEFAULT {default}"
                )
        self._ctx.connection.commit()

    def ensure_attempts_columns(self) -> None:
        """Add later ``attempts`` columns to ledger files written before them.

        Contract: ``docs/contract/mvp-runtime-contract.md`` §5 (the Run
        Ledger decides whose assignment it is) and §17 (no schema version: a
        ledger file opened by an earlier slice holds an ``attempts`` table
        without this column). The ``assigned_by_us`` column is nullable, so
        old rows read back as "not recorded as ours" and the Worker's
        assignment is never removed for them (C-OUT-1). The
        ``responses_without_usage`` counter defaults to zero, so Attempts
        recorded before truthful-usage accounting read back as complete.
        """
        existing = {
            str(row[1])
            for row in self._ctx.connection.execute("PRAGMA table_info(attempts)").fetchall()
        }
        if "assigned_by_us" not in existing:
            self._ctx.connection.execute("ALTER TABLE attempts ADD COLUMN assigned_by_us INTEGER")
        if "responses_without_usage" not in existing:
            self._ctx.connection.execute(
                "ALTER TABLE attempts ADD COLUMN responses_without_usage"
                " INTEGER NOT NULL DEFAULT 0"
            )
        if "responses_with_unreported_cache_write" not in existing:
            self._ctx.connection.execute(
                "ALTER TABLE attempts ADD COLUMN responses_with_unreported_cache_write"
                " INTEGER NOT NULL DEFAULT 0"
            )
        if "content_refs" not in existing:
            self._ctx.connection.execute(
                "ALTER TABLE attempts ADD COLUMN content_refs TEXT NOT NULL DEFAULT '{}'"
            )
        self._ctx.connection.commit()

    def ensure_ledger_schema(self) -> None:
        """Stamp the explicit schema version on first versioned open (§13.1).

        Step-workflow contract §13.1 (matrix row REC-3): the ledger carries
        an explicit schema version and its evolution is additive. A ledger
        file written before versioning gains the ``ledger_schema`` table
        holding ``LEDGER_SCHEMA_VERSION`` on open; the MVP tables are
        untouched, so the old runtime keeps working until S10.
        """
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_schema (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL
            )
            """
        )
        row = self._ctx.connection.execute(
            "SELECT version FROM ledger_schema WHERE id = 1"
        ).fetchone()
        if row is None:
            self._ctx.connection.execute(
                "INSERT INTO ledger_schema (id, version) VALUES (1, ?)",
                (LEDGER_SCHEMA_VERSION,),
            )
        self._ctx.connection.commit()

    def ensure_step_tables(self) -> None:
        """Create the step-workflow recording tables (contract §13.2, §14.1).

        Additive: ``CREATE TABLE IF NOT EXISTS`` beside the MVP tables, so
        a ledger file written by the MVP runtime opens unchanged and the
        old runtime keeps working until S10 (matrix row REC-3).
        """
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS step_executions (
                attempt_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                entry_from_step TEXT,
                entry_result TEXT,
                state TEXT NOT NULL,
                result TEXT,
                payload TEXT,
                facts TEXT,
                usage TEXT,
                limit_fact TEXT,
                opened_at TEXT NOT NULL,
                ended_at TEXT,
                PRIMARY KEY (attempt_id, step_id, seq)
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS step_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id TEXT NOT NULL,
                from_step TEXT,
                result TEXT,
                to_step TEXT,
                to_end TEXT,
                kind TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS admission_holds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                hold_id TEXT NOT NULL UNIQUE,
                bound_tokens INTEGER NOT NULL,
                bound_cost_usd REAL NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                settled_at TEXT
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS step_effects (
                attempt_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                execution_number INTEGER NOT NULL,
                ordinal INTEGER NOT NULL,
                status TEXT NOT NULL,
                rendered_payload TEXT NOT NULL,
                expected_target TEXT NOT NULL,
                remote_id TEXT,
                payload_digest TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (attempt_id, step_id, execution_number, ordinal)
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS attempt_pins (
                attempt_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                input_type TEXT NOT NULL,
                input_number INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                base_revision TEXT NOT NULL,
                base_tip TEXT,
                input_head TEXT,
                head_branch TEXT,
                base_branch TEXT,
                selection_actor TEXT,
                selection_actor_id INTEGER,
                selection_actor_type TEXT,
                selection_actor_at TEXT,
                identity_mode TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        # Additive: ledgers written before Relay (#716) hold no such column.
        pin_columns = {
            str(row[1])
            for row in self._ctx.connection.execute(
                "PRAGMA table_info(attempt_pins)"
            ).fetchall()
        }
        if "relay_source_attempt" not in pin_columns:
            self._ctx.connection.execute(
                "ALTER TABLE attempt_pins ADD COLUMN relay_source_attempt TEXT"
            )
        # Additive: ledgers written before the Continuation counter fix hold
        # no pickup source columns; a Continuation pin records the claimed
        # offer's ref, work commit and counter evidence (§17).
        for column, column_type in (
            ("pickup_source_attempt", "TEXT"),
            ("pickup_ref", "TEXT"),
            ("pickup_work_commit", "TEXT"),
            ("pickup_used", "INTEGER"),
            ("pickup_limit", "INTEGER"),
            ("ci_status_result", "TEXT"),
            ("ci_status_sha", "TEXT"),
            ("resume_source_attempt", "TEXT"),
            ("resume_head_sha", "TEXT"),
            ("resume_used", "INTEGER"),
            ("resume_limit", "INTEGER"),
            ("resume_reason", "TEXT"),
            ("relay_rounds", "TEXT"),
            ("relay_note", "TEXT"),
            ("relay_source_issue", "INTEGER"),
        ):
            if column not in pin_columns:
                self._ctx.connection.execute(
                    f"ALTER TABLE attempt_pins ADD COLUMN {column} {column_type}"
                )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS attempt_merge_state (
                attempt_id TEXT PRIMARY KEY,
                base_tip TEXT NOT NULL,
                auto_tree TEXT NOT NULL,
                conflicted_paths TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pinned_comment_sets (
                attempt_id TEXT PRIMARY KEY,
                set_digest TEXT NOT NULL,
                comment_count INTEGER NOT NULL,
                issue_author_id INTEGER,
                owner_id INTEGER,
                agent_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pinned_input_comments (
                attempt_id TEXT NOT NULL,
                comment_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                author_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT,
                edited INTEGER NOT NULL,
                body TEXT NOT NULL,
                digest TEXT NOT NULL,
                workflow_id TEXT,
                PRIMARY KEY (attempt_id, comment_id)
            )
            """
        )
        # Additive: the linked issue pinned at a pull-request Claim
        # (ADR 0046). One row per Attempt that declared the input,
        # present or absent-with-reason; none where undeclared.
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pinned_linked_issues (
                attempt_id TEXT PRIMARY KEY,
                present INTEGER NOT NULL,
                absent_reason TEXT,
                issue_number INTEGER,
                title TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                source TEXT,
                digest TEXT,
                author_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        # ADR 0052: the linked issue author's numeric id, retained from
        # the Claim fetch as the trust anchor for its comments, on
        # ledger files written before it was recorded.
        linked_columns = {
            str(row[1])
            for row in self._ctx.connection.execute(
                "PRAGMA table_info(pinned_linked_issues)"
            ).fetchall()
        }
        if "author_id" not in linked_columns:
            self._ctx.connection.execute(
                "ALTER TABLE pinned_linked_issues ADD COLUMN author_id INTEGER"
            )
        # Additive: the Trusted Comments on the linked issue pinned at
        # a pull-request Claim (ADR 0052). Kept apart from
        # ``pinned_comment_sets``/``pinned_input_comments`` so
        # finalisation never misreads them as late comments on the
        # pull request itself. One set row per declaring Attempt,
        # available or unavailable-with-reason; comment rows as the
        # existing pinned-comment shape.
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pinned_linked_issue_comment_sets (
                attempt_id TEXT PRIMARY KEY,
                present INTEGER NOT NULL,
                absent_reason TEXT,
                issue_number INTEGER,
                set_digest TEXT,
                comment_count INTEGER NOT NULL,
                issue_author_id INTEGER,
                owner_id INTEGER,
                agent_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pinned_linked_issue_comments (
                attempt_id TEXT NOT NULL,
                comment_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                author_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT,
                edited INTEGER NOT NULL,
                body TEXT NOT NULL,
                digest TEXT NOT NULL,
                workflow_id TEXT,
                PRIMARY KEY (attempt_id, comment_id)
            )
            """
        )
        self._ctx.connection.commit()

    def ensure_core_tables(self) -> None:
        """Create the MVP core tables (contract §17).

        ``run_ledger_events``, ``attempts`` and ``outcomes`` are the
        original ledger tables: additive ``CREATE TABLE IF NOT EXISTS``
        so existing state volumes open without migration.
        """
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS run_ledger_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT,
                artifact_ref TEXT,
                diff_ref TEXT,
                remaining_budget TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS attempts (
                attempt_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                effective_configuration TEXT NOT NULL,
                effective_configuration_digest TEXT NOT NULL,
                fingerprint TEXT,
                base_revision TEXT,
                agent_identity_id INTEGER,
                assigned_by_us INTEGER,
                responses_without_usage INTEGER NOT NULL DEFAULT 0,
                responses_with_unreported_cache_write INTEGER NOT NULL DEFAULT 0,
                content_refs TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS outcomes (
                attempt_id TEXT PRIMARY KEY,
                outcome TEXT NOT NULL,
                reason TEXT NOT NULL,
                pull_request_body TEXT NOT NULL DEFAULT '',
                terminal_comment_body TEXT NOT NULL DEFAULT '',
                writes TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )
            """
        )
        self._ctx.connection.commit()

    def ensure_all(self) -> None:
        """Create every ledger table and run every additive migration.

        The facade calls this once on open: core tables, column
        migrations, step tables, the schema version stamp, then the
        operator tables sharing this SQLite file. Each step commits on
        its own so a partial failure still leaves a usable volume.
        """
        self.ensure_core_tables()
        self.ensure_outcomes_columns()
        self.ensure_attempts_columns()
        # The legacy ``effects`` table is retired: new ledgers do not create
        # it, and the runtime never reads or writes it. Ledger files that
        # already carry the table keep it and its rows untouched on open
        # (additive schema evolution, §13.1).
        self.ensure_step_tables()
        self.ensure_ledger_schema()
        from coding_agent.operator.commands import ensure_operator_tables

        ensure_operator_tables(self._ctx.connection)
        try:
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
        except Exception:
            pass
        try:
            from coding_agent.operator.events import ensure_operator_events_table

            ensure_operator_events_table(self._ctx.connection)
        except Exception:
            pass
        try:
            self._ctx.connection.commit()
        except Exception:
            pass

    def schema_version(self) -> int:
        """The explicit Run Ledger schema version (§13.1, REC-3)."""
        with self._ctx.lock:
            row = self._ctx.connection.execute(
                "SELECT version FROM ledger_schema WHERE id = 1"
            ).fetchone()
        if row is None:
            return LEDGER_SCHEMA_VERSION
        return int(row[0])

    def table_names(self) -> tuple[str, ...]:
        with self._ctx.lock:
            rows = self._ctx.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
        return tuple(str(row[0]) for row in rows)
