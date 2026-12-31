"""The GitLab Self-Managed adapter of ``IssueTrackerPort``: issues, Claim and Gates.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (Workflow
Inputs and selection: candidates are the open issues of the pinned project
carrying its Selection Label; selection writes nothing), §5.1 (the latest
effective ``labeled`` event for the Selection Label, sourced from the
complete ordered resource-label-event history and tested under the
dedicated-only rule), §6 (the Claim: the Agent Identity's assignment plus
a Claim Comment bearing an Attempt Marker with ``kind=claim``, read back
before any Attempt exists), §7 (Gate re-reads), §14 (Effect Intent keys
travel in Attempt Markers; lookups filter by the Agent Identity's numeric
id and read the full paginated list — a write by another account carrying
our marker is not our receipt) and §18 (the dedicated-only authorisation
rule: a GitLab tracker has no repository-owner identity, so only the
dedicated rule applies), plus issue #880 (issues are addressed by their
project-local ``iid`` under the numeric project id; every list read
follows pagination to the end; assignment and label writes replace whole
lists on GitLab, so each is preceded by a fresh read).

Row ids: INP-1 … INP-14, INP-19, INP-20.

Every request goes through ``request_with_retry`` (§14.4): a 401 confirmed
by the ``GET /user`` identity probe raises ``CredentialFailure``, an
unconfirmed 401 is infrastructure-class ``gitlab``, a permission-shaped
403 raises ``PermissionRefusal``, rate limits are retried in place, a
transient failure (a 5xx, a connection error or a timeout) on a safe
request is retried in place, and every other status comes back here to be
read by the operation itself. A write that fails with a 5xx raises
``StepTrackerError`` marked transient, so the effect driver retries it by
Attempt-Marker lookup. This adapter serves issues and, for
``read_labeled_event``, merge-request label events; all other
merge-request operations stay with the GitLab Code Host, exactly as a
Jira tracker is paired with a separate code host.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar
from urllib.parse import quote, unquote, urlencode, urlsplit

import requests
from markdown_it import MarkdownIt

from coding_agent.gitlab.client import GitLabClient, api_base_for_instance
from coding_agent.gitlab.errors import request_with_retry
from coding_agent.inputs.errors import InputNotFound, StepTrackerError
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.port import (
    AgentFacts,
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.profile import GITHUB_PROFILE, CodeHostProfile
from coding_agent.inputs.tracker_common import (
    PAGE_NUMBERS,
    Page,
    authored_by_agent,
    collect_pages,
    first_match,
    is_idempotent_missing,
)

_PAGE_SIZE = 100
"""One issue, note, label-event or link page (reads paginate to the end)."""

_QUICK_ACTION_RE = re.compile(r"^(\s*)/([A-Za-z][A-Za-z0-9_-]*)(?=$|[\s])")
"""The shape of a GitLab Quick Action line (§10.5, #881, as #876 decides).

A Quick Action is a line whose first token is a slash command: optional
leading whitespace, ``/``, a command word of letters, digits, underscores
or hyphens starting with a letter, then end-of-line or whitespace and
arguments. Detection is by this shape alone — no fixed command list — so
``/blocks`` and ``/relate`` are caught exactly like ``/close`` and an
unknown or future command is still an active Quick Action. A path such as
``/usr/bin/env`` is not shaped this way (the word ends at a second
``/``, not at whitespace or end-of-line), and lines inside a fenced
code block are not Quick Actions: GitLab does not execute them there.
This is the one detector both a GitLab delivery description and any
later GitLab note duty reuse.
"""


def is_gitlab_tracker(obj: object) -> bool:
    """Whether ``obj`` is a GitLab issue tracker (or serves GitLab issues).

    The one detection site for the dedicated-only GitLab authorisation
    rule and the Quick Action duties (§10.5, #881): the GitLab adapters
    carry ``is_gitlab_tracker = True``; every other tracker leaves it
    absent. Callers never infer it from a foreign tracker's attribute.
    """
    return getattr(obj, "is_gitlab_tracker", False) is True


_MARKDOWN_LINE_ENDING_RE = re.compile(r"\r\n|\r|\n")
"""Markdown line endings only (CommonMark §2.1, #927): LF, CRLF or CR."""


def split_markdown_lines(text: str) -> list[str]:
    """Split ``text`` at Markdown line endings only (#927).

    A line ending is a line feed, a carriage return not followed by a
    line feed, or a carriage return and a following line feed
    (CommonMark §2.1). Unlike :meth:`str.splitlines`, characters such
    as U+2028 or a form feed do not end a line, so a run of backticks
    after one is not at the start of a line. A trailing line ending
    does not produce a final empty line, matching ``splitlines``.
    """
    if not text:
        return []
    lines = _MARKDOWN_LINE_ENDING_RE.split(text)
    if text[-1] in ("\r", "\n"):
        lines.pop()
    return lines


def _fence_run(line: str, char: str) -> int:
    """Length of the run of ``char`` at the very start of ``line``."""
    length = 0
    for character in line:
        if character != char:
            break
        length += 1
    return length


def _opening_fence(line: str) -> tuple[str, int] | None:
    """The ``(char, length)`` of an opening fence on ``line``, or ``None``.

    An opening fence starts at column 0 with a run of at least three
    backticks or at least three tildes; after a run of backticks the
    rest of the line contains no backtick.
    """
    if not line or line[0] not in ("`", "~"):
        return None
    char = line[0]
    length = _fence_run(line, char)
    if length < 3:
        return None
    if char == "`" and "`" in line[length:]:
        return None
    return char, length


def _leading_spaces(line: str) -> int:
    """Count of the spaces at the very start of ``line``."""
    count = 0
    while count < len(line) and line[count] == " ":
        count += 1
    return count


def _is_closing_fence(line: str, char: str, length: int) -> bool:
    """Whether ``line`` closes a ``char`` fence opened with ``length`` marks.

    A closing fence may be preceded by up to three spaces of
    indentation and may be followed only by spaces or tabs
    (CommonMark §4.5, #927); four spaces do not close it.
    """
    indent = _leading_spaces(line)
    if indent > 3:
        return False
    rest = line[indent:]
    run = _fence_run(rest, char)
    if run < length:
        return False
    return all(character in (" ", "\t") for character in rest[run:])


def _is_indented_opening_fence(line: str) -> bool:
    """Whether ``line`` would open a fence but for 1-3 leading spaces (#927)."""
    indent = _leading_spaces(line)
    if not 1 <= indent <= 3:
        return False
    return _opening_fence(line[indent:]) is not None


def fenced_line_indices(lines: Sequence[str]) -> set[int]:
    """Indices of the lines of ``lines`` inside a certain code fence (#914, #927).

    A line counts as fenced only when it is certain: an opening fence
    starts at column 0 with a run of at least three backticks or tildes
    (no backtick later on a backtick line), and the first later line
    preceded by up to three spaces of indentation with the same
    character in a run at least as long, followed only by spaces or
    tabs, closes it. The opening line, the closing line and the lines
    between them are fenced.

    A line that would be an opening fence but is indented by one to
    three spaces ends the scan: it and every line after it are plain
    text, so its closing line at column 0 cannot be taken for an
    opening fence and hide a Quick Action behind it. An opening fence
    without a closing line is likewise plain text, and so are the
    lines after it. Everything else is scanned as plain text, so a
    nested or unusual fence cannot hide a Quick Action or a closing
    directive behind it.
    """
    fenced: set[int] = set()
    index = 0
    while index < len(lines):
        if _is_indented_opening_fence(lines[index]):
            break
        opening = _opening_fence(lines[index])
        if opening is None:
            index += 1
            continue
        char, length = opening
        closing = next(
            (
                candidate
                for candidate in range(index + 1, len(lines))
                if _is_closing_fence(lines[candidate], char, length)
            ),
            None,
        )
        if closing is None:
            # Rule 4: an unclosed opening and every line after it are
            # plain text, so no later line can hide behind a fence.
            break
        fenced.update(range(index, closing + 1))
        index = closing + 1
    return fenced


def _quick_action_lines(body: str) -> list[int]:
    """Indices of the lines of ``body`` outside fences shaped as Quick Actions."""
    lines = split_markdown_lines(body)
    fenced = fenced_line_indices(lines)
    return [
        index
        for index, line in enumerate(lines)
        if index not in fenced and _QUICK_ACTION_RE.match(line)
    ]


def find_gitlab_quick_action(body: str) -> str | None:
    """The first active GitLab Quick Action line of ``body``, or ``None`` (§10.5).

    Shape-based (#876): any slash-command line outside a `` ``` ``/``~~~``
    fence counts, whatever the command word. The returned line is the
    stripped offending line, for the operation's refusal message.
    """
    lines = split_markdown_lines(body)
    for index in _quick_action_lines(body):
        return lines[index].strip()
    return None


def escape_gitlab_quick_actions(body: str) -> str:
    """Escape every active Quick Action line of ``body`` so GitLab runs none.

    A backslash before the slash keeps the line's rendered text while
    taking it out of Quick Action shape: the line no longer begins with a
    slash command. Fenced code is left alone (GitLab executes nothing
    there), and a line that is not in Quick Action shape — the Attempt
    Marker line above all — is byte-identical after escaping, so the
    marker stays findable by exact rendering.
    """
    lines = split_markdown_lines(body)
    for index in _quick_action_lines(body):
        match = _QUICK_ACTION_RE.match(lines[index])
        if match is not None:
            indent = match.group(1)
            lines[index] = f"{indent}\\{lines[index][len(indent):]}"
    escaped = "\n".join(lines)
    if body.endswith(("\n", "\r")):
        escaped += "\n"
    return escaped


_logger = logging.getLogger(__name__)
"""Where a declared blocker that cannot be read as a local issue is logged.

The inputs layer carries no event channel of its own, so the one
diagnostic this adapter owes the operator — a declared blocker that is
missing, invisible or in another project, which looks exactly like a
blocker that is merely still open — goes to this logger with the
candidate named. A local 404 names its local blocker number; an
unsupported reference is logged generically only, never with the
description or a full URL (#967). The queue listing shows the same
``blocker`` reason a native link shows, so no new reason exists.
"""

_BLOCKED_BY_LINE_RE = re.compile(
    r"^[ \t]{0,3}(?:[-*+][ \t]+|\d{1,9}[.)][ \t]+)?blocked by[ \t]*:[ \t]*(.*)$",
    re.IGNORECASE,
)
"""One declared-blocker line form (§5.3, #939): ``Blocked by:`` at the start
of a line (optional indent or list marker), references after the colon."""

_BLOCKED_BY_HEADING_RE = re.compile(r"^blocked by[ \t]*:?$", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}|]+", re.IGNORECASE)
_URL_ISSUE_RE = re.compile(r"/(?:-/)?issues/(\d+)/?$")
_PATH_REFERENCE_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-/])/?([A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*)#(\d+)"
)
_LOCAL_REFERENCE_RE = re.compile(r"(?<![\w/#-])#(\d+)")
_ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


