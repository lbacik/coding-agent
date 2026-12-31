"""Round Handoff publication: the versioned terminal record (§8).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §8 (an
opted-in issue Workflow publishes a pushed Hard Handoff on its Target
Issue; another Worker claims the offer under the same Agent Identity and
opens a Continuation within the limit fixed by the human-authorised
Attempt) and §15 (the terminal comment and the finalisation sequence).

The Target Issue's single terminal comment carries one versioned Round
Handoff record: the source Attempt Marker, the full work commit SHA, the
named ref to fetch the work from, the full Base Revision SHA, the note
kind, the bounded redacted note, the exact Pickup Label and the portable
authorisation and counter evidence. The comment is self-contained for
pickup from another machine; the Run Ledger row holding the comment is
the local evidence. A failed push, a missing note or an unavailable
revision leaves a diagnostic and no pickup signal.

This module is model-free: the ``hard`` note is composed from available
Execution Summaries, the ``ai-assisted`` note is the resolved Step
Artifact document, both bounded and already redacted at rest. Verification
of the remote revisions runs through caller-supplied evidence — this
module never touches the network or the git checkout itself.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

ROUND_HANDOFF_RECORD_VERSION = 1
"""The default (v1) version of the terminal record this build writes (§8).

A tracker whose ``InputPort.handoff_record_version`` is 2 (GitLab, #995)
writes the v2 record instead; intake accepts v1 and v2, strictly, and a
newer writer's record reads as absent to a reader that does not know it.
"""

ROUND_HANDOFF_RECORD_VERSION_V2 = 2
"""The GitLab Round Handoff record version (#995, §8).

The v2 payload is padded base64url of strict UTF-8 JSON, so GitLab
Quick-Action escaping on note lines cannot alter the record: no
base64url line is Quick-Action-shaped, and the note rides as an exact
JSON string (trailing newlines preserved)."""

ROUND_HANDOFF_V2_LINE_CHARS = 76
"""The fixed width of every v2 payload line but the last (#995)."""

ROUND_HANDOFF_V2_MAX_ENCODED_CHARS = 131_072
"""The bound on a v2 payload's encoded size; larger reads as absent."""

ROUND_HANDOFF_V2_MAX_DECODED_BYTES = 98_304
"""The bound on a v2 payload's decoded size; larger reads as absent."""

_ZERO_WIDTH_SPACE = "\u200b"
"""Breaks a reserved fence string in visible text without hiding it (#995)."""

ROUND_HANDOFF_NOTE_MAX_CHARS = 8_000
"""The bound on the published handoff note (§8).

Both note kinds are cut here with an explicit marker (and, for an
``ai-assisted`` note, a pointer at the Step Artifact holding the full
text), so the terminal comment stays far below GitHub's body limit and
the Continuation's opening request stays bounded.
"""

ROUND_HANDOFF_FENCE = "<!-- round-handoff-record v1"
"""The opening line of the v1 machine-readable record block (§8)."""

ROUND_HANDOFF_FENCE_V1 = ROUND_HANDOFF_FENCE
"""The v1 opening fence; an old v1-only reader finds no record in a v2 comment."""

ROUND_HANDOFF_FENCE_V2 = "<!-- round-handoff-record v2"
"""The opening line of the v2 machine-readable record block (#995, §8)."""

ROUND_HANDOFF_FENCE_CLOSE = "-->"
"""The closing line of the machine-readable record block (§8)."""

ROUND_HANDOFF_DIAGNOSTICS: tuple[str, ...] = (
    "failed-push",
    "missing-note",
    "unavailable-revision",
    "missing-authorisation",
    "missing-handoff",
)
"""The closed diagnostic reason set (§8).

``failed-push`` names a publishing step whose push never landed;
``missing-note`` names an absent handoff note; ``unavailable-revision``
names a work commit or Base Revision the remote cannot serve;
``missing-authorisation`` names absent Claim authorisation evidence;
``missing-handoff`` names a recovery that found an eligible end but no
durably prepared offer. Every diagnostic leaves ordinary labels and no
pickup signal.
"""

_SHA_RE = re.compile(r"[0-9a-f]{40}")
"""What a full published SHA looks like."""


@dataclass(frozen=True)
class RoundHandoffOffer:
    """A durably-prepared Round Handoff offer: the terminal record (§8).

    ``used`` counts the pickups the series consumed before this round
    (zero for a fresh human-authorised series); ``limit`` is the
    human-authorised limit the series keeps even when the deployed file
    later changes. ``exhausted`` marks the last permitted round: the note
    and revisions still publish, but the terminal carries the exhaustion
    reason with ordinary labels and no pickup signal. The selection actor
    fields are the portable authorisation evidence pinned at Claim.
    """

    workflow_id: str
    issue: int
    attempt: str
    work_commit: str
    ref: str
    base_revision: str
    note_kind: str
    note: str
    pickup_label: str
    used: int
    limit: int
    exhausted: bool = False
    exhaustion_reason: str = ""
    selection_actor: str = ""
    selection_actor_id: int = 0
    selection_actor_type: str = ""
    selection_actor_at: str = ""
    identity_mode: str = ""


@dataclass(frozen=True)
class HandoffDiagnostic:
    """Why an eligible round publishes no pickup signal (§8).

    ``reason`` is one of :data:`ROUND_HANDOFF_DIAGNOSTICS`; ``detail``
    names the landed revision where one exists, so the operator can tell
    work that landed without an offer from work that never landed.
    """

    reason: str
    detail: str


@dataclass(frozen=True)
class HandoffPreparation:
    """Everything preparation needs, made explicit (§8).

    ``pickup_label``/``limit`` are the enabled Workflow's resolved
    configuration (``None`` where Round Handoff stays disabled);
    ``annotation_kind``/``annotation_note`` ride the taken publishing
    Route (``None`` where the end carries no annotation); ``note_text``
    is the resolved bounded note (``None`` where no note could be built);
    ``push_landed`` reports whether a ``commit-and-push`` receipt landed
    a remote id; ``remote_verified`` reports whether the remote serves
    ``work_commit`` at ``ref`` and ``base_revision``; ``landed_revision``
    names the revision the push left behind, for diagnostics.
    """

    workflow_id: str
    issue: int
    attempt: str
    outcome: str
    pickup_label: str | None
    limit: int | None
    annotation_kind: str | None
    annotation_note: str | None
    note_text: str | None
    work_commit: str | None
    ref: str | None
    base_revision: str | None
    push_landed: bool
    remote_verified: bool
    landed_revision: str | None = None
    selection_actor: str | None = None
    selection_actor_id: int | None = None
    selection_actor_type: str | None = None
    selection_actor_at: str | None = None
    identity_mode: str | None = None
    used: int = 0


def truncate_note(text: str, pointer: str | None = None) -> tuple[str, bool]:
    """Bound a handoff note, marking the cut (§8).

    Returns the bounded text and whether it was cut. The marker names the
    bound and, where the caller knows one, the Step Artifact holding the
    full document — mirroring the publication truncation rule (OP-19).
    """
    if len(text) <= ROUND_HANDOFF_NOTE_MAX_CHARS:
        return text, False
    marker = (
        f"\n[truncated: note exceeded {ROUND_HANDOFF_NOTE_MAX_CHARS} characters"
    )
    if pointer:
        marker += f"; full text in Step Artifact {pointer}"
    marker += "]"
    return text[:ROUND_HANDOFF_NOTE_MAX_CHARS] + marker, True


def _render_commands(commands: object) -> list[str]:
    """One compact line per recorded command, generically shaped (§9.7)."""
    if not isinstance(commands, list):
        return []
    lines: list[str] = []
    for entry in commands[:50]:
        if not isinstance(entry, Mapping):
            continue
        lines.append(
            "; ".join(f"{key}={value}" for key, value in entry.items())[:500]
        )
    return lines


@dataclass(frozen=True)
class SummaryInput:
    """One available Execution Summary for the model-free note (§8, §9.7)."""

    step_id: str
    seq: int
    facts: Mapping[str, object]


def hard_handoff_note(
    summaries: Sequence[SummaryInput],
    context: Sequence[str] = (),
) -> str | None:
    """Compose the model-free ``hard`` note from Execution Summaries (§8).

    Renders the threshold crossing (or receiving-step failure) context and
    each summary's changed files, commands, evidence, limit and spend —
    already redacted at rest — then bounds the whole note. ``None`` where
    no content exists at all: an empty note is a missing note, never an
    empty offer.
    """
    lines: list[str] = [
        ("Hard Handoff: the working conversation crossed its Hard Context "
        "Threshold (or the AI-assisted note could not be produced), so the "
        "Worker ended the Step Execution with no further model request.")
    ]
    for entry in context:
        if entry:
            lines.append(entry)
    for summary in summaries:
        facts = summary.facts
        lines.append(f"## {summary.step_id} #{summary.seq}")
        changed = facts.get("changed_files")
        if isinstance(changed, list) and changed:
            names = [str(name) for name in changed[:100]]
            lines.append(f"Changed files: {', '.join(names)}")
        for command_line in _render_commands(facts.get("commands")):
            lines.append(f"- {command_line}")
        limit = facts.get("limit")
        if isinstance(limit, Mapping) and limit:
            lines.append(
                "Limit: "
                + "; ".join(f"{key}={value}" for key, value in limit.items())[:500]
            )
        failure = facts.get("provider_failure")
        if isinstance(failure, Mapping) and failure:
            lines.append(
                "Provider failure: "
                + "; ".join(f"{key}={value}" for key, value in failure.items())[:500]
            )
        evidence = facts.get("evidence")
        if isinstance(evidence, Mapping) and evidence:
            keys = sorted(str(key) for key in evidence)[:50]
            lines.append(f"Evidence: {', '.join(keys)}")
        spend = facts.get("spend")
        if isinstance(spend, Mapping) and spend:
            lines.append(
                "Spend: "
                + "; ".join(f"{key}={value}" for key, value in spend.items())[:500]
            )
    if len(lines) == 1:
        return None
    text = "\n".join(lines)
    bounded, _ = truncate_note(text)
    return bounded


def _is_full_sha(value: object) -> bool:
    """Whether ``value`` is a full lowercase commit SHA."""
    return isinstance(value, str) and _SHA_RE.fullmatch(value) is not None


@dataclass(frozen=True)
class HandoffAttempt:
    """Which Attempt ended and how: the live round's identity."""

    workflow_id: str
    issue: int
    attempt: str
    outcome: str
    ending_step: str
    step_result: str


@dataclass(frozen=True)
class HandoffAnnotation:
    """The publishing annotation and its resolved note."""

    pickup_label: str | None
    limit: int | None
    annotation_kind: str | None
    note_text: str | None


@dataclass(frozen=True)
class HandoffRevision:
    """The pushed revision and its remote verification."""

    work_commit: str | None
    ref: str | None
    base_revision: str | None
    push_landed: bool
    remote_verified: bool
    landed_revision: str | None = None


@dataclass(frozen=True)
class HandoffSelection:
    """The authorisation evidence and pickup counter."""

    selection_actor: str | None = None
    selection_actor_id: int | None = None
    selection_actor_type: str | None = None
    selection_actor_at: str | None = None
    identity_mode: str | None = None
    used: int = 0


def build_live_preparation(
    *,
    attempt: HandoffAttempt,
    annotation: HandoffAnnotation,
    revision: HandoffRevision,
    selection: HandoffSelection | None = None,
) -> HandoffPreparation | None:
    """Assemble the live round's preparation, or ``None`` off the path (§8).

    ``None`` where the round never publishes — a non-``unfinished``
    outcome, a disabled Workflow, or a taken end carrying no publishing
    annotation — so the Attempt keeps its ordinary terminal path with no
    diagnostic section. Every other ineligibility (a failed push, a missing
    note, missing authorisation, an unavailable revision) stays visible:
    it builds the preparation and :func:`decide_handoff` diagnoses it.
    """
    active_selection = selection if selection is not None else HandoffSelection()
    if attempt.outcome != "unfinished":
        return None
    if annotation.pickup_label is None or annotation.limit is None:
        return None
    if annotation.annotation_kind not in ("ai-assisted", "hard"):
        return None
    return HandoffPreparation(
        workflow_id=attempt.workflow_id,
        issue=attempt.issue,
        attempt=attempt.attempt,
        outcome=attempt.outcome,
        pickup_label=annotation.pickup_label,
        limit=annotation.limit,
        annotation_kind=annotation.annotation_kind,
        annotation_note=None,
        note_text=annotation.note_text,
        work_commit=revision.work_commit,
        ref=revision.ref,
        base_revision=revision.base_revision,
        push_landed=revision.push_landed,
        remote_verified=revision.remote_verified,
        landed_revision=revision.landed_revision,
        selection_actor=active_selection.selection_actor,
        selection_actor_id=active_selection.selection_actor_id,
        selection_actor_type=active_selection.selection_actor_type,
        selection_actor_at=active_selection.selection_actor_at,
        identity_mode=active_selection.identity_mode,
        used=active_selection.used,
    )


def decide_handoff(
    preparation: HandoffPreparation,
) -> RoundHandoffOffer | HandoffDiagnostic | None:
    """Decide the round: offer, diagnostic, or no handoff at all (§8).

    ``None`` where the round never publishes — Round Handoff disabled, the
    taken end carries no annotation, or the outcome is not ``unfinished`` —
    so the Attempt keeps its ordinary terminal path with no diagnostic
    section. A failed push, a missing note, missing authorisation or an
    unavailable revision yields a diagnostic with ordinary labels and no
    pickup signal. Otherwise the prepared offer carries the exact Pickup
    Label; an exhausted series still publishes its note and revisions with
    the exhaustion reason and ordinary labels.
    """
    if preparation.outcome != "unfinished":
        return None
    if preparation.pickup_label is None or preparation.limit is None:
        return None
    if preparation.annotation_kind not in ("ai-assisted", "hard"):
        return None
    if not preparation.push_landed:
        return HandoffDiagnostic(
            reason="failed-push",
            detail=_failed_push_detail(preparation),
        )
    if preparation.note_text is None:
        return HandoffDiagnostic(
            reason="missing-note",
            detail=(
                f"round-handoff: no {preparation.annotation_kind} note could "
                f"be built for {preparation.attempt}; no pickup is offered"
                + _landed_suffix(preparation)
            ),
        )
    if preparation.selection_actor is None or not isinstance(
        preparation.selection_actor_id, int
    ):
        return HandoffDiagnostic(
            reason="missing-authorisation",
            detail=(
                f"round-handoff: no Claim authorisation evidence for "
                f"{preparation.attempt}; no pickup is offered"
                + _landed_suffix(preparation)
            ),
        )
    if (
        not _is_full_sha(preparation.work_commit)
        or not preparation.ref
        or not _is_full_sha(preparation.base_revision)
        or not preparation.remote_verified
    ):
        return HandoffDiagnostic(
            reason="unavailable-revision",
            detail=(
                f"round-handoff: the remote cannot serve work commit "
                f"{preparation.work_commit} at ref {preparation.ref!r} or "
                f"Base Revision {preparation.base_revision}; "
                f"no pickup is offered{_landed_suffix(preparation)}"
            ),
        )
    if not preparation.workflow_id or not preparation.attempt:
        raise ValueError("round-handoff: a prepared offer needs its workflow and attempt")
    if preparation.issue < 1:
        raise ValueError("round-handoff: a prepared offer needs its target issue")
    if preparation.used < 0 or preparation.limit < 1:
        raise ValueError("round-handoff: a prepared offer needs a valid used count and limit")
    assert preparation.work_commit is not None
    assert preparation.base_revision is not None
    assert preparation.ref is not None
    assert preparation.note_text is not None
    exhausted = preparation.used >= preparation.limit
    return RoundHandoffOffer(
        workflow_id=preparation.workflow_id,
        issue=preparation.issue,
        attempt=preparation.attempt,
        work_commit=preparation.work_commit,
        ref=preparation.ref,
        base_revision=preparation.base_revision,
        note_kind=preparation.annotation_kind,
        note=preparation.note_text,
        pickup_label=preparation.pickup_label,
        used=preparation.used,
        limit=preparation.limit,
        exhausted=exhausted,
        exhaustion_reason="pickup-limit-reached" if exhausted else "",
        selection_actor=preparation.selection_actor,
        selection_actor_id=preparation.selection_actor_id,
        selection_actor_type=preparation.selection_actor_type or "",
        selection_actor_at=preparation.selection_actor_at or "",
        identity_mode=preparation.identity_mode or "",
    )


@dataclass(frozen=True)
class LiveClaim:
    """The Claim facts the live decision reads lazily (§8, §17).

    A snapshot of the Attempt pin the caller supplies through a lazy
    accessor: the Base Revision the work builds on, the five claimed-pickup
    facts where a pickup Claim carries them, and the portable selection and
    identity actor evidence. ``None`` from the accessor means no pin could
    be read — a fresh Attempt with no authorisation evidence.
    """

    base_revision: str | None = None
    pickup_source_attempt: str | None = None
    pickup_ref: str | None = None
    pickup_work_commit: str | None = None
    pickup_used: int | None = None
    pickup_limit: int | None = None
    selection_actor: str | None = None
    selection_actor_id: int | None = None
    selection_actor_type: str | None = None
    selection_actor_at: str | None = None
    identity_mode: str | None = None


def _live_claimed(claim: LiveClaim | None) -> LiveClaim | None:
    """The claimed offer's facts, or ``None`` for a fresh series (§17).

    A relayed Attempt records only its relay source, so it starts a fresh
    series at zero; only a pickup Claim carrying all five facts counts as
    a Continuation.
    """
    if claim is None:
        return None
    if (
        not claim.pickup_source_attempt
        or not claim.pickup_ref
        or not claim.pickup_work_commit
        or claim.pickup_used is None
        or claim.pickup_limit is None
    ):
        return None
    return claim


def decide_live_handoff(
    *,
    workflow_id: str,
    issue: int,
    attempt: str,
    attempt_branch: str,
    outcome: str,
    ended: bool,
    ending_step: str,
    step_result: str,
    route_end: str | None,
    annotation_kind: str | None,
    pickup_label: str | None,
    deployed_limit: int | None,
    read_claim: Callable[[], LiveClaim | None],
    resolve_note: Callable[[], str | None],
    push_evidence: Callable[[], tuple[bool, str | None]],
    read_remote: Callable[[str, str | None], tuple[str | None, str | None, bool]],
) -> RoundHandoffOffer | HandoffDiagnostic | None:
    """Decide the live round from the taken Route through the outcome (§8).

    The one live entry the Worker calls unconditionally: enablement facts
    (``pickup_label``/``deployed_limit``), taken-Route facts (``outcome``,
    ``ended``, ``ending_step``, ``step_result``, ``route_end``,
    ``annotation_kind``) and lazy Git and Run Ledger evidence. Off the
    publishing path — disabled, not ended, a non-``unfinished`` outcome, a
    missing Route, a non-publishing Route end, or an annotation kind outside
    the two publishing kinds — returns ``None`` without invoking any
    evidence accessor, so the Attempt keeps its ordinary terminal path with
    no remote ref lookup. On the publishing path resolves the note,
    computes the counter, selects the ref, interprets push and remote
    evidence, and returns either an offer (possibly exhausted) or one of
    the closed diagnostics. Recorded outcomes and diagnostic precedence are
    unchanged; only ownership moves here from the Worker.
    """
    if pickup_label is None or deployed_limit is None:
        return None
    if not (ended and outcome == "unfinished"):
        return None
    if route_end != "unfinished":
        return None
    if annotation_kind not in ("ai-assisted", "hard"):
        return None
    note_text = resolve_note()
    claim = read_claim()
    snapshot = claim if claim is not None else LiveClaim()
    base_revision = snapshot.base_revision
    claimed = _live_claimed(claim)
    if claimed is not None:
        assert claimed.pickup_used is not None
        assert claimed.pickup_limit is not None
        used = claimed.pickup_used + 1
        limit = claimed.pickup_limit
    else:
        used = 0
        limit = deployed_limit
    push_landed, landed_revision = push_evidence()
    ref = attempt_branch
    work_commit: str | None
    remote_sha: str | None
    ancestor: bool
    if claimed is not None and step_result == "no-changes":
        # A clean Continuation publishes without a push: where the remote
        # still serves the claimed offer's named ref at exactly the
        # workspace HEAD — the claimed work commit — the round reuses that
        # ref instead of the unpushed Attempt branch. Anything else falls
        # through to the Attempt branch read-back, which diagnoses the
        # round as unavailable-revision.
        assert claimed.pickup_ref is not None
        assert claimed.pickup_work_commit is not None
        work_commit, remote_sha, ancestor = read_remote(
            claimed.pickup_ref, base_revision
        )
        if (
            work_commit is not None
            and work_commit == claimed.pickup_work_commit
            and remote_sha == work_commit
            and ancestor
        ):
            ref = claimed.pickup_ref
        else:
            work_commit, remote_sha, ancestor = read_remote(
                attempt_branch, base_revision
            )
    else:
        work_commit, remote_sha, ancestor = read_remote(
            attempt_branch, base_revision
        )
    if (
        remote_sha is not None
        and work_commit is not None
        and remote_sha == work_commit
    ):
        push_landed = True
        landed_revision = landed_revision or remote_sha
    if step_result == "no-changes":
        # A clean tree publishes without a push: the remote verification
        # below is the publication, so no push receipt is required. A ref
        # the remote cannot serve still diagnoses as unavailable-revision
        # rather than failed-push.
        push_landed = True
    remote_verified = (
        work_commit is not None
        and base_revision is not None
        and remote_sha == work_commit
        and ancestor
    )
    preparation = build_live_preparation(
        attempt=HandoffAttempt(
            workflow_id=workflow_id,
            issue=issue,
            attempt=attempt,
            outcome=outcome,
            ending_step=ending_step,
            step_result=step_result,
        ),
        annotation=HandoffAnnotation(
            pickup_label=pickup_label,
            limit=limit,
            annotation_kind=annotation_kind,
            note_text=note_text,
        ),
        revision=HandoffRevision(
            work_commit=work_commit,
            ref=ref,
            base_revision=base_revision,
            push_landed=push_landed,
            remote_verified=remote_verified,
            landed_revision=landed_revision,
        ),
        selection=HandoffSelection(
            selection_actor=snapshot.selection_actor,
            selection_actor_id=snapshot.selection_actor_id,
            selection_actor_type=snapshot.selection_actor_type,
            selection_actor_at=snapshot.selection_actor_at,
            identity_mode=snapshot.identity_mode,
            used=used,
        ),
    )
    if preparation is None:
        return None
    return decide_handoff(preparation)


def _landed_suffix(preparation: HandoffPreparation) -> str:
    """Name the landed revision in a diagnostic, where one exists (§8)."""
    if preparation.landed_revision:
        return f"; landed revision {preparation.landed_revision} carries no offer"
    return ""


def _failed_push_detail(preparation: HandoffPreparation) -> str:
    """The failed-push diagnostic: the push never landed (§8)."""
    return (
        f"round-handoff: the publishing push for {preparation.attempt} "
        f"never landed{_landed_suffix(preparation)}; no pickup is offered"
    )


def escape_handoff_fences(text: str) -> str:
    """Break every reserved v1/v2 opening-fence string in ``text`` (#995).

    Applied to all non-record terminal text on the v2 path (including the
    visible note), so an embedded fake record cannot fabricate or shadow
    the real one: a zero-width space inside the fence name keeps the text
    readable while the exact fence strings no longer occur.
    """
    escaped = text.replace(
        ROUND_HANDOFF_FENCE_V1,
        f"<!-- round-handoff-record{_ZERO_WIDTH_SPACE} v1",
    )
    return escaped.replace(
        ROUND_HANDOFF_FENCE_V2,
        f"<!-- round-handoff-record{_ZERO_WIDTH_SPACE} v2",
    )


def escape_reserved_fences_outside_v2_record(body: str) -> str:
    """Escape reserved fences everywhere except the v2 record block (#995).

    The record block itself (its opening fence through the closing line)
    is untouched; text before and after it has its reserved fence strings
    broken. The record is the first fenced block that strictly parses —
    a fragment or malformed fake fence earlier in the body never poses
    as the record and never causes the real one to be escaped. A body
    with no parseable v2 block has every fence string broken.
    """
    search_from = 0
    while True:
        start = body.find(ROUND_HANDOFF_FENCE_V2, search_from)
        if start < 0:
            return escape_handoff_fences(body)
        close = body.find(f"\n{ROUND_HANDOFF_FENCE_CLOSE}", start)
        if close < 0:
            return escape_handoff_fences(body)
        close_end = close + 1 + len(ROUND_HANDOFF_FENCE_CLOSE)
        if parse_handoff_block(body[start:close_end]) is not None:
            return (
                escape_handoff_fences(body[:start])
                + body[start:close_end]
                + escape_handoff_fences(body[close_end:])
            )
        search_from = close_end


def _v2_payload(offer: RoundHandoffOffer) -> dict[str, Any]:
    """The exact v2 JSON fields: the v1 fields, optionals only when set."""
    payload: dict[str, Any] = {
        "workflow": offer.workflow_id,
        "issue": offer.issue,
        "attempt": offer.attempt,
        "work_commit": offer.work_commit,
        "ref": offer.ref,
        "base_revision": offer.base_revision,
        "note_kind": offer.note_kind,
        "pickup_label": offer.pickup_label,
        "used": offer.used,
        "limit": offer.limit,
        "exhausted": offer.exhausted,
    }
    if offer.exhaustion_reason:
        payload["exhaustion_reason"] = offer.exhaustion_reason
    payload["selection_actor"] = offer.selection_actor
    payload["selection_actor_id"] = offer.selection_actor_id
    if offer.selection_actor_type:
        payload["selection_actor_type"] = offer.selection_actor_type
    if offer.selection_actor_at:
        payload["selection_actor_at"] = offer.selection_actor_at
    if offer.identity_mode:
        payload["identity_mode"] = offer.identity_mode
    payload["note"] = offer.note
    return payload


def render_handoff_block_v2(offer: RoundHandoffOffer) -> str:
    """Render the v2 record: strict JSON under padded base64url (§8, #995).

    Fixed-width lines of the base64url alphabet never match GitLab's
    Quick-Action shape and cannot be altered by its escaping, so the
    record survives a GitLab note round trip byte-exact — including a
    note holding Quick-Action lines, ``-->``/``-- >`` lines, literal
    ``\\/`` lines, embedded fence strings and trailing newlines (the
    note is an exact JSON string, never line-normalised).
    """
    raw = json.dumps(
        _v2_payload(offer),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    lines = [
        encoded[index : index + ROUND_HANDOFF_V2_LINE_CHARS]
        for index in range(0, len(encoded), ROUND_HANDOFF_V2_LINE_CHARS)
    ]
    return (
        ROUND_HANDOFF_FENCE_V2
        + "\n"
        + "\n".join(lines)
        + "\n"
        + ROUND_HANDOFF_FENCE_CLOSE
    )


def render_handoff_block(
    offer: RoundHandoffOffer, version: int = ROUND_HANDOFF_RECORD_VERSION
) -> str:
    """Render the machine-readable terminal record block (§8).

    The single fenced block the terminal comment carries: every field the
    next Worker verifies before model work. The note rides inside the
    block so machines never parse prose; note lines that would close the
    fence early are escaped on render and restored on parse. ``version``
    is the tracker's record format (``InputPort.handoff_record_version``):
    1 renders the line-based v1 block bit-unchanged, 2 the GitLab v2
    block; anything else raises ``ValueError``.
    """
    if version == ROUND_HANDOFF_RECORD_VERSION_V2:
        return render_handoff_block_v2(offer)
    if version != ROUND_HANDOFF_RECORD_VERSION:
        raise ValueError(f"unknown Round Handoff record version: {version!r}")
    fields = [
        f"workflow: {offer.workflow_id}",
        f"issue: {offer.issue}",
        f"attempt: {offer.attempt}",
        f"work_commit: {offer.work_commit}",
        f"ref: {offer.ref}",
        f"base_revision: {offer.base_revision}",
        f"note_kind: {offer.note_kind}",
        f"pickup_label: {offer.pickup_label}",
        f"used: {offer.used}",
        f"limit: {offer.limit}",
        f"exhausted: {'true' if offer.exhausted else 'false'}",
    ]
    if offer.exhaustion_reason:
        fields.append(f"exhaustion_reason: {offer.exhaustion_reason}")
    fields.extend(
        [
            f"selection_actor: {offer.selection_actor}",
            f"selection_actor_id: {offer.selection_actor_id}",
        ]
    )
    if offer.selection_actor_type:
        fields.append(f"selection_actor_type: {offer.selection_actor_type}")
    if offer.selection_actor_at:
        fields.append(f"selection_actor_at: {offer.selection_actor_at}")
    if offer.identity_mode:
        fields.append(f"identity_mode: {offer.identity_mode}")
    fields.append("note:")
    normalized = "\n".join(offer.note.splitlines())
    escaped = "\n".join(
        "-- >" if line == ROUND_HANDOFF_FENCE_CLOSE else line
        for line in normalized.split("\n")
    )
    return (
        ROUND_HANDOFF_FENCE
        + "\n"
        + "\n".join(fields)
        + "\n"
        + escaped
        + "\n"
        + ROUND_HANDOFF_FENCE_CLOSE
    )


_V2_REQUIRED_FIELDS = frozenset(
    {
        "workflow",
        "issue",
        "attempt",
        "work_commit",
        "ref",
        "base_revision",
        "note_kind",
        "pickup_label",
        "used",
        "limit",
        "exhausted",
        "selection_actor",
        "selection_actor_id",
        "note",
    }
)
"""The fields every v2 record carries (#995)."""

_V2_OPTIONAL_FIELDS = frozenset(
    {"exhaustion_reason", "selection_actor_type", "selection_actor_at", "identity_mode"}
)
"""The v2 fields present only when set, mirroring the v1 rendering (#995)."""

_V2_ENCODED_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """One JSON object, rejecting duplicate keys outright (#995)."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key!r}")
        result[key] = value
    return result


def _parse_handoff_block_v2(body: str) -> RoundHandoffOffer | None:
    """Parse the single v2 record block, or ``None`` on any defect (§8, #995).

    Strict: exactly one block (the caller counts fences), fixed-width
    padded base64url within the size bound, strict UTF-8 JSON with no
    duplicate or unknown keys, exact types (booleans are not integers),
    every required field present and every SHA/counter in range. Any
    defect reads as absent — a malformed, truncated or altered record
    never verifies.
    """
    start = body.find(ROUND_HANDOFF_FENCE_V2)
    rest = body[start + len(ROUND_HANDOFF_FENCE_V2) :]
    if rest.startswith("\r\n"):
        rest = rest[2:]
    elif rest.startswith(("\n", "\r")):
        rest = rest[1:]
    else:
        return None
    lines = rest.splitlines()
    try:
        close_at = lines.index(ROUND_HANDOFF_FENCE_CLOSE)
    except ValueError:
        return None
    payload_lines = lines[:close_at]
    if not payload_lines:
        return None
    if any(
        len(line) != ROUND_HANDOFF_V2_LINE_CHARS for line in payload_lines[:-1]
    ) or not 1 <= len(payload_lines[-1]) <= ROUND_HANDOFF_V2_LINE_CHARS:
        return None
    encoded = "".join(payload_lines)
    if (
        len(encoded) > ROUND_HANDOFF_V2_MAX_ENCODED_CHARS
        or len(encoded) % 4 != 0
        or _V2_ENCODED_RE.fullmatch(encoded) is None
    ):
        return None
    try:
        decoded = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except (binascii.Error, ValueError):
        return None
    if len(decoded) > ROUND_HANDOFF_V2_MAX_DECODED_BYTES:
        return None
    # Canonical padded encoding only: a re-encoding must reproduce the
    # payload exactly, so non-zero pad bits never verify (#995).
    if base64.urlsafe_b64encode(decoded).decode("ascii") != encoded:
        return None
    try:
        text = decoded.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    try:
        parsed = json.loads(text, object_pairs_hook=_strict_json_object)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    keys = set(parsed)
    if not _V2_REQUIRED_FIELDS <= keys or keys - _V2_REQUIRED_FIELDS - _V2_OPTIONAL_FIELDS:
        return None
    int_fields = ("issue", "used", "limit", "selection_actor_id")
    str_fields = (
        "workflow",
        "attempt",
        "work_commit",
        "ref",
        "base_revision",
        "note_kind",
        "pickup_label",
        "selection_actor",
        "note",
        "exhaustion_reason",
        "selection_actor_type",
        "selection_actor_at",
        "identity_mode",
    )
    if any(type(parsed[name]) is not int for name in int_fields if name in parsed):
        return None
    if any(type(parsed[name]) is not str for name in str_fields if name in parsed):
        return None
    if type(parsed["exhausted"]) is not bool:
        return None
    issue: int = parsed["issue"]
    used: int = parsed["used"]
    limit: int = parsed["limit"]
    selection_actor_id: int = parsed["selection_actor_id"]
    if (
        not parsed["workflow"]
        or issue < 1
        or not parsed["attempt"]
        or not _is_full_sha(parsed["work_commit"])
        or not parsed["ref"]
        or not _is_full_sha(parsed["base_revision"])
        or parsed["note_kind"] not in ("ai-assisted", "hard")
        or not parsed["pickup_label"]
        or used < 0
        or limit < 1
        or selection_actor_id < 0
    ):
        return None
    return RoundHandoffOffer(
        workflow_id=parsed["workflow"],
        issue=issue,
        attempt=parsed["attempt"],
        work_commit=parsed["work_commit"],
        ref=parsed["ref"],
        base_revision=parsed["base_revision"],
        note_kind=parsed["note_kind"],
        note=parsed["note"],
        pickup_label=parsed["pickup_label"],
        used=used,
        limit=limit,
        exhausted=parsed["exhausted"],
        exhaustion_reason=parsed.get("exhaustion_reason", ""),
        selection_actor=parsed["selection_actor"],
        selection_actor_id=selection_actor_id,
        selection_actor_type=parsed.get("selection_actor_type", ""),
        selection_actor_at=parsed.get("selection_actor_at", ""),
        identity_mode=parsed.get("identity_mode", ""),
    )


def parse_handoff_block(body: str) -> RoundHandoffOffer | None:
    """Parse the terminal record block, or ``None`` where absent (§8).

    A v2 body parses strictly through the v2 codec: exactly one v2
    block, and any v1 fence alongside a parseable v2 block reads as
    absent. A v1 body keeps the v1 reader's behaviour bit-unchanged,
    including a note that merely quotes a v2 fence string: the v1
    writer never escaped its notes, so a quoted fragment that does not
    itself parse as a v2 block is note content, not a second record.
    """
    v2_count = body.count(ROUND_HANDOFF_FENCE_V2)
    if v2_count:
        if body.count(ROUND_HANDOFF_FENCE_V1):
            search_from = 0
            while True:
                at = body.find(ROUND_HANDOFF_FENCE_V2, search_from)
                if at < 0:
                    break
                if _parse_handoff_block_v2(body[at:]) is not None:
                    return None
                search_from = at + len(ROUND_HANDOFF_FENCE_V2)
            return _parse_handoff_block_v1(body)
        if v2_count != 1:
            return None
        return _parse_handoff_block_v2(body)
    return _parse_handoff_block_v1(body)


def _parse_handoff_block_v1(body: str) -> RoundHandoffOffer | None:
    """Parse the v1 terminal record block, or ``None`` where absent (§8).

    Strict: the fence, every required field and every SHA must be exactly
    right, or the block reads as absent and the round stays ineligible —
    a forged or truncated record never verifies. Unknown fields are
    ignored so an older reader skips what a newer writer adds; the
    version line itself must match exactly.
    """
    start = body.find(ROUND_HANDOFF_FENCE)
    if start < 0:
        return None
    rest = body[start + len(ROUND_HANDOFF_FENCE):]
    if not rest.startswith("\n"):
        return None
    lines = rest[1:].splitlines()
    try:
        close_at = lines.index(ROUND_HANDOFF_FENCE_CLOSE)
    except ValueError:
        return None
    lines = lines[:close_at]
    fields: dict[str, str] = {}
    note_lines: list[str] | None = None
    for line in lines:
        if note_lines is not None:
            note_lines.append(
                ROUND_HANDOFF_FENCE_CLOSE if line == "-- >" else line
            )
            continue
        if line == "note:":
            note_lines = []
            continue
        key, separator, value = line.partition(": ")
        if not separator or not key or " " in key or key in fields:
            return None
        fields[key] = value
    if note_lines is None:
        return None
    try:
        issue = int(fields["issue"])
        used = int(fields["used"])
        limit = int(fields["limit"])
        selection_actor_id = int(fields.get("selection_actor_id", "0"))
    except (KeyError, ValueError):
        return None
    try:
        workflow_id = fields["workflow"]
        attempt = fields["attempt"]
        work_commit = fields["work_commit"]
        ref = fields["ref"]
        base_revision = fields["base_revision"]
        note_kind = fields["note_kind"]
        pickup_label = fields["pickup_label"]
        exhausted_raw = fields["exhausted"]
    except KeyError:
        return None
    if (
        not workflow_id
        or issue < 1
        or not attempt
        or not _is_full_sha(work_commit)
        or not ref
        or not _is_full_sha(base_revision)
        or note_kind not in ("ai-assisted", "hard")
        or not pickup_label
        or used < 0
        or limit < 1
        or exhausted_raw not in ("true", "false")
    ):
        return None
    note = "\n".join(note_lines)
    return RoundHandoffOffer(
        workflow_id=workflow_id,
        issue=issue,
        attempt=attempt,
        work_commit=work_commit,
        ref=ref,
        base_revision=base_revision,
        note_kind=note_kind,
        note=note,
        pickup_label=pickup_label,
        used=used,
        limit=limit,
        exhausted=exhausted_raw == "true",
        exhaustion_reason=fields.get("exhaustion_reason", ""),
        selection_actor=fields.get("selection_actor", ""),
        selection_actor_id=selection_actor_id,
        selection_actor_type=fields.get("selection_actor_type", ""),
        selection_actor_at=fields.get("selection_actor_at", ""),
        identity_mode=fields.get("identity_mode", ""),
    )


def render_handoff_section(
    offer: RoundHandoffOffer, version: int = ROUND_HANDOFF_RECORD_VERSION
) -> str:
    """Render the operator-visible section plus the machine record (§8).

    The visible lines name the round, the revisions, the note kind and
    the pickup count; the fenced block below carries the exact verified
    fields the next Worker parses. An exhausted round says so plainly:
    the note and revisions publish, but no pickup is offered. On the v2
    path (``version=2``) the visible text has its reserved fence strings
    escaped so an embedded fake record cannot shadow the real one; the
    machine note itself rides exact inside the v2 payload.
    """
    if offer.exhausted:
        status = (
            f"Round Handoff: {offer.attempt} publishes its final round "
            f"({offer.used}/{offer.limit}, {offer.exhaustion_reason}); "
            "automatic pickup is exhausted"
        )
    else:
        status = (
            f"Round Handoff: {offer.attempt} offers pickup under "
            f"{offer.pickup_label} ({offer.used}/{offer.limit})"
        )
    visible = "\n".join(
        [
            status,
            f"Work commit: {offer.work_commit} (ref {offer.ref})",
            f"Base Revision: {offer.base_revision}",
            f"Note ({offer.note_kind}, {len(offer.note)} chars):",
            offer.note,
        ]
    )
    if version == ROUND_HANDOFF_RECORD_VERSION_V2:
        visible = escape_handoff_fences(visible)
    return visible + "\n" + render_handoff_block(offer, version)


def render_diagnostic_section(diagnostic: HandoffDiagnostic) -> str:
    """Render the operator-visible diagnostic for a round with no offer (§8)."""
    return f"Round Handoff: no pickup ({diagnostic.reason}): {diagnostic.detail}"
