"""Relay: the versioned terminal record one Workflow hands the next (§22).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §22 (a
Workflow whose Attempt ends with a Terminal Outcome that declares
``relay`` passes the Target Issue — or its delivery pull request, or,
for a `pull-request` sender, its own input pull request — to another
Workflow of the same Workflow Configuration through the receiver's
Relay Label) and §15 (the terminal comment).

The sender's single terminal comment carries one Relay record in a fenced
block: the source Attempt, the source and target Workflow, the Target
Issue (the source issue plus the delivery pull request for a
pull-request receiver from an `issue` sender; for a `pull-request`
sender, the handed-over pull request, the ended head SHA, and the
source issue only where the chain started from one), the Terminal
Outcome, the receiver's Relay Label and the
**originating human authorisation** (the actor and time of the Selection
Label that started the chain, carried forward unchanged through every
Relay). The receiving Worker trusts the record only after the checks of
:func:`coding_agent.inputs.relay.newest_terminal_relay`; a Relay never
creates an authorisation, it only carries one.

Model-free and network-free, like :mod:`coding_agent.runtime.round_handoff`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

RelayReason = Literal["relay-label", "relay-replaced", "relay-undeclared"]
"""Relay-lane ineligibility reasons (§22)."""

RELAY_RECORD_VERSION = 1
"""The version of the Relay record this build writes and reads (§22).

A newer writer's record reads as absent, never as a guess.
"""

RELAY_FENCE = "<!-- relay-record v1"
"""The opening line of the machine-readable record block (§22).

The version an `issue` sender writes. A `pull-request` sender writes v2
(below): its record may omit the source `issue` and names the head SHA
the sending Attempt ended on, so an older release — which searches only
for this fence — reads a v2 record as absent, never as a guess.
"""

RELAY_FENCE_V2 = "<!-- relay-record v2"
"""The opening line of a pull-request sender's Relay record (§22)."""

RELAY_FENCE_CLOSE = "-->"
"""The closing line of the machine-readable record block (§22)."""

RELAY_REASONS: tuple[RelayReason, ...] = (
    "relay-label",
    "relay-replaced",
    "relay-undeclared",
)
"""Relay-lane ineligibility reasons (§22).

``relay-label`` names a missing Relay Label signal; ``relay-replaced`` an
absent, invalid, forged, mismatched or superseded record; ``relay-undeclared``
a record whose Relay the receiver's own pinned configuration does not
declare. The shared guard reasons (``closed``, ``assigned``, ``blocker``,
``claim``, ``agent-pr``) read the same as selection.
"""

RELAY_MISSING_AUTHORISATION = "missing-authorisation"
"""The reason a sender records no Relay: its Attempt pinned no human
authorisation to carry forward (§22)."""

RELAY_MISSING_DELIVERY_PR = "missing-delivery-pr"
"""The reason an issue sender with a pull-request Relay target records no
Relay: the Attempt opened no delivery pull request to hand over (§22)."""

RELAY_MISSING_HEAD_SHA = "missing-head-sha"
"""The reason a pull-request sender records no Relay: the head SHA the
Attempt ended on could not be determined, so the record could not name
the head it hands over (§22)."""

RELAY_EXHAUSTED = "relay-exhausted"
"""The reason a sender records no Relay: the outcome's declared Relay
bound is exhausted in this series, so the configured end labels apply
and no Relay Label is written (§22)."""


@dataclass(frozen=True)
class OriginAuthorisation:
    """The originating human authorisation a Relay carries (§22).

    ``actor``/``actor_id`` are required (the Selection Label author of the
    chain's first Claim); ``actor_type``/``actor_at`` ride only where pinned.
    """

    actor: str
    actor_id: int
    actor_type: str = ""
    actor_at: str = ""


@dataclass(frozen=True)
class RelayRound:
    """One bounded Relay edge's counter in a series (§22).

    ``used`` counts how many times the edge (``source_workflow`` /
    ``outcome``) has been taken in this series including the take this
    record carries; ``limit`` is the bound fixed when the series first
    took the edge.
    """

    source_workflow: str
    outcome: str
    used: int
    limit: int

    @property
    def key(self) -> str:
        """The edge's record key, ``<source-workflow>.<outcome>``."""
        return f"{self.source_workflow}.{self.outcome}"


def format_relay_rounds(rounds: tuple[RelayRound, ...]) -> str:
    """Render round counters as ``edge=used/limit …`` (§22)."""
    return " ".join(f"{entry.key}={entry.used}/{entry.limit}" for entry in rounds)


