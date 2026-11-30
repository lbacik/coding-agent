"""Shared tracker helpers: one copy of the duplicated port rules.

Seam: ``coding_agent.inputs.tracker_common`` next to the ports, exercised
directly and through each tracker's port (GitHub and Jira).
"""

from __future__ import annotations

from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.port import InputComment
from coding_agent.inputs.tracker_common import (
    body_carries_any_marker,
    comment_author_is_agent,
    copy_posted_comment,
    find_owned_marker_comment,
    is_idempotent_missing,
    marker_present_in_body,
    opaque_author_is_agent,
    should_skip_label_write,
)


def _comment(
    comment_id: int = 7,
    body: str = "hello",
    author_login: str = "agent",
    author_id: int | None = 42,
    marker_present: bool = False,
) -> InputComment:
    return InputComment(
        comment_id=comment_id,
        body=body,
        author_login=author_login,
        author_id=author_id,
        marker_present=marker_present,
        created_at="2026-10-01T00:00:00Z",
        updated_at=None,
    )


def _marker_text() -> str:
    marker = AttemptMarker(
        attempt="wf#7/1", kind="claim", step="", execution_number=0, ordinal=1
    )
    return format_attempt_marker(marker)


def test_numeric_id_decides_where_bound() -> None:
    assert comment_author_is_agent(
        agent_id=42, agent_login="agent", author_id=42, author_login="someone-else"
    )
    assert not comment_author_is_agent(
        agent_id=42, agent_login="agent", author_id=43, author_login="agent"
    )


def test_login_decides_without_numeric_id() -> None:
    assert comment_author_is_agent(
        agent_id=None, agent_login="agent", author_id=99, author_login="agent"
    )
    assert not comment_author_is_agent(
        agent_id=None, agent_login="agent", author_id=42, author_login="other"
    )


def test_opaque_account_equality_decides() -> None:
    assert opaque_author_is_agent(account_id="abc", author_account_id="abc")
    assert not opaque_author_is_agent(account_id="abc", author_account_id="def")


def test_marker_presence_checks_the_rendered_line() -> None:
    rendered = _marker_text()
    assert marker_present_in_body(f"prefix {rendered} suffix", rendered)
    assert not marker_present_in_body("no marker here", rendered)


def test_any_marker_needs_both_fields() -> None:
    assert body_carries_any_marker("attempt=wf#7/1 kind=claim")
    assert not body_carries_any_marker("attempt=wf#7/1 without kind")
    assert not body_carries_any_marker("unrelated body")


def test_owned_marker_lookup_skips_foreign_and_unmarked() -> None:
    rendered = _marker_text()
    owned = _comment(comment_id=3, body=f"claim {rendered}", author_login="agent")
    foreign = _comment(
        comment_id=1, body=f"claim {rendered}", author_login="intruder", author_id=43
    )
    unmarked = _comment(comment_id=2, body="plain comment", author_login="agent")
    found = find_owned_marker_comment(
        [foreign, unmarked, owned],
        rendered,
        lambda candidate: comment_author_is_agent(
            agent_id=42,
            agent_login="agent",
            author_id=candidate.author_id,
            author_login=candidate.author_login,
        ),
    )
    assert found is not None
    assert found.comment_id == 3


def test_owned_marker_lookup_returns_none_where_absent() -> None:
    rendered = _marker_text()
    assert (
        find_owned_marker_comment(
            [_comment(body="plain")], rendered, lambda _candidate: True
        )
        is None
    )


def test_empty_label_batch_writes_nothing() -> None:
    assert should_skip_label_write(())
    assert should_skip_label_write([])
    assert not should_skip_label_write(("done",))


def test_missing_is_the_idempotent_noop() -> None:
    assert is_idempotent_missing(404)
    assert not is_idempotent_missing(200)
    assert not is_idempotent_missing(500)


def test_posted_comment_copy_keeps_the_receipt() -> None:
    posted = _comment(comment_id=11, body="note", marker_present=True)
    copied = copy_posted_comment(posted)
    assert copied == posted
    assert copied is not posted