@dataclass(frozen=True)
class _DeclaredBlockers:
    """The blockers one description declares (§5.3): local iids and foreign refs.

    ``foreign`` holds only a safe kind per unsupported reference
    (``"issue-url"`` or ``"project-path"``) — never a URL, a project
    path or description text (#967).
    """

    local: tuple[int, ...]
    foreign: tuple[str, ...]


def _parsed_instance(
    instance_url: str,
) -> tuple[str, str, int, str] | None:
    """``(scheme, host, effective port, path prefix)`` of an instance URL.

    ``None`` when the URL is empty, unparseable, not http(s), has no host
    or carries an invalid port: no issue URL can then be same-instance.
    The comparison follows ``verify_git_remote_against_instance``: scheme,
    host, port and path prefix must all equal the instance's.
    """
    if not instance_url:
        return None
    try:
        parts = urlsplit(instance_url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    return scheme, host, _effective_port(scheme, port), parts.path.rstrip("/")


def _effective_port(scheme: str, port: int | None) -> int:
    """The port a URL uses when it carries none: 443 https, 80 http."""
    return port if port is not None else (443 if scheme == "https" else 80)


def _same_instance(
    token: str, instance: tuple[str, str, int, str]
) -> tuple[bool, str]:
    """Whether ``token`` sits on ``instance``, and its path past the prefix.

    Returns ``(same, remainder)``; ``remainder`` is the URL path with the
    instance path prefix removed (the full path when there is no prefix
    or when the token is not on the instance).
    """
    scheme, host, port, prefix = instance
    try:
        parts = urlsplit(token)
        token_scheme = parts.scheme.lower()
        token_host = (parts.hostname or "").lower()
        token_port = parts.port
    except ValueError:
        return False, ""
    if token_scheme not in ("http", "https"):
        return False, ""
    if (token_scheme, token_host, _effective_port(token_scheme, token_port)) != (
        scheme,
        host,
        port,
    ):
        return False, ""
    path = unquote(parts.path)
    if prefix:
        if not path.startswith(prefix + "/"):
            # Same host, wrong instance path: not this instance (#967).
            return False, path
        return True, path[len(prefix):]
    return True, path


def _classify_issue_url(
    token: str,
    project_path: str,
    instance: tuple[str, str, int, str] | None,
) -> tuple[str, int] | None:
    """Classify one URL token: ``("local", iid)``, ``("issue-url", iid)``.

    ``None`` for a non-issue URL. A same-instance URL naming the pinned
    project (with or without ``/-/``) reads as that local iid; every
    other issue URL — other host, other project, empty or unparseable
    instance — is an unsupported reference the caller counts as open.
    The returned values carry only the safe kind and number, never the
    URL itself.
    """
    try:
        path = unquote(urlsplit(token).path)
    except ValueError:
        bare = token.split("?", 1)[0].split("#", 1)[0]
        match = _URL_ISSUE_RE.search(bare)
        if match is None:
            return None
        return "issue-url", int(match.group(1))
    same = False
    target = path
    if instance is not None:
        same, remainder = _same_instance(token, instance)
        if same and remainder:
            target = remainder
    match = _URL_ISSUE_RE.search(target)
    if match is None:
        return None
    number = int(match.group(1))
    if same:
        project = target[: match.start()].strip("/")
        if project_path and project.lower() == project_path.lower():
            return "local", number
    return "issue-url", number


def _references_in(
    fragment: str,
    project_path: str,
    local: list[int],
    seen_local: set[int],
    foreign: list[str],
    seen_foreign: set[tuple[str, int]],
    *,
    instance_url: str = "",
) -> None:
    """Collect the issue references of one declared fragment.

    A full URL, or a ``group/project#N`` path, names its own project: the
    pinned project reads as a local ``#N``, any other project is an
    unsupported reference the caller counts as open. A single-segment
    path (``other#12``, or the last segment only ``project#12``) never
    names the pinned project unambiguously and is unsupported. A bare
    ``#N`` is a same-project reference. URLs are masked first so a
    ``#N`` fragment or path segment inside one is never read as a local
    reference; non-issue URLs declare nothing. References are collected
    in first-seen (textual) order across all three shapes.

    ``foreign`` carries only a safe kind per unsupported reference —
    ``"issue-url"`` or ``"project-path"`` — never a URL, a project path
    or description text, so no caller can log one by accident.
    """
    instance = _parsed_instance(instance_url)
    masked = list(fragment)

    def mask(start: int, end: int) -> None:
        for position in range(start, end):
            masked[position] = " "

    # (start, kind, number): kind is "local" or a safe foreign kind.
    events: list[tuple[int, str, int]] = []
    for match in _URL_RE.finditer(fragment):
        token = match.group(0).rstrip(".,;:!?")
        classified = _classify_issue_url(token, project_path, instance)
        if classified is not None:
            events.append((match.start(), classified[0], classified[1]))
        mask(match.start(), match.end())
    for match in _PATH_REFERENCE_RE.finditer("".join(masked)):
        project, digits = match.group(1), match.group(2)
        number = int(digits)
        if (
            "/" in project
            and project_path
            and project.lower() == project_path.lower()
        ):
            events.append((match.start(), "local", number))
        else:
            events.append((match.start(), "project-path", number))
        mask(match.start(), match.end())
    for match in _LOCAL_REFERENCE_RE.finditer("".join(masked)):
        events.append((match.start(), "local", int(match.group(1))))
    for _start, kind, number in sorted(events, key=lambda event: event[0]):
        if kind == "local":
            if number not in seen_local:
                seen_local.add(number)
                local.append(number)
        else:
            key = (kind, number)
            if key not in seen_foreign:
                seen_foreign.add(key)
                foreign.append(kind)


def _mask_inline_source(source: str) -> tuple[str, str]:
    """Mask code spans, and additionally backslash escapes, in ``source``.

    Returns ``(code_masked, reference_masked)`` of the same length and
    line layout as ``source`` (masked characters become spaces, except
    newlines). Code spans (CommonMark: a run of backticks closed by a
    run of the same length, possibly across lines of the one inline
    token) are masked in both. In ``reference_masked`` a backslash
    escaping ASCII punctuation masks both characters, so ``\\#12``
    declares nothing while ``\\\\#12`` (an escaped backslash, then a
    bare ``#12``) still declares — escape parity falls out of consuming
    each escape pair as one unit. An escaped backtick starts no code
    span. ``code_masked`` keeps escapes intact for spotting the
    ``Blocked by:`` line form itself.

    HTML comments ``<!-- ... -->`` are masked in both results (§5.3,
    #981): an unclosed comment masks to the end of this segment. An
    opener inside a code span or after a backslash escape starts no
    comment (the scan jumps over code spans and escape pairs). In
    ``code_masked`` a comment becomes ``?`` characters rather than
    spaces, so masking cannot manufacture a ``Blocked by:`` line
    prefix out of what followed a comment.
    """
    code_masked = list(source)
    reference_masked = list(source)

    def mask(
        target: list[str], start: int, end: int, fill: str = " "
    ) -> None:
        for position in range(start, end):
            if target[position] != "\n":
                target[position] = fill

    index = 0
    while index < len(source):
        character = source[index]
        if (
            character == "\\"
            and index + 1 < len(source)
            and source[index + 1] in _ASCII_PUNCTUATION
        ):
            mask(reference_masked, index, index + 2)
            index += 2
            continue
        if character == "`":
            run_end = index
            while run_end < len(source) and source[run_end] == "`":
                run_end += 1
            run_length = run_end - index
            closing_end: int | None = None
            cursor = run_end
            while cursor < len(source) and closing_end is None:
                if source[cursor] == "`":
                    candidate_end = cursor
                    while candidate_end < len(source) and source[candidate_end] == "`":
                        candidate_end += 1
                    if candidate_end - cursor == run_length:
                        closing_end = candidate_end
                    cursor = candidate_end
                else:
                    cursor += 1
            if closing_end is not None:
                mask(code_masked, index, closing_end)
                mask(reference_masked, index, closing_end)
                index = closing_end
            else:
                index = run_end
            continue
        if source.startswith("<!--", index):
            # Search from index + 2 so the overlapping terminators of the
            # empty comments ``<!-->`` (at index + 2) and ``<!--->`` (at
            # index + 3) close the comment; no other text can newly match.
            closing = source.find("-->", index + 2)
            end = len(source) if closing == -1 else closing + 3
            mask(reference_masked, index, end)
            mask(code_masked, index, end, fill="?")
            index = end
            continue
        index += 1
    return "".join(code_masked), "".join(reference_masked)


def _is_blocked_by_heading(heading_text: str) -> bool:
    """Whether one heading's text is exactly ``Blocked by`` (colon optional)."""
    text = re.sub(r"[ \t]+#+$", "", heading_text.strip())
    return _BLOCKED_BY_HEADING_RE.match(text) is not None


def _link_reference_destinations(env: dict[str, Any]) -> list[tuple[int, str]]:
    """``(start line, destination)`` for every link reference definition.

    ``markdown-it-py`` records parsed definitions in the parse
    environment — first definitions under ``references`` and later
    duplicates of the same label under ``duplicate_refs`` (§5.3, #981).
    Every textual occurrence counts, so both groups are returned,
    in document order; labels and titles are not carried here.
    """
    events: list[tuple[int, str]] = []

    def collect(record: object) -> None:
        if not isinstance(record, dict):
            return
        href = record.get("href")
        record_map = record.get("map")
        if (
            isinstance(href, str)
            and isinstance(record_map, list)
            and record_map
            and isinstance(record_map[0], int)
        ):
            events.append((record_map[0], href))

    references = env.get("references")
    if isinstance(references, dict):
        for record in references.values():
            collect(record)
    duplicates = env.get("duplicate_refs")
    if isinstance(duplicates, list):
        for record in duplicates:
            collect(record)
    events.sort(key=lambda event: event[0])
    return events


def declared_blockers_in_description(
    description: str, project_path: str, *, instance_url: str = ""
) -> _DeclaredBlockers:
    """The blockers a description declares, in the two §5.3 forms (#939, #967).

    Block parsing follows CommonMark (``markdown-it-py``): only a
    ``Blocked by:`` line (references on that line alone) and a
    ``Blocked by`` heading section (every reference up to the next
    heading, of any level) declare; matching is case-insensitive.
    Headings toggle the section, while thematic breaks, blank lines
    and list items never end it, and fenced or indented code — closed,
    unclosed to end of input, or inside a list item — never declares
    and never ends a section. This fence recognition is the declared-
    blocker parse only: the Quick Action scan keeps its own, stricter
    ``fenced_line_indices`` recognition, untouched (#967).

    References are scanned from the original source lines of each
    in-scope inline token (rendered inline children lose backslash
    escapes) and of each ``html_block`` token, scanned the same way
    and never toggling a section, with inline code spans, escaped
    punctuation and HTML comment content masked; a ``Blocked by:``
    line inside a block quote declares nothing (the contract allows
    only indent or list-marker prefixes). A heading's own text is
    scanned under the context in force before that heading, and the
    heading toggles the section only afterwards (headings inside
    block quotes never toggle); an in-section link reference
    definition declares its destination only. A ``#N``
    anywhere else means nothing, and a section without references
    declares no blocker. ``instance_url`` is the pinned GitLab
    instance a full issue URL must sit on to read as a local ``#N``;
    an empty or unparseable instance makes every issue URL
    unsupported. Unsupported references are carried as safe kinds
    only (see :func:`_references_in`).
    """
    lines = split_markdown_lines(description)
    env: dict[str, Any] = {}
    tokens = MarkdownIt("commonmark").parse(description, env)
    refdefs = _link_reference_destinations(env)
    local: list[int] = []
    seen_local: set[int] = set()
    foreign: list[str] = []
    seen_foreign: set[tuple[str, int]] = set()
    in_section = False
    blockquote_depth = 0
    pending_section: bool | None = None
    refdef_index = 0

    def collect_references(fragment: str) -> None:
        _references_in(
            fragment,
            project_path,
            local,
            seen_local,
            foreign,
            seen_foreign,
            instance_url=instance_url,
        )

    def scan_segment(segment: str) -> None:
        code_masked, reference_masked = _mask_inline_source(segment)
        for code_line, reference_line in zip(
            code_masked.split("\n"), reference_masked.split("\n"), strict=True
        ):
            if in_section:
                collect_references(reference_line)
            elif blockquote_depth == 0:
                blocked_by_line = _BLOCKED_BY_LINE_RE.match(code_line)
                if blocked_by_line is not None:
                    collect_references(
                        reference_line[
                            blocked_by_line.start(1) : blocked_by_line.end(1)
                        ]
                    )

    def flush_refdefs(before_line: int | None) -> None:
        nonlocal refdef_index
        while refdef_index < len(refdefs) and (
            before_line is None or refdefs[refdef_index][0] < before_line
        ):
            _start, destination = refdefs[refdef_index]
            refdef_index += 1
            if in_section:
                collect_references(destination)

    for position, token in enumerate(tokens):
        if token.map is not None:
            flush_refdefs(token.map[0])
        if token.type == "blockquote_open":
            blockquote_depth += 1
            continue
        if token.type == "blockquote_close":
            blockquote_depth = max(0, blockquote_depth - 1)
            continue
        if token.type == "heading_open":
            if blockquote_depth == 0:
                heading_text = ""
                if position + 1 < len(tokens) and tokens[position + 1].type == "inline":
                    heading_text = tokens[position + 1].content
                # Deferred toggle (#981): this heading's own text is
                # scanned under the pre-heading context when its inline
                # token is processed; the section changes at its close.
                pending_section = _is_blocked_by_heading(heading_text)
            continue
        if token.type == "heading_close":
            if pending_section is not None:
                in_section = pending_section
                pending_section = None
            continue
        if token.type == "html_block":
            if token.map is None:
                continue
            start, end = token.map
            scan_segment("\n".join(lines[start:end]))
            continue
        if token.type != "inline" or token.map is None:
            continue
        start, end = token.map
        scan_segment("\n".join(lines[start:end]))
    flush_refdefs(None)
    return _DeclaredBlockers(local=tuple(local), foreign=tuple(foreign))


def _read_error(method: str, path: str, response: requests.Response) -> StepTrackerError:
    """Build the read failure for one non-200 response (§14.4)."""
    return StepTrackerError(
        f"{method} {path} returned {response.status_code}",
        method=method,
        path=path,
        status_code=response.status_code,
        failure_class="gitlab",
    )


def _write_error(method: str, path: str, response: requests.Response) -> StepTrackerError:
    """Build the write failure for one non-2xx response (§14.4).

    A 5xx marks the error transient: the write may have landed, so the
    effect driver re-looks it up by Attempt Marker before repeating it.
    Any other status is terminal for the write.
    """
    status_code = response.status_code
    return StepTrackerError(
        f"{method} {path} returned {status_code}",
        transient=500 <= status_code <= 599,
        method=method,
        path=path,
        status_code=status_code,
        failure_class="gitlab",
    )


def _user_map(payload: dict[str, Any], *keys: str) -> dict[str, Any]:
    """The first mapping-valued user record among ``keys`` (``{}`` if none)."""
    for key in keys:
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _user_login(user: dict[str, Any]) -> str:
    """The username (or login) of one GitLab user record."""
    for key in ("username", "login", "name"):
        value = user.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _user_id(user: dict[str, Any]) -> int | None:
    """The numeric id of one GitLab user record, where it carries one."""
    value = user.get("id")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _label_names(payload: dict[str, Any]) -> tuple[str, ...]:
    """The label names of one issue payload, in payload order."""
    raw = payload.get("labels")
    if not isinstance(raw, list):
        return ()
    names: list[str] = []
    for entry in raw:
        if isinstance(entry, str) and entry:
            names.append(entry)
        elif isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return tuple(names)


def _assignee_entries(payload: dict[str, Any]) -> list[Any]:
    """The raw assignee entries of one issue payload."""
    raw = payload.get("assignees")
    return list(raw) if isinstance(raw, list) else []


def _assignee_login(entry: Any) -> str:
    """The login of one raw assignee entry (``""`` where unreadable)."""
    if isinstance(entry, dict):
        return _user_login(entry)
    if isinstance(entry, str):
        return entry
    return ""


@dataclass(kw_only=True)
class GitLabTracker:
    """An ``IssueTrackerPort`` over the GitLab Self-Managed REST API.

    ``project_id`` is the pinned project's numeric id and ``project_path``
    its full namespace path (the Target Repository name); issues are
    addressed by their project-local ``iid`` under the numeric id.
    ``client`` carries the Agent Identity's token. ``agent_login`` is the
    only login assigned or unassigned; ``agent_id`` is the Agent
    Identity's numeric id, which every receipt lookup filters by.
    """

    is_gitlab_tracker: ClassVar[bool] = True
    """Serving GitLab issues through its issue-tracker facet (§10.5): the
    dedicated-only authorisation rule, Quick Action duties and GitLab
    tracker duties apply."""

    project_path: str = ""
    project_id: int = 0
    instance_url: str = ""
    client: GitLabClient
    agent_login: str = ""
    agent_id: int | None = None
    description_blockers: bool = False
    """Whether blockers declared in issue descriptions count (§5.3, #939).

    The tracker's own default, used when a ``has_open_blocker`` call does
    not name the Workflow's setting explicitly; callers that run under a
    Workflow pass its ``input.description-blockers`` per call.
    """
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time
    _profile: CodeHostProfile = GITHUB_PROFILE
    @property
    def target_repo(self) -> str:
        """The pinned project path (§2.1)."""
        return self.project_path or str(self.project_id)

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        """The merge-request-to-issue link line for issue ``ref`` (§10.5).

        Composed through this host's :class:`CodeHostProfile`: core passes
        the semantic reference and never formats vendor text itself.
        """
        return self._profile.delivery_reference(ref, draft=draft)

    def format_marker(self, marker: AttemptMarker) -> str:
        """Render an Attempt Marker to its embedded text form (§14.1)."""
        return format_attempt_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """GitLab writes the v2 Round Handoff record (#995, §8)."""
        return 2

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """One §14.4-classified call; statuses outside 401/403/429 are returned."""
        return request_with_retry(
            self.client,
            method,
            path,
            sleep=self.sleep,
            now=self.now,
            raise_other=False,
            **kwargs,
        )

    def _project_path(self) -> str:
        return f"/projects/{self.project_id}"

    def _issue_path(self, number: int) -> str:
        return f"{self._project_path()}/issues/{number}"

    def _merge_request_path(self, number: int) -> str:
        return f"{self._project_path()}/merge_requests/{number}"

    def _notes_path(self, number: int) -> str:
        return f"{self._issue_path(number)}/notes"

    # --- Identity (§18) ---

    def fetch_agent_identity(self) -> AgentFacts:
        """Resolve the Agent Identity: login and numeric id (§18)."""
        response = self._request("GET", "/user")
        if response.status_code != 200:
            raise _read_error("GET", "/user", response)
        payload = self._json_body(response, "GET", "/user")
        if not isinstance(payload, dict):
            raise StepTrackerError(
                "GET /user returned an unexpected body",
                method="GET",
                path="/user",
                status_code=200,
                failure_class="gitlab",
            )
        login = _user_login(payload)
        account_id = _user_id(payload)
        if not login or account_id is None:
            raise StepTrackerError(
                "GET /user returned an unexpected body",
                method="GET",
                path="/user",
                status_code=200,
                failure_class="gitlab",
            )
        return AgentFacts(login=login, account_id=account_id)

    def fetch_repository_owner_id(self) -> int:
        """Unimplemented: a GitLab tracker has no repository owner (§18).

        Callers apply the dedicated-only rule without detection instead of
        calling this, exactly as for the Jira tracker.
        """
        raise NotImplementedError(
            "the GitLab tracker has no repository-owner identity: "
            "apply the dedicated-only rule (ADR 0038)"
        )

    def _resolve_agent_id(self) -> int:
        """The Agent Identity's numeric id, resolved from ``GET /user`` if unbound."""
        if self.agent_id is not None:
            return self.agent_id
        return self.fetch_agent_identity().account_id

    # --- Payload helpers ---

    def _json_body(self, response: requests.Response, method: str, path: str) -> Any:
        """The JSON body of one response; a malformed body is a provider failure."""
        try:
            return response.json()
        except ValueError as exc:
            raise StepTrackerError(
                f"{method} {path} returned a malformed body",
                method=method,
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            ) from exc

    def _dict_body(
        self, response: requests.Response, method: str, path: str
    ) -> dict[str, Any]:
        """The JSON object body of one response."""
        payload = self._json_body(response, method, path)
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"{method} {path} returned an unexpected body",
                method=method,
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return payload

    def _list_page(
        self, path: str, params: dict[str, Any], page: int
    ) -> Page:
        """Read one numbered page of a listing endpoint (§14)."""
        query = urlencode({**params, "page": page, "per_page": _PAGE_SIZE})
        full_path = f"{path}?{query}"
        response = self._request("GET", full_path)
        if response.status_code != 200:
            raise _read_error("GET", path, response)
        batch = self._json_body(response, "GET", path)
        if not isinstance(batch, list):
            raise StepTrackerError(
                f"GET {path} returned an unexpected body",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return Page(entries=batch)

    def _list_all[T](
        self,
        path: str,
        convert: Callable[[dict[str, Any]], T],
        params: dict[str, Any] | None = None,
    ) -> list[T]:
        """Every entry of a listing endpoint, page by page, in list order.

        A failed or malformed page raises; no partial result is yielded.
        """
        return collect_pages(
            lambda page: self._list_page(path, params or {}, page),
            convert,
            paging=PAGE_NUMBERS,
            page_size=_PAGE_SIZE,
        )

    def _issue_from_payload(self, payload: dict[str, Any]) -> TrackedInput:
        """Report one issue's guard and Gate facts from its JSON."""
        iid = payload.get("iid")
        if not isinstance(iid, int) or isinstance(iid, bool):
            raise StepTrackerError(
                "GET issues returned an issue carried no iid",
                method="GET",
                path=f"{self._project_path()}/issues",
                status_code=200,
                failure_class="gitlab",
            )
        author = _user_map(payload, "author")
        return TrackedInput(
            number=iid,
            input_type="issue",
            title=str(payload.get("title") or ""),
            body=str(payload.get("description") or ""),
            is_open=payload.get("state") == "opened",
            labels=_label_names(payload),
            assignees=tuple(
                login
                for login in (_assignee_login(entry) for entry in _assignee_entries(payload))
                if login
            ),
            created_at=str(payload.get("created_at") or ""),
            author_login=_user_login(author),
            author_id=_user_id(author),
        )

    def _read_issue_payload(self, number: int) -> dict[str, Any]:
        """Read one issue's raw JSON; a 404 is :class:`InputNotFound`."""
        path = self._issue_path(number)
        response = self._request("GET", path)
        if response.status_code == 404:
            raise InputNotFound("GET", path)
        if response.status_code != 200:
            raise _read_error("GET", path, response)
        return self._dict_body(response, "GET", path)

    # --- Selection reads (§5) ---

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        """Read one issue with every guard and Gate fact (§5, §7)."""
        if input_type != "issue":
            raise StepTrackerError(
                f"the GitLab tracker serves issues only, not {input_type}",
                method="GET",
                path=self._issue_path(number),
                failure_class="gitlab",
            )
        return self._issue_from_payload(self._read_issue_payload(number))

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        """List the open issues carrying ``selection_label`` (§5.2).

        Read-only: selection writes nothing. The label match is exact and
        case-sensitive, applied again client-side over the server filter,
        and the candidates are reported in creation order.
        """
        entries = self._list_all(
            f"{self._project_path()}/issues",
            lambda entry: entry,
            {
                "state": "opened",
                "labels": selection_label,
                "order_by": "created_at",
                "sort": "asc",
            },
        )
        candidates: list[TrackedInput] = []
        for entry in entries:
            state = entry.get("state")
            if state is not None and state != "opened":
                continue
            if selection_label not in _label_names(entry):
                continue
            candidates.append(self._issue_from_payload(entry))
        candidates.sort(key=lambda candidate: (candidate.created_at, candidate.number))
        return candidates

    def list_pull_request_candidates(
        self, selection_label: str
    ) -> list[TrackedInput]:
        """No pull requests live on a GitLab tracker: always empty (§5.2).

        Read-only: selection writes nothing.
        """
        _ = selection_label
        return []

    # --- Selection Label authorisation (§5.1) ---

    def _label_event_lookup(self, user_id: int) -> dict[str, Any] | None:
        """Look one user up by numeric id for the bot flag (§5.1).

        ``None`` where the user is missing (a 404); any other failed or
        malformed lookup raises a provider failure.
        """
        path = f"/users/{user_id}"
        response = self._request("GET", path)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _read_error("GET", path, response)
        payload = self._json_body(response, "GET", path)
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"GET {path} returned an unexpected body",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return payload

    def _is_verifiable_account(self, user_id: int, username: str) -> bool:
        """Whether GitLab still lists the account outside its internal ones (§5.1).

        Deleting a user or a bot moves its label events to the Ghost User,
        which ``GET /users/:id`` reports as ``bot: false`` like any human.
        ``exclude_internal`` is GitLab's documented filter for such accounts.
        The list also leaves out blocked and banned users for a token
        without admin rights, so their labels are unverifiable too.
        """
        page = self._list_page(
            "/users", {"username": username, "exclude_internal": "true"}, 1
        )
        return any(
            isinstance(entry, dict) and _user_id(entry) == user_id
            for entry in page.entries
        )

    def read_labeled_event(
        self, number: int, input_type: InputType, label: str
    ) -> LabeledEvent | None:
        """Read the effective Selection Label addition for one issue or merge request (§5.1).

        The complete ordered resource-label-event history decides: a
        later removal revokes an addition, and a re-addition after
        removal is a new effective addition with its own actor and time.
        ``None`` where the last matching event is a removal or there is
        none, where the actor carries no numeric id, where the user
        lookup by that id reports no user or no ``bot`` field, or where
        the users list no longer verifies a ``bot: false`` account (the
        Ghost User that takes over a deleted account's events) — without verifiable direct
        evidence there is no authorisation to test, so the Claim is
        refused. The actor type is ``Bot`` only when the
        lookup reports ``bot: true`` and ``User`` only when it reports
        ``bot: false``; a failed lookup raises a provider failure.
        An event whose label was deleted (an explicit ``label: null``
        with a valid envelope and no fallback name) is skipped wherever
        it sits, so it cannot block a valid addition; an unreadable
        label name or a malformed matching/deleted-label event raises
        instead of silently discarding the history (#970).
        """
        base_path = (
            self._merge_request_path(number)
            if input_type == "pull-request"
            else self._issue_path(number)
        )
        path = f"{base_path}/resource_label_events"
        events: list[dict[str, Any]] = []
        page_number = 1
        while True:
            page = self._list_page(path, {}, page_number)
            for entry in page.entries:
                if not isinstance(entry, dict):
                    raise StepTrackerError(
                        f"GET {path} returned a non-object entry",
                        method="GET",
                        path=path,
                        status_code=200,
                        failure_class="gitlab",
                    )
                events.append(entry)
            if len(page.entries) < _PAGE_SIZE:
                break
            page_number += 1

        def _usable_event_id(event: dict[str, Any]) -> int | None:
            event_id = event.get("id")
            if isinstance(event_id, int) and not isinstance(event_id, bool):
                return event_id
            return None

        def _chronology(event: dict[str, Any]) -> tuple[str, int]:
            created = event.get("created_at")
            event_id = _usable_event_id(event)
            return (
                created if isinstance(created, str) else "",
                event_id if event_id is not None else 0,
            )

        def _valid_created_at(value: Any) -> bool:
            if not isinstance(value, str) or not value.strip():
                return False
            text = value.strip()
            candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            try:
                datetime.fromisoformat(candidate)
            except ValueError:
                return False
            return True

        def _action_of(event: dict[str, Any]) -> str | None:
            action = event.get("action")
            if action is None:
                milestone = event.get("event")
                action = (
                    "add"
                    if milestone == "labeled"
                    else "remove"
                    if milestone == "unlabeled"
                    else None
                )
            return str(action) if action in ("add", "remove") else None

        def _envelope_error(event: dict[str, Any]) -> str | None:
            """Why an event's envelope is unreadable, or ``None`` when valid."""
            if _usable_event_id(event) is None:
                return "invalid event id (missing or non-integer id)"
            if not _valid_created_at(event.get("created_at")):
                return "invalid created_at"
            if _action_of(event) is None:
                return "missing or unrecognised action"
            return None

        def _unreadable(event: dict[str, Any], reason: str) -> StepTrackerError:
            event_id = _usable_event_id(event)
            suffix = f" (event id {event_id})" if event_id is not None else ""
            return StepTrackerError(
                f"GET {path} returned an unreadable resource label "
                f"event: {reason}{suffix}",
                method="GET",
                path=path,
                failure_class="gitlab",
            )

        matching: list[tuple[dict[str, Any], str]] = []
        for event in events:
            raw_label = event.get("label")
            if isinstance(raw_label, dict):
                dict_name = raw_label.get("name")
                if not isinstance(dict_name, str):
                    raise _unreadable(
                        event, "label name is missing or not a string"
                    )
                name = dict_name
            elif isinstance(raw_label, str):
                name = raw_label
            else:
                # ``label_name`` is the fallback only where the label
                # itself is not a dict/string carrying the name.
                fallback = event.get("label_name")
                if fallback is None:
                    if "label" in event and raw_label is None:
                        # A deleted label: GitLab nullifies ``label_id``
                        # and exposes a null label. Skip such an event
                        # only when its envelope is otherwise valid, so
                        # it never blocks a valid addition (#970).
                        envelope_error = _envelope_error(event)
                        if envelope_error is not None:
                            raise _unreadable(
                                event,
                                "deleted-label event (label is null) "
                                f"has an invalid envelope: {envelope_error}",
                            )
                        continue
                    raise _unreadable(event, "no readable label name")
                if not isinstance(fallback, str):
                    raise _unreadable(
                        event, "label_name fallback is not a string"
                    )
                name = fallback
            if name != label:
                continue
            envelope_error = _envelope_error(event)
            if envelope_error is not None:
                raise _unreadable(
                    event,
                    f"malformed event for label {label!r}: {envelope_error}",
                )
            action = _action_of(event)
            assert action is not None
            matching.append((event, action))

        effective: dict[str, Any] | None = None
        for event, action in sorted(matching, key=lambda pair: _chronology(pair[0])):
            if action == "add":
                effective = event
            else:
                effective = None
        if effective is None:
            return None
        actor = _user_map(effective, "user", "actor", "author")
        actor_id = _user_id(actor)
        if actor_id is None:
            return None
        looked_up = self._label_event_lookup(actor_id)
        if looked_up is None:
            return None
        looked_up_id = looked_up.get("id")
        if (
            not isinstance(looked_up_id, int)
            or isinstance(looked_up_id, bool)
            or looked_up_id != actor_id
        ):
            return None
        bot = looked_up.get("bot")
        if bot is True:
            actor_type = "Bot"
        elif bot is False:
            username = _user_login(looked_up)
            if not username or not self._is_verifiable_account(actor_id, username):
                return None
            actor_type = "User"
        else:
            return None
        created_at = effective.get("created_at")
        return LabeledEvent(
            label=label,
            actor_login=_user_login(actor) or _user_login(looked_up),
            actor_id=actor_id,
            actor_type=actor_type,
            created_at=created_at if isinstance(created_at, str) else "",
        )

    # --- Blockers (§5.2) ---

    def has_open_blocker(
        self,
        number: int,
        input_type: InputType,
        *,
        description_blockers: bool | None = None,
    ) -> bool:
        """Whether the issue has an open blocker (§5.2, §5.3).

        A native ``is_blocked_by`` link whose other issue is not closed
        always counts. When the Workflow's ``input.description-blockers``
        setting is on (passed per call, or this tracker's own
        ``description_blockers`` default when the caller omits it), a
        blocker the description declares in one of the two §5.3 forms
        counts the same way. With the setting off the declared form is
        not even read: behaviour and requests are those of the native
        check alone.

        Every declared blocker is read before the answer is given, even
        when one is already known open: a declared blocker that does not
        exist (or that the token cannot see, a 404) counts as open and
        is logged with its number, a reference to another project
        likewise counts as open and is logged, and any other failed or
        malformed read raises :class:`StepTrackerError` classed
        ``gitlab``. A declaration only ever narrows: it never
        authorises, and only the direct references are read — a cycle or
        a self-reference simply stays excluded, with no recursion.
        """
        _ = input_type
        blocked = self._has_open_native_blocker(number)
        enabled = (
            self.description_blockers
            if description_blockers is None
            else description_blockers
        )
        if not enabled:
            return blocked
        declared = declared_blockers_in_description(
            self._read_description(number),
            self.project_path,
            instance_url=self.instance_url,
        )
        if declared.foreign:
            # Never log the description or a full URL here: an unsupported
            # reference may carry credentials or a query string (#967).
            # Only the candidate number and generic wording are logged;
            # a local 404 below still names its local blocker number.
            _logger.warning(
                "issue %s declares a blocker in its description that is "
                "not an issue of this project; treating it as an open blocker",
                number,
            )
            blocked = True
        for blocker_number in declared.local:
            if self._declared_blocker_is_open(blocker_number, number):
                blocked = True
        return blocked

    def _has_open_native_blocker(self, number: int) -> bool:
        """The native ``is_blocked_by`` read (§5.2), validated in full.

        An ``is_blocked_by`` link whose other issue is not closed counts;
        ``blocks`` and ``relates_to`` links and closed blockers do not.

        The list endpoint returns the linked issues themselves, flat:
        ``iid``/``project_id``/``state`` belong to the other issue and
        ``link_type`` is seen from this issue. It is not paginated, so
        exactly one GET (without ``page``/``per_page``) reads every link.
        A non-200 status or a malformed body/entry raises instead of
        counting as "no blocker": every entry is validated, so a
        malformed entry raises even when an open blocker was already seen.
        """
        path = f"{self._issue_path(number)}/links"
        response = self._request("GET", path)
        if response.status_code != 200:
            raise _read_error("GET", path, response)
        payload = self._json_body(response, "GET", path)
        if not isinstance(payload, list):
            raise StepTrackerError(
                f"GET {path} returned an unexpected body",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        blocked = False
        for entry in payload:
            if not isinstance(entry, dict):
                raise StepTrackerError(
                    f"GET {path} returned a malformed link entry",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                )
            link_type = entry.get("link_type")
            if not isinstance(link_type, str):
                raise StepTrackerError(
                    f"GET {path} returned a link entry without a link_type",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                )
            if link_type != "is_blocked_by":
                continue
            state = entry.get("state")
            if not isinstance(state, str):
                raise StepTrackerError(
                    f"GET {path} returned a blocker link without a state",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                )
            if state != "closed":
                blocked = True
        return blocked

    def _read_description(self, number: int) -> str:
        """The issue's description text; any failed or malformed read raises."""
        path = self._issue_path(number)
        response = self._request("GET", path)
        if response.status_code != 200:
            raise _read_error("GET", path, response)
        payload = self._dict_body(response, "GET", path)
        if "description" not in payload:
            raise StepTrackerError(
                f"GET {path} returned an issue without a description field",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        description = payload.get("description")
        if description is None:
            return ""
        if not isinstance(description, str):
            raise StepTrackerError(
                f"GET {path} returned an issue without a text description",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return description

    def _declared_blocker_is_open(self, blocker_number: int, number: int) -> bool:
        """Whether one declared blocker is not closed (§5.3).

        A 404 — the issue does not exist, or the token cannot see it —
        counts as open and is logged with its number; any other non-200
        status or a malformed body raises, never counts as no blocker.
        """
        path = self._issue_path(blocker_number)
        response = self._request("GET", path)
        if response.status_code == 404:
            _logger.warning(
                "issue %s declares blocker #%s in its description, but that "
                "issue was not found; treating it as an open blocker",
                number,
                blocker_number,
            )
            return True
        if response.status_code != 200:
            raise _read_error("GET", path, response)
        payload = self._dict_body(response, "GET", path)
        state = payload.get("state")
        if not isinstance(state, str):
            raise StepTrackerError(
                f"GET {path} returned a declared blocker without a state",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return state != "closed"

    # --- Claim writes (§6) ---

    def _assignee_id_for(self, entry: Any) -> int:
        """The numeric id of one existing assignee, resolved where needed.

        GitLab replaces the whole assignee list on write, so every
        existing assignee needs its id before the write: an entry carrying
        only a login is resolved through the user lookup, and an
        unresolvable entry refuses the write rather than dropping it.
        """
        if isinstance(entry, dict):
            found = _user_id(entry)
            if found is not None:
                return found
            login = _user_login(entry)
        elif isinstance(entry, str):
            login = entry
        else:
            login = ""
        if login:
            path = f"/users?username={quote(login, safe='')}"
            response = self._request("GET", path)
            if response.status_code == 200:
                body = self._json_body(response, "GET", "/users")
                if isinstance(body, list):
                    for candidate in body:
                        if isinstance(candidate, dict) and _user_id(candidate) is not None:
                            return _user_id(candidate) or 0
        raise StepTrackerError(
            f"assignee {login!r} carries no resolvable numeric id",
            method="GET",
            path=self._project_path(),
            failure_class="gitlab",
        )

    def _put_assignees(self, number: int, assignee_ids: list[int]) -> None:
        """Replace the issue's assignee list with exactly ``assignee_ids``."""
        path = self._issue_path(number)
        response = self._request("PUT", path, json={"assignee_ids": assignee_ids})
        if response.status_code not in (200, 201):
            raise _write_error("PUT", path, response)

    def assign_input(self, number: int, input_type: InputType) -> None:
        """Assign the Agent Identity: the Claim's first write (§6).

        GitLab replaces the whole assignee list, so the current list is
        read immediately before the write and the Agent Identity is added
        to it — every other assignment is left as it stands.
        """
        _ = input_type
        payload = self._read_issue_payload(number)
        entries = _assignee_entries(payload)
        agent_id = self._resolve_agent_id()
        current = [self._assignee_id_for(entry) for entry in entries]
        if agent_id in current:
            return
        self._put_assignees(number, [*current, agent_id])

    def unassign_input(self, number: int, input_type: InputType) -> None:
        """Remove the Agent Identity's assignment, only the Worker's own (§6).

        The current list is read immediately before the write; an issue
        assigned to someone else is left unchanged, and any other
        assignments are kept.
        """
        _ = input_type
        payload = self._read_issue_payload(number)
        entries = _assignee_entries(payload)
        logins = [_assignee_login(entry) for entry in entries]
        agent_id = self.agent_id
        if agent_id is not None:
            current = [self._assignee_id_for(entry) for entry in entries]
            if agent_id not in current:
                return
            remaining = [entry_id for entry_id in current if entry_id != agent_id]
        elif self.agent_login in logins:
            remaining = [
                self._assignee_id_for(entry)
                for entry in entries
                if _assignee_login(entry) != self.agent_login
            ]
        else:
            return
        self._put_assignees(number, remaining)

    # --- Comments (§6, §14) ---

    def _comment_from_payload(self, payload: dict[str, Any]) -> InputComment:
        """Read one note as a comment."""
        raw_id = payload.get("id")
        comment_id = (
            raw_id
            if isinstance(raw_id, int) and not isinstance(raw_id, bool)
            else 0
        )
        author = _user_map(payload, "author")
        body = payload.get("body")
        text = body if isinstance(body, str) else ""
        created = payload.get("created_at")
        updated = payload.get("updated_at")
        return InputComment(
            comment_id=comment_id,
            body=text,
            author_login=_user_login(author),
            author_id=_user_id(author),
            marker_present="attempt=" in text and "kind=" in text,
            created_at=created if isinstance(created, str) else "",
            updated_at=updated if isinstance(updated, str) else None,
        )

    def _post_note(
        self, number: int, input_type: InputType, body: str
    ) -> InputComment:
        """Post one note on the issue and read it back as a comment.

        Every note the Worker composes on a GitLab issue — Claim, terminal
        and post-comment alike — is escaped here, the single posting site,
        so no composed line-shaped Quick Action executes; the Attempt
        Marker stays byte-identical and findable (#881).
        """
        _ = input_type
        path = self._notes_path(number)
        response = self._request(
            "POST", path, json={"body": escape_gitlab_quick_actions(body)}
        )
        if response.status_code not in (200, 201):
            raise _write_error("POST", path, response)
        payload = self._dict_body(response, "POST", path)
        return self._comment_from_payload(payload)

    def post_claim_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        """Post the Claim Comment bearing the Attempt Marker (§6.1)."""
        _ = marker
        return self._post_note(number, input_type, body)

    def post_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        """Post one comment on the issue, body already rendered (§10.7)."""
        _ = marker
        return self._post_note(number, input_type, body)

    def list_comments(
        self, number: int, input_type: InputType
    ) -> list[InputComment]:
        """List the issue's notes as comments, oldest first (§6.1, §14).

        System notes are not comments and are not reported.
        """
        _ = input_type

        def _convert(entry: dict[str, Any]) -> InputComment | None:
            if entry.get("system") is True:
                return None
            return self._comment_from_payload(entry)

        found = self._list_all(
            self._notes_path(number),
            _convert,
            {"sort": "asc", "order_by": "created_at"},
        )
        return [comment for comment in found if comment is not None]

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        """Find our note by Attempt Marker (§14).

        Scans the full paginated list for the exact rendered marker on a
        note authored by the Agent Identity — filtered by its numeric id
        where bound, otherwise by login. A marker copied by another
        account never matches.
        """
        rendered = self.format_marker(marker)
        return first_match(
            self.list_comments(number, input_type),
            lambda comment: rendered in comment.body,
            lambda comment: authored_by_agent(
                comment, agent_id=self.agent_id, agent_login=self.agent_login
            ),
        )

    def find_comments_by_body_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> list[InputComment]:
        """Find every Agent-authored note carrying ``marker`` in its body."""
        rendered = self.format_marker(marker)
        return [
            comment
            for comment in self.list_comments(number, input_type)
            if rendered in comment.body
            and authored_by_agent(
                comment, agent_id=self.agent_id, agent_login=self.agent_login
            )
        ]

    def delete_comment(
        self, number: int, input_type: InputType, comment_id: int
    ) -> None:
        """Delete one of the Worker's own notes (§6.2, §16.2).

        GitLab deletes a note under its parent issue, so the parent is
        the named input number — no process-local parent map is relied
        on, which keeps the delete addressed correctly after a restart.
        A note already absent is the successful no-op, not a failure.
        """
        _ = input_type
        path = f"{self._notes_path(number)}/{comment_id}"
        response = self._request("DELETE", path)
        if is_idempotent_missing(response.status_code):
            return
        if response.status_code not in (200, 202, 204):
            raise _write_error("DELETE", path, response)

    # --- Labels (§15.3) ---

    def _current_labels(self, number: int) -> tuple[str, ...]:
        """The issue's current label names, read immediately before a write."""
        return _label_names(self._read_issue_payload(number))

    def _put_labels(self, number: int, payload: dict[str, object]) -> None:
        """Write label changes to the issue, naming only the changed labels."""
        path = self._issue_path(number)
        response = self._request("PUT", path, json=payload)
        if is_idempotent_missing(response.status_code):
            return
        if response.status_code not in (200, 201):
            raise _write_error("PUT", path, response)

    def remove_label(self, number: int, input_type: InputType, label: str) -> None:
        """Remove one label from the issue (§15.3).

        Idempotent: a label already absent is the successful no-op. Only
        the named label changes; every other label is kept.
        """
        _ = input_type
        if label not in self._current_labels(number):
            return
        self._put_labels(number, {"remove_labels": label})

    def add_labels(
        self, number: int, input_type: InputType, labels: tuple[str, ...]
    ) -> None:
        """Apply end labels declared for the Terminal Outcome (§15.3).

        Only the named labels are added; every other label is kept.
        Empty is a no-op.
        """
        _ = input_type
        if not labels:
            return
        self._put_labels(number, {"add_labels": ",".join(labels)})

def make_gitlab_tracker(
    *,
    project_path: str = "",
    project_id: int = 0,
    instance_url: str = "",
    token: str | None = None,
    client: GitLabClient | None = None,
    agent_login: str = "",
    agent_id: int | None = None,
    description_blockers: bool = False,
) -> GitLabTracker:
    """Build the production GitLab issue tracker for the Agent Identity.

    The adapter owns the concrete client when only the credential and the
    instance coordinates are given; callers pass the token, never a
    client, in production.
    """
    profile = GITHUB_PROFILE
    if instance_url:
        from coding_agent.inputs.gitlab_host import gitlab_profile_for_instance

        profile = gitlab_profile_for_instance(instance_url)
    transport = client
    if transport is None:
        if token is None:
            raise ValueError("make_gitlab_tracker requires a token or a client")
        transport = GitLabClient(token, base_url=api_base_for_instance(instance_url))
    return GitLabTracker(
        project_path=project_path,
        project_id=project_id,
        instance_url=instance_url,
        client=transport,
        agent_login=agent_login,
        agent_id=agent_id,
        description_blockers=description_blockers,
        _profile=profile,
    )


# Aliases mirroring the Jira adapter's factory names.
gitlab_issue_tracker = make_gitlab_tracker
make_issue_tracker = make_gitlab_tracker
GitLabIssueTracker = GitLabTracker

__all__ = [
    "GitLabIssueTracker",
    "GitLabTracker",
    "declared_blockers_in_description",
    "escape_gitlab_quick_actions",
    "fenced_line_indices",
    "find_gitlab_quick_action",
    "gitlab_issue_tracker",
    "is_gitlab_tracker",
    "make_gitlab_tracker",
    "make_issue_tracker",
    "split_markdown_lines",
]