def parse_relay_rounds(value: str) -> tuple[RelayRound, ...] | None:
    """Parse a ``rounds`` field value, or ``None`` where malformed (§22).

    Strict: every space-separated token is ``<workflow>.<outcome>=
    <used>/<limit>`` with id-shaped names, decimal counters, ``used`` at
    least 1, ``limit`` at least 1 and ``used`` not over ``limit``; a
    repeated edge is malformed.
    """
    tokens = value.split()
    if not tokens:
        return None
    found: list[RelayRound] = []
    seen: set[str] = set()
    for token in tokens:
        key, separator, counter = token.partition("=")
        workflow, dot, outcome = key.partition(".")
        used_text, slash, limit_text = counter.partition("/")
        if (
            not separator
            or not dot
            or not slash
            or not workflow
            or not outcome
            or "." in outcome
            or not used_text.isdigit()
            or not limit_text.isdigit()
            or key in seen
        ):
            return None
        seen.add(key)
        used, limit = int(used_text), int(limit_text)
        if used < 1 or limit < 1 or used > limit:
            return None
        found.append(RelayRound(workflow, outcome, used, limit))
    return tuple(found)


@dataclass(frozen=True)
class RelayRecord:
    """One parsed Relay record (§22).

    ``origin`` is the originating human authorisation carried forward
    unchanged through every Relay; ``identity_mode`` is the mode the
    chain's first Claim checked it under. ``issue`` is the source issue
    for a pull-request Relay (with ``pull_request`` naming the delivery
    pull request) and the Target Issue itself for an issue Relay
    (with ``pull_request`` ``None``). For a Relay sent by a
    `pull-request` Workflow, ``pull_request`` names the sender's own
    input pull request, ``issue`` names the source issue only where the
    chain started from one (``None`` where it did not), and
    ``head_sha`` names the head the sending Attempt ended on.
    """

    source_attempt: str
    source_workflow: str
    target_workflow: str
    issue: int | None
    outcome: str
    relay_label: str
    origin: OriginAuthorisation
    identity_mode: str = ""
    pull_request: int | None = None
    head_sha: str | None = None
    rounds: tuple[RelayRound, ...] = ()
    """The bounded-edge counters this series carries (§22).

    One counter per bounded edge already taken in the series; empty where
    the edge this record takes is unbounded and no bounded edge was taken
    yet, so records of files without ``max-rounds`` are unchanged.
    """
    note: str | None = None
    """The carried note text, bounded and redacted at publication (§22).

    ``None`` where the sender's Relay declared no ``note`` (or the sender
    is an `issue` Workflow, which carries none). Rendered last in the
    block, below a ``note:`` line, with any line that would close the
    block escaped — a note can never close or forge the record."""
    version: int | None = None
    """The fence version this record was written under (§22, #997).

    ``1`` is an `issue` sender's record; ``2`` is a `pull-request`
    sender's. The sender shape is read from this version, never inferred
    from number equality: GitLab issue and merge-request numbers are
    separate sequences, so issue ``#N`` and merge request ``!N`` must
    never be confused. Retained on parse so the version round-trips.
    ``None`` (only at construction) infers from the v2-only fields —
    a head SHA, or no source issue; after construction it is always
    ``1`` or ``2``, and an explicit version is never rewritten."""

    def __post_init__(self) -> None:
        if self.version is None:
            inferred = 2 if (self.head_sha or self.issue is None) else 1
            object.__setattr__(self, "version", inferred)


def render_relay_block(record: RelayRecord) -> str:
    """Render the machine-readable record block (§22).

    A pull-request sender's record (a ``head_sha``, or no source
    ``issue``) renders under the v2 fence; every other record keeps the
    v1 fence earlier releases wrote and read.
    """
    fields = [
        f"source_attempt: {record.source_attempt}",
        f"source_workflow: {record.source_workflow}",
        f"target_workflow: {record.target_workflow}",
    ]
    if record.issue is not None:
        fields.append(f"issue: {record.issue}")
    fields.extend(
        [
            f"outcome: {record.outcome}",
            f"relay_label: {record.relay_label}",
            f"origin_actor: {record.origin.actor}",
            f"origin_actor_id: {record.origin.actor_id}",
        ]
    )
    if record.pull_request is not None:
        fields.append(f"pull_request: {record.pull_request}")
    if record.head_sha:
        fields.append(f"head_sha: {record.head_sha}")
    if record.rounds:
        fields.append(f"rounds: {format_relay_rounds(record.rounds)}")
    if record.origin.actor_type:
        fields.append(f"origin_actor_type: {record.origin.actor_type}")
    if record.origin.actor_at:
        fields.append(f"origin_actor_at: {record.origin.actor_at}")
    if record.identity_mode:
        fields.append(f"identity_mode: {record.identity_mode}")
    fence = RELAY_FENCE_V2 if record.version == 2 else RELAY_FENCE
    body = fence + "\n" + "\n".join(fields)
    if record.note:
        # The note rides last, below its own line, mirroring the Round
        # Handoff record (§8): a line that would close the block is
        # escaped, so the note can never close or forge the record.
        normalized = "\n".join(record.note.splitlines())
        escaped = "\n".join(
            "-- >" if line == RELAY_FENCE_CLOSE else line
            for line in normalized.split("\n")
        )
        body += "\nnote:\n" + escaped
    return body + "\n" + RELAY_FENCE_CLOSE


