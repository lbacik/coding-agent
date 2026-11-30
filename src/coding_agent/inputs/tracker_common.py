"""Shared tracker helpers for the ``InputPort`` / ``CodeHostPort`` adapters.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §6 (the Claim:
assignment plus a Claim Comment bearing an Attempt Marker), §14 (Effect
Intent keys travel in Attempt Markers; lookups filter by the Agent Identity
and read the full paginated list — a write by another account carrying our
marker is not our receipt) and §15.3 (end labels: empty writes nothing,
a missing label or comment is the idempotent successful no-op).

The GitHub and Jira trackers implement the same ports over different
transports. The logic below is the part that is identical on both sides —
Agent-Identity matching, Attempt-Marker presence, the owned-marker lookup
skeleton, and the idempotent label/comment write guards — so it lives here
once, next to the ports. Each tracker keeps only its transport-specific
code (paths, payload shapes, pagination) and delegates here for the shared
rules.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from coding_agent.inputs.port import InputComment

__all__ = [
    "body_carries_any_marker",
    "comment_author_is_agent",
    "copy_posted_comment",
    "find_owned_marker_comment",
    "is_idempotent_missing",
    "marker_present_in_body",
    "opaque_author_is_agent",
    "should_skip_label_write",
]



def comment_author_is_agent(
    *,
    agent_id: int | None,
    agent_login: str,
    author_id: int | None,
    author_login: str,
) -> bool:
    """Whether a GitHub author is the Agent Identity (§14).

    The numeric account id decides where bound; otherwise the login
    decides. Both the comment and the pull-request receipt lookups share
    this rule: a write by another account carrying our marker is never
    ours.
    """
    if agent_id is not None:
        return author_id == agent_id
    return author_login == agent_login


def opaque_author_is_agent(*, account_id: str, author_account_id: str) -> bool:
    """Whether a Jira author is the Agent Identity (§14).

    Jira identity is the opaque ``accountId`` string: exact equality
    decides. The body text never decides — the authoritative marker
    property does — so a foreign account reusing our marker text stays
    foreign.
    """
    return author_account_id == account_id


def marker_present_in_body(body: str, marker_text: str) -> bool:
    """Whether ``body`` carries one rendered Attempt Marker (§14)."""
    return marker_text in body


def body_carries_any_marker(body: str) -> bool:
    """Whether ``body`` carries any Attempt Marker at all (§14).

    A posted write (whose body the caller just rendered) records this
    flag: the lookup for a specific marker instead uses
    :func:`marker_present_in_body`.
    """
    return "attempt=" in body and "kind=" in body


def find_owned_marker_comment(
    comments: Sequence[InputComment],
    marker_text: str,
    is_owner: Callable[[InputComment], bool],
) -> InputComment | None:
    """Find our comment by Attempt Marker (§14, claim read-back).

    The shared claim read-back skeleton: in list order, skip every comment
    whose body lacks the rendered marker, then skip every comment not
    authored by the Agent Identity. The first comment passing both filters
    is ours; ``None`` where none does.
    """
    for comment in comments:
        if not marker_present_in_body(comment.body, marker_text):
            continue
        if not is_owner(comment):
            continue
        return comment
    return None


def should_skip_label_write(labels: Sequence[str]) -> bool:
    """Whether an ``add_labels`` call writes nothing (§15.3).

    Empty is the successful no-op on both trackers: selection never
    applies labels and finalisation drops the Workflow's own Selection
    Label before this is called, so there is simply nothing to send.
    """
    return len(labels) == 0


def is_idempotent_missing(status_code: int) -> bool:
    """Whether ``status_code`` is the idempotent absent case (§6.2, §15.3).

    Deleting a comment already absent, or removing a label already
    absent, is the successful no-op on both trackers — never a failure.
    """
    return status_code == 404


def copy_posted_comment(posted: InputComment) -> InputComment:
    """Copy one just-posted comment for the ``post_comment`` return (§10.7).

    ``post_comment`` posts through the claim-comment write and returns
    the posted receipt unchanged; the copy keeps the posted
    ``marker_present`` flag instead of recomputing it.
    """
    return InputComment(
        comment_id=posted.comment_id,
        body=posted.body,
        author_login=posted.author_login,
        author_id=posted.author_id,
        marker_present=posted.marker_present,
        created_at=posted.created_at,
        updated_at=posted.updated_at,
    )
