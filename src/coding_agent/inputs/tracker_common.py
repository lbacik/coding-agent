"""Transport-independent rules shared by the GitHub and Jira trackers.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §6 (the Claim:
assignment plus a Claim Comment bearing an Attempt Marker), §14 (lookups
read the full paginated list and filter by the Agent Identity — a write by
another account carrying our marker is not our receipt) and §15.3 (a
missing label or comment is the idempotent successful no-op).

Both trackers implement the same ports over different transports. What is
genuinely identical lives here once: the paginated sweep (read every page
until a short one, or until the reported total), the receipt lookup (the
first listed item passing every check, in the order the provider gives
them), the Agent Identity rule over port records, and the idempotent-absent
status. Everything provider-specific stays
in the adapters: request paths and payload shapes, the cursor each API
pages by, error construction, the Agent Identity rule (GitHub numeric id
with login fallback, Jira opaque ``accountId``), marker storage and
matching (GitHub body text, Jira comment property), and label write
sequences.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = [
    "OFFSETS",
    "PAGE_NUMBERS",
    "Authored",
    "Page",
    "Paging",
    "authored_by_agent",
    "collect_pages",
    "first_match",
    "is_idempotent_missing",
]


@dataclass(frozen=True)
class Page:
    """One page read by a tracker: its raw entries and the reported total.

    ``total`` is the provider's count of every entry across pages, where it
    reports one (Jira); ``None`` where it does not (GitHub).
    """

    entries: list[Any]
    total: int | None = None


@dataclass(frozen=True)
class Paging:
    """How one API addresses its pages: the first cursor and the next one."""

    first: int
    advance: Callable[[int, int], int]
    """``(cursor, entries on this page) -> next cursor``."""


PAGE_NUMBERS = Paging(first=1, advance=lambda cursor, _count: cursor + 1)
"""Pages numbered from one (GitHub ``page``)."""

OFFSETS = Paging(first=0, advance=lambda cursor, count: cursor + count)
"""Entry offsets from zero advancing by the page read (Jira ``startAt``)."""


def collect_pages[T](
    read_page: Callable[[int], Page],
    convert: Callable[[dict[str, Any]], T],
    *,
    paging: Paging,
    page_size: int,
) -> list[T]:
    """Read every page and convert each object entry, in list order (§14).

    ``read_page`` performs one request for a cursor and raises the
    provider's own error for an unexpected response. Entries that are not
    JSON objects are skipped. Each page's entries are converted before the
    next page is requested. A page shorter than ``page_size`` is the last;
    so is the page that brings the cursor to the reported total.
    """
    found: list[T] = []
    cursor = paging.first
    while True:
        page = read_page(cursor)
        for entry in page.entries:
            if isinstance(entry, dict):
                found.append(convert(entry))
        if len(page.entries) < page_size:
            break
        cursor = paging.advance(cursor, len(page.entries))
        if page.total is not None and cursor >= page.total:
            break
    return found


def first_match[T](items: Iterable[T], *checks: Callable[[T], bool]) -> T | None:
    """The first item passing every check, or ``None`` (§14 receipt lookup).

    Checks run in the given order and stop at the first failing one, so a
    provider puts its cheap filters first: GitHub matches the marker text
    before the author, Jira matches the author before reading the marker
    property (a request per comment).
    """
    for item in items:
        if all(check(item) for check in checks):
            return item
    return None


class Authored(Protocol):
    """A port record with an author: comment, review or pull request."""

    @property
    def author_id(self) -> int | None: ...

    @property
    def author_login(self) -> str: ...


def authored_by_agent(
    record: Authored, *, agent_id: int | None, agent_login: str
) -> bool:
    """Whether ``record`` is the Agent Identity's own writing (§14).

    The numeric account id decides where it is bound; otherwise the login
    does. A write by another account carrying our marker is never ours.
    The Jira adapter's own lookups decide by the opaque ``accountId``
    instead; records it returns carry no numeric id, so this rule reads
    them by login.
    """
    if agent_id is not None:
        return record.author_id == agent_id
    return record.author_login == agent_login


def is_idempotent_missing(status_code: int) -> bool:
    """Whether ``status_code`` is the idempotent absent case (§6.2, §15.3).

    Deleting a comment already absent, or removing a label already absent,
    is the successful no-op on both trackers — never a failure.
    """
    return status_code == 404