def render_relay_section(record: RelayRecord) -> str:
    """Render the operator-visible section plus the machine record (§22)."""
    if record.pull_request is not None:
        from_issue = (
            f" (from issue #{record.issue})" if record.issue is not None else ""
        )
        headline = (
            f"Relay: {record.source_attempt} passes pull request "
            f"#{record.pull_request}{from_issue} to "
            f"workflow {record.target_workflow} under "
            f"{record.relay_label} ({record.outcome})"
        )
    else:
        headline = (
            f"Relay: {record.source_attempt} passes #{record.issue} to "
            f"workflow {record.target_workflow} under "
            f"{record.relay_label} ({record.outcome})"
        )
    return "\n".join(
        [
            headline,
            (
                f"Originating authorisation: {record.origin.actor} "
                f"(id {record.origin.actor_id})"
                + (f" at {record.origin.actor_at}" if record.origin.actor_at else "")
            ),
            render_relay_block(record),
        ]
    )


def render_relay_diagnostic(reason: str, detail: str) -> str:
    """Render the operator-visible line for a Relay that is not recorded (§22)."""
    return f"Relay: no relay ({reason}): {detail}"


def parse_relay_block(body: str) -> RelayRecord | None:
    """Parse the Relay record block, or ``None`` where absent or invalid (§22).

    Strict: the fence, every required field and the integer fields must be
    exactly right, or the block reads as absent. Unknown fields are ignored
    so an older reader skips what a newer writer adds; the version line
    itself must match exactly. Both fences are read: v1, which earlier
    releases wrote, and v2, a pull-request sender's record, whose
    ``issue`` field may be absent (the chain started from no issue) and
    may carry a ``head_sha``. A v1 block still requires ``issue``; any
    other version reads as absent.
    """
    version: int | None = None
    start = body.find(RELAY_FENCE_V2)
    if start >= 0:
        version = 2
        fence = RELAY_FENCE_V2
    else:
        start = body.find(RELAY_FENCE)
        if start < 0:
            return None
        version = 1
        fence = RELAY_FENCE
    rest = body[start + len(fence):]
    if not rest.startswith("\n"):
        return None
    lines = rest[1:].splitlines()
    try:
        close_at = lines.index(RELAY_FENCE_CLOSE)
    except ValueError:
        return None
    fields: dict[str, str] = {}
    note_lines: list[str] | None = None
    for line in lines[:close_at]:
        if note_lines is not None:
            note_lines.append(RELAY_FENCE_CLOSE if line == "-- >" else line)
            continue
        if line == "note:":
            note_lines = []
            continue
        key, separator, value = line.partition(": ")
        if not separator or not key or " " in key or key in fields:
            return None
        fields[key] = value
    try:
        origin_actor_id = int(fields["origin_actor_id"])
        source_attempt = fields["source_attempt"]
        source_workflow = fields["source_workflow"]
        target_workflow = fields["target_workflow"]
        outcome = fields["outcome"]
        relay_label = fields["relay_label"]
        origin_actor = fields["origin_actor"]
    except (KeyError, ValueError):
        return None
    issue: int | None = None
    if "issue" in fields:
        try:
            issue = int(fields["issue"])
        except ValueError:
            return None
        if issue < 1:
            return None
    elif version == 1:
        return None
    pull_request: int | None = None
    if "pull_request" in fields:
        try:
            pull_request = int(fields["pull_request"])
        except ValueError:
            return None
    head_sha = fields.get("head_sha") or None
    if head_sha is not None and (
        not head_sha or any(character.isspace() for character in head_sha)
    ):
        return None
    rounds: tuple[RelayRound, ...] = ()
    if "rounds" in fields:
        parsed_rounds = parse_relay_rounds(fields["rounds"])
        if parsed_rounds is None:
            return None
        rounds = parsed_rounds
    if (
        not source_attempt
        or not source_workflow
        or not target_workflow
        or not outcome
        or not relay_label
        or not origin_actor
        or origin_actor_id < 1
        or (pull_request is not None and pull_request < 1)
    ):
        return None
    return RelayRecord(
        source_attempt=source_attempt,
        source_workflow=source_workflow,
        target_workflow=target_workflow,
        issue=issue,
        outcome=outcome,
        relay_label=relay_label,
        origin=OriginAuthorisation(
            actor=origin_actor,
            actor_id=origin_actor_id,
            actor_type=fields.get("origin_actor_type", ""),
            actor_at=fields.get("origin_actor_at", ""),
        ),
        identity_mode=fields.get("identity_mode", ""),
        pull_request=pull_request,
        head_sha=head_sha,
        rounds=rounds,
        note="\n".join(note_lines) if note_lines is not None else None,
        version=version,
    )
