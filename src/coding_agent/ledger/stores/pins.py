"""Attempt pins and pinned comments."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from coding_agent.ledger.records import (
    AttemptPin,
    PinnedCommentSet,
)
from coding_agent.ledger.stores.context import LedgerContext

if TYPE_CHECKING:
    from coding_agent.inputs.comments import CommentRole, PinnedComment
    from coding_agent.inputs.linked_issue import (
        LinkedIssueAbsentReason,
        LinkedIssueCommentsAbsentReason,
        LinkedIssueCommentsPin,
        LinkedIssuePin,
        LinkedIssueSource,
    )

__all__ = ['PinStore']


class PinStore:
    """Attempt pins and pinned comments."""

    def __init__(self, ctx: LedgerContext) -> None:
        self._ctx = ctx

    def record_attempt_pin(self, pin: AttemptPin) -> AttemptPin:
        """Record the input state pinned at Claim, once (§5.1, §6, §7).

        The first record wins: a repeated Claim for the same Attempt id
        returns the stored pin, so recovery never re-pins a confirmed
        Attempt. ``n`` is never reused (§6.3), so a repeated record for one
        id always carries the same pins.
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT OR IGNORE INTO attempt_pins
                    (attempt_id, workflow_id, input_type, input_number,
                     title, body, fingerprint, base_revision,
                     base_tip, input_head, head_branch, base_branch,
                     selection_actor, selection_actor_id, selection_actor_type,
                     selection_actor_at, identity_mode, created_at,
                     relay_source_attempt,
                     pickup_source_attempt, pickup_ref, pickup_work_commit,
                     pickup_used, pickup_limit,
                     ci_status_result, ci_status_sha,
                     resume_source_attempt, resume_head_sha,
                     resume_used, resume_limit, resume_reason, relay_rounds,
                     relay_note, relay_source_issue)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pin.attempt_id,
                    pin.workflow_id,
                    pin.input_type,
                    pin.input_number,
                    pin.title,
                    pin.body,
                    pin.fingerprint,
                    pin.base_revision,
                    pin.base_tip,
                    pin.input_head,
                    pin.head_branch,
                    pin.base_branch,
                    pin.selection_actor,
                    pin.selection_actor_id,
                    pin.selection_actor_type,
                    pin.selection_actor_at,
                    pin.identity_mode,
                    datetime.now(UTC).isoformat(),
                    pin.relay_source_attempt,
                    pin.pickup_source_attempt,
                    pin.pickup_ref,
                    pin.pickup_work_commit,
                    pin.pickup_used,
                    pin.pickup_limit,
                    pin.ci_status_result,
                    pin.ci_status_sha,
                    pin.resume_source_attempt,
                    pin.resume_head_sha,
                    pin.resume_used,
                    pin.resume_limit,
                    pin.resume_reason,
                    pin.relay_rounds,
                    pin.relay_note,
                    pin.relay_source_issue,
                ),
            )
            self._ctx.connection.commit()
        stored = self.get_attempt_pin(pin.attempt_id)
        assert stored is not None
        return stored

    def get_attempt_pin(self, attempt_id: str) -> AttemptPin | None:
        """Return the recorded pins for one Attempt, if any (§7)."""
        with self._ctx.lock:
            row = self._ctx.connection.execute(
                """
                SELECT attempt_id, workflow_id, input_type, input_number,
                       title, body, fingerprint, base_revision,
                       base_tip, input_head, head_branch, base_branch,
                       selection_actor, selection_actor_id, selection_actor_type,
                       selection_actor_at, identity_mode, relay_source_attempt,
                       pickup_source_attempt, pickup_ref, pickup_work_commit,
                       pickup_used, pickup_limit,
                       ci_status_result, ci_status_sha,
                       resume_source_attempt, resume_head_sha,
                       resume_used, resume_limit, resume_reason, relay_rounds,
                       relay_note, relay_source_issue
                FROM attempt_pins WHERE attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()
        if row is None:
            return None
        assert isinstance(row, tuple)
        return AttemptPin(
            attempt_id=str(row[0]),
            workflow_id=str(row[1]),
            input_type=str(row[2]),
            input_number=int(row[3]),
            title=str(row[4]),
            body=str(row[5]),
            fingerprint=str(row[6]),
            base_revision=str(row[7]),
            base_tip=str(row[8]) if row[8] is not None else None,
            input_head=str(row[9]) if row[9] is not None else None,
            head_branch=str(row[10]) if row[10] is not None else None,
            base_branch=str(row[11]) if row[11] is not None else None,
            selection_actor=str(row[12]) if row[12] is not None else None,
            selection_actor_id=int(row[13]) if row[13] is not None else None,
            selection_actor_type=str(row[14]) if row[14] is not None else None,
            selection_actor_at=str(row[15]) if row[15] is not None else None,
            identity_mode=str(row[16]) if row[16] is not None else None,
            relay_source_attempt=str(row[17]) if row[17] is not None else None,
            pickup_source_attempt=str(row[18]) if row[18] is not None else None,
            pickup_ref=str(row[19]) if row[19] is not None else None,
            pickup_work_commit=str(row[20]) if row[20] is not None else None,
            pickup_used=int(row[21]) if row[21] is not None else None,
            pickup_limit=int(row[22]) if row[22] is not None else None,
            ci_status_result=str(row[23]) if len(row) > 23 and row[23] is not None else None,
            ci_status_sha=str(row[24]) if len(row) > 24 and row[24] is not None else None,
            resume_source_attempt=str(row[25]) if len(row) > 25 and row[25] is not None else None,
            resume_head_sha=str(row[26]) if len(row) > 26 and row[26] is not None else None,
            resume_used=int(row[27]) if len(row) > 27 and row[27] is not None else None,
            resume_limit=int(row[28]) if len(row) > 28 and row[28] is not None else None,
            resume_reason=str(row[29]) if len(row) > 29 and row[29] is not None else None,
            relay_rounds=str(row[30]) if len(row) > 30 and row[30] is not None else None,
            relay_note=str(row[31]) if len(row) > 31 and row[31] is not None else None,
            relay_source_issue=int(row[32])
            if len(row) > 32 and row[32] is not None
            else None,
        )

    def record_pinned_comments(
        self,
        attempt_id: str,
        comments: Sequence[PinnedComment],
        *,
        issue_author_id: int | None,
        owner_id: int | None,
        agent_id: int | None,
    ) -> str:
        """Record the Trusted Comments pinned at Claim, once (§7.4, ADR 0035).

        One ``pinned_comment_sets`` row (the whole-set digest, the count and
        the three numeric identity ids the selector ran under, so the
        terminal comment can disclose late comments) plus one
        ``pinned_input_comments`` row per comment (id, role, author id,
        timestamps, full body raw like the input pins, content digest and
        the publishing Workflow id). The first record wins: ``INSERT OR
        IGNORE`` on both tables, so recovery never re-pins a confirmed
        Attempt. Returns the whole-set digest. Attempts recorded before
        this change simply have no set row: the getters read back ``None``.
        """
        from coding_agent.inputs.comments import comments_set_digest

        set_digest = comments_set_digest(comments)
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT OR IGNORE INTO pinned_comment_sets
                    (attempt_id, set_digest, comment_count,
                     issue_author_id, owner_id, agent_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    set_digest,
                    len(comments),
                    issue_author_id,
                    owner_id,
                    agent_id,
                    datetime.now(UTC).isoformat(),
                ),
            )
            for comment in comments:
                self._ctx.connection.execute(
                    """
                    INSERT OR IGNORE INTO pinned_input_comments
                        (attempt_id, comment_id, role, author_id,
                         created_at, updated_at, edited, body, digest,
                         workflow_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        comment.comment_id,
                        comment.role,
                        comment.author_id,
                        comment.created_at,
                        comment.updated_at,
                        1 if comment.edited else 0,
                        comment.body,
                        comment.digest,
                        comment.workflow_id,
                    ),
                )
            self._ctx.connection.commit()
        return set_digest

    def get_pinned_comment_set(self, attempt_id: str) -> PinnedCommentSet | None:
        """Return the pinned comment set record for one Attempt, if any (§7.4).

        ``None`` where no set row exists: the Attempt predates Trusted
        Comment pins or its Workflow declares no ``input.comments`` step —
        both read as absent, never as a failure.
        """
        with self._ctx.lock:
            try:
                row = self._ctx.connection.execute(
                    """
                    SELECT attempt_id, set_digest, comment_count,
                           issue_author_id, owner_id, agent_id
                    FROM pinned_comment_sets WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
            except sqlite3.Error:
                return None
        if row is None:
            return None
        assert isinstance(row, tuple)
        return PinnedCommentSet(
            attempt_id=str(row[0]),
            set_digest=str(row[1]),
            comment_count=int(row[2]),
            issue_author_id=int(row[3]) if row[3] is not None else None,
            owner_id=int(row[4]) if row[4] is not None else None,
            agent_id=int(row[5]) if row[5] is not None else None,
        )

    def get_pinned_comments(self, attempt_id: str) -> list[PinnedComment] | None:
        """Return the pinned Trusted Comments for one Attempt, if any (§7.4).

        ``None`` where no set row exists (an older Attempt, or a Workflow
        with no declaring step); otherwise the pinned comments oldest
        first — an empty list where the pin held no Trusted Comments.
        """
        from coding_agent.inputs.comments import PinnedComment

        if self.get_pinned_comment_set(attempt_id) is None:
            return None
        with self._ctx.lock:
            try:
                rows = self._ctx.connection.execute(
                    """
                    SELECT comment_id, role, author_id, created_at,
                           updated_at, edited, body, digest, workflow_id
                    FROM pinned_input_comments
                    WHERE attempt_id = ? ORDER BY comment_id ASC
                    """,
                    (attempt_id,),
                ).fetchall()
            except sqlite3.Error:
                return None
        pinned: list[PinnedComment] = []
        for row in rows:
            assert isinstance(row, tuple)
            pinned.append(
                PinnedComment(
                    comment_id=int(row[0]),
                    role=cast("CommentRole", str(row[1])),
                    author_id=int(row[2]) if row[2] is not None else None,
                    created_at=str(row[3]),
                    updated_at=str(row[4]) if row[4] is not None else None,
                    edited=bool(row[5]),
                    body=str(row[6]),
                    digest=str(row[7]),
                    workflow_id=str(row[8]) if row[8] is not None else None,
                )
            )
        return pinned

    def record_pinned_linked_issue(
        self, attempt_id: str, pin: LinkedIssuePin
    ) -> None:
        """Record the linked-issue resolution pinned at Claim, once (§7.2).

        One ``pinned_linked_issues`` row per declaring Attempt, present
        (full title and body raw like the input pins) or absent with its
        reason. The first record wins: ``INSERT OR IGNORE``, so recovery
        never re-pins a confirmed Attempt. Attempts recorded before this
        change, and Workflows that never declared the input, simply
        have no row: the getter reads back ``None``.
        """
        with self._ctx.lock:
            self._ctx.connection.execute(
                """
                INSERT OR IGNORE INTO pinned_linked_issues
                    (attempt_id, present, absent_reason, issue_number,
                     title, body, source, digest, author_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    1 if pin.present else 0,
                    pin.absent_reason,
                    pin.issue_number,
                    pin.title,
                    pin.body,
                    pin.source,
                    pin.digest,
                    pin.author_id,
                    datetime.now(UTC).isoformat(),
                ),
            )
            self._ctx.connection.commit()

    def get_pinned_linked_issue(
        self, attempt_id: str
    ) -> LinkedIssuePin | None:
        """Return the pinned linked issue for one Attempt, if any (§7.2).

        ``None`` where no row exists (an older Attempt, or a Workflow
        with no ``input.linked-issue`` step); otherwise the resolution,
        absent-with-reason included.
        """
        from coding_agent.inputs.linked_issue import LinkedIssuePin

        with self._ctx.lock:
            try:
                row = self._ctx.connection.execute(
                    """
                    SELECT present, absent_reason, issue_number, title,
                           body, source, digest, author_id
                    FROM pinned_linked_issues
                    WHERE attempt_id = ?
                    """,
                    (attempt_id,),
                ).fetchone()
            except sqlite3.Error:
                try:
                    row = self._ctx.connection.execute(
                        """
                        SELECT present, absent_reason, issue_number, title,
                               body, source, digest
                        FROM pinned_linked_issues
                        WHERE attempt_id = ?
                        """,
                        (attempt_id,),
                    ).fetchone()
                except sqlite3.Error:
                    return None
        if row is None:
            return None
        assert isinstance(row, tuple)
        return LinkedIssuePin(
            present=bool(row[0]),
            absent_reason=cast(
                "LinkedIssueAbsentReason", str(row[1])
            )
            if row[1] is not None
            else None,
            issue_number=int(row[2]) if row[2] is not None else None,
            title=str(row[3]),
            body=str(row[4]),
            source=cast("LinkedIssueSource", str(row[5]))
            if row[5] is not None
            else None,
            digest=str(row[6]) if row[6] is not None else None,
            author_id=int(row[7])
            if len(row) > 7 and row[7] is not None
            else None,
        )

    def record_pinned_linked_issue_comments(
        self, attempt_id: str, pin: LinkedIssueCommentsPin
    ) -> LinkedIssueCommentsPin:
        """Record the linked issue's Trusted Comments, once as a whole (§7.2).

        One ``pinned_linked_issue_comment_sets`` row (availability or
        reason, the linked issue number where resolved, the whole-set
        digest, the count and the three numeric identity ids the
        selector ran under) plus one comment row per pinned comment.
        The set is recorded atomically and first-wins as a whole: the
        existing set row is checked inside the lock before any row is
        inserted, so a later set can never merge into the stored one,
        and re-recording returns the stored snapshot.
        """
        with self._ctx.lock:
            existing = self._get_pinned_linked_issue_comments_locked(attempt_id)
            if existing is not None:
                return existing
            self._ctx.connection.execute(
                """
                INSERT INTO pinned_linked_issue_comment_sets
                    (attempt_id, present, absent_reason, issue_number,
                     set_digest, comment_count, issue_author_id, owner_id,
                     agent_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    1 if pin.present else 0,
                    pin.absent_reason,
                    pin.issue_number,
                    pin.digest,
                    len(pin.comments),
                    pin.issue_author_id,
                    pin.owner_id,
                    pin.agent_id,
                    datetime.now(UTC).isoformat(),
                ),
            )
            for comment in pin.comments:
                self._ctx.connection.execute(
                    """
                    INSERT INTO pinned_linked_issue_comments
                        (attempt_id, comment_id, role, author_id,
                         created_at, updated_at, edited, body, digest,
                         workflow_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        attempt_id,
                        comment.comment_id,
                        comment.role,
                        comment.author_id,
                        comment.created_at,
                        comment.updated_at,
                        1 if comment.edited else 0,
                        comment.body,
                        comment.digest,
                        comment.workflow_id,
                    ),
                )
            self._ctx.connection.commit()
        return pin

    def get_pinned_linked_issue_comments(
        self, attempt_id: str
    ) -> LinkedIssueCommentsPin | None:
        """Return the pinned linked-issue comments for one Attempt, if any.

        ``None`` where no set row exists (an older Attempt, or a
        Workflow with no ``input.linked-issue.comments`` step);
        otherwise the snapshot, unavailable-with-reason included.
        """
        with self._ctx.lock:
            return self._get_pinned_linked_issue_comments_locked(attempt_id)

    def _get_pinned_linked_issue_comments_locked(
        self, attempt_id: str
    ) -> LinkedIssueCommentsPin | None:
        """Read the stored comments snapshot; caller holds the ledger lock."""
        from coding_agent.inputs.comments import PinnedComment
        from coding_agent.inputs.linked_issue import LinkedIssueCommentsPin

        try:
            row = self._ctx.connection.execute(
                """
                SELECT present, absent_reason, issue_number, set_digest,
                       issue_author_id, owner_id, agent_id
                FROM pinned_linked_issue_comment_sets
                WHERE attempt_id = ?
                """,
                (attempt_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        assert isinstance(row, tuple)
        comments: tuple[PinnedComment, ...] = ()
        if bool(row[0]):
            rows = self._ctx.connection.execute(
                """
                SELECT comment_id, role, author_id, created_at,
                       updated_at, edited, body, digest, workflow_id
                FROM pinned_linked_issue_comments
                WHERE attempt_id = ? ORDER BY comment_id ASC
                """,
                (attempt_id,),
            ).fetchall()
            comments = tuple(
                PinnedComment(
                    comment_id=int(item[0]),
                    role=cast("CommentRole", str(item[1])),
                    author_id=int(item[2]) if item[2] is not None else None,
                    created_at=str(item[3]),
                    updated_at=str(item[4]) if item[4] is not None else None,
                    edited=bool(item[5]),
                    body=str(item[6]),
                    digest=str(item[7]),
                    workflow_id=str(item[8]) if item[8] is not None else None,
                )
                for item in rows
            )
        return LinkedIssueCommentsPin(
            present=bool(row[0]),
            absent_reason=cast(
                "LinkedIssueCommentsAbsentReason", str(row[1])
            )
            if row[1] is not None
            else None,
            issue_number=int(row[2]) if row[2] is not None else None,
            comments=comments,
            digest=str(row[3]) if row[3] is not None else None,
            issue_author_id=int(row[4]) if row[4] is not None else None,
            owner_id=int(row[5]) if row[5] is not None else None,
            agent_id=int(row[6]) if row[6] is not None else None,
        )
