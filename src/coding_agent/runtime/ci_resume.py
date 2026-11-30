"""CI Resume: the versioned terminal record a pull-request Attempt offers (§23).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §23 (a
pull-request Attempt that ends ``unfinished`` directly from a
``read-ci-status`` ``pending``/``none`` read on the Input Head its series
published offers a Resume Offer; the terminal comment carries one
``ci-resume-record v1`` record and the Resume Label replaces the
configured ``unfinished`` end labels) and §15 (the terminal comment).

The offer carries the source Attempt, the Workflow, the pull request,
the published Input Head SHA, the Resume Label, the originating human
authorisation (carried unchanged) and the series counter
(``used/limit``). The receiving Worker trusts it only after the checks in
:mod:`coding_agent.inputs.resume`. A CI Resume never creates an
authorisation, it only carries one.

Model-free and network-free, like :mod:`coding_agent.runtime.relay`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

ResumeReason = Literal["resume-replaced", "resume-undeclared", "resume-exhausted"]
"""CI Resume-lane ineligibility reasons (§23)."""

CI_RESUME_RECORD_VERSION = 1
"""The version of the Resume Offer record this build writes and reads (§23).

A newer writer's record reads as absent, never as a guess.
"""

CI_RESUME_FENCE = "<!-- ci-resume-record v1"
"""The opening line of the machine-readable record block (§23)."""

CI_RESUME_FENCE_CLOSE = "-->"
"""The closing line of the machine-readable record block (§23)."""

CI_RESUME_REASONS: tuple[ResumeReason, ...] = (
    "resume-replaced",
    "resume-undeclared",
    "resume-exhausted",
)
"""CI Resume-lane ineligibility reasons (§23)."""

CI_RESUME_MISSING_AUTHORISATION = "missing-authorisation"
"""The reason an Attempt records no Resume Offer: it pinned no human authorisation (§23)."""

CI_RESUME_EXHAUSTED = "resume-exhausted"
"""The reason an exhausted series makes no offer (§23)."""


@dataclass(frozen=True)
class ResumeOriginAuthorisation:
    """The originating human authorisation a CI Resume carries (§23).

    ``actor``/``actor_id`` are required (the Selection Label author of the
    series' first Claim); ``actor_type``/``actor_at`` ride only where pinned.
    """

    actor: str
    actor_id: int
    actor_type: str = ""
    actor_at: str = ""


@dataclass(frozen=True)
class CiResumeRecord:
    """One parsed Resume Offer record (§23)."""

    source_attempt: str
    workflow: str
    pull_request: int
    head_sha: str
    resume_label: str
    origin: ResumeOriginAuthorisation
    used: int
    limit: int
    identity_mode: str = ""


@dataclass(frozen=True)
class ResumeDiagnostic:
    """A terminal-comment diagnostic where no offer is made (§23)."""

    reason: str
    detail: str


@dataclass(frozen=True)
class LiveResumeClaim:
    """The pinned Claim facts a live Resume decision reads (§23).

    ``resume_head_sha``/``resume_used``/``resume_limit`` carry the claimed
    offer's recorded head and counter where this Attempt is itself a CI
    Resume; ``None`` on a fresh human-authorised Attempt. ``None`` from
    the accessor means no pin could be read.
    """

    selection_actor: str | None = None
    selection_actor_id: int | None = None
    selection_actor_type: str | None = None
    selection_actor_at: str | None = None
    identity_mode: str | None = None
    resume_head_sha: str | None = None
    resume_used: int | None = None
    resume_limit: int | None = None


def _is_full_sha(value: object) -> bool:
    """Whether ``value`` is a full 40-hex-char SHA (§23)."""
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(c in "0123456789abcdef" for c in value)
    )


def decide_live_ci_resume(
    *,
    workflow_id: str,
    pull_request: int,
    attempt: str,
    outcome: str,
    ended: bool,
    ending_step: str,
    step_result: str,
    route_end: str | None,
    step_operation: str | None,
    resume_label: str | None,
    deployed_limit: int | None,
    read_claim: Callable[[], LiveResumeClaim | None],
    push_evidence: Callable[[], tuple[bool, str | None]],
) -> CiResumeRecord | ResumeDiagnostic | None:
    """Decide the live Resume Offer from the taken Route through the outcome (§23).

    The one live entry the Worker calls unconditionally: enablement facts
    (``resume_label``/``deployed_limit``), taken-Route facts
    (``outcome``, ``ended``, ``ending_step``, ``step_result``,
    ``route_end``, ``step_operation``) and lazy Git and Run Ledger
    evidence. Off the publishing path — disabled, not ended, a
    non-``unfinished`` outcome, a missing Route, a non-``unfinished`` Route
    end, a step whose operation is not ``read-ci-status``, or a result
    outside ``pending``/``none`` — returns ``None`` without invoking any
    evidence accessor, so the Attempt keeps its ordinary terminal path.
    On the publishing path resolves the published Input Head (the
    Attempt's own push, or, in a CI Resume, the claimed offer's recorded
    head), computes the series counter, and returns either an offer or one
    of the closed diagnostics. ``None`` where the series published
    nothing, so ADR 0040 behaviour applies and the Selection Label is
    consumed.
    """
    if resume_label is None or deployed_limit is None:
        return None
    if not (ended and outcome == "unfinished"):
        return None
    if route_end != "unfinished":
        return None
    if step_operation != "read-ci-status":
        return None
    if step_result not in ("pending", "none"):
        return None
    claim = read_claim()
    snapshot = claim if claim is not None else LiveResumeClaim()
    if (
        snapshot.resume_used is not None
        and snapshot.resume_limit is not None
        and snapshot.resume_head_sha is not None
    ):
        used = snapshot.resume_used
        limit = snapshot.resume_limit
        claimed_head = snapshot.resume_head_sha
    else:
        used = 0
        limit = deployed_limit
        claimed_head = None
    push_landed, landed_revision = push_evidence()
    head_sha: str | None = None
    if push_landed and _is_full_sha(landed_revision):
        assert isinstance(landed_revision, str)
        head_sha = landed_revision
    elif claimed_head is not None and _is_full_sha(claimed_head):
        head_sha = claimed_head
    if head_sha is None:
        return None
    if used >= limit:
        return ResumeDiagnostic(
            reason="resume-exhausted",
            detail=(
                f"CI Resume: the series of {attempt} is exhausted "
                f"({used}/{limit}); no Resume Offer is made"
            ),
        )
    if not snapshot.selection_actor or not isinstance(
        snapshot.selection_actor_id, int
    ):
        return ResumeDiagnostic(
            reason=CI_RESUME_MISSING_AUTHORISATION,
            detail=(
                f"CI Resume: {attempt} pinned no human authorisation to "
                "carry; no Resume Offer is made"
            ),
        )
    assert isinstance(snapshot.selection_actor_id, int)
    return CiResumeRecord(
        source_attempt=attempt,
        workflow=workflow_id,
        pull_request=pull_request,
        head_sha=head_sha,
        resume_label=resume_label,
        origin=ResumeOriginAuthorisation(
            actor=snapshot.selection_actor,
            actor_id=snapshot.selection_actor_id,
            actor_type=snapshot.selection_actor_type or "",
            actor_at=snapshot.selection_actor_at or "",
        ),
        used=used,
        limit=limit,
        identity_mode=snapshot.identity_mode or "",
    )


def render_ci_resume_block(record: CiResumeRecord) -> str:
    """Render the machine-readable record block (§23)."""
    fields = [
        f"source_attempt: {record.source_attempt}",
        f"workflow: {record.workflow}",
        f"pull_request: {record.pull_request}",
        f"head_sha: {record.head_sha}",
        f"resume_label: {record.resume_label}",
        f"origin_actor: {record.origin.actor}",
        f"origin_actor_id: {record.origin.actor_id}",
        f"used: {record.used}",
        f"limit: {record.limit}",
    ]
    if record.origin.actor_type:
        fields.append(f"origin_actor_type: {record.origin.actor_type}")
    if record.origin.actor_at:
        fields.append(f"origin_actor_at: {record.origin.actor_at}")
    if record.identity_mode:
        fields.append(f"identity_mode: {record.identity_mode}")
    return CI_RESUME_FENCE + "\n" + "\n".join(fields) + "\n" + CI_RESUME_FENCE_CLOSE


def render_ci_resume_section(record: CiResumeRecord) -> str:
    """Render the operator-visible section plus the machine record (§23)."""
    return "\n".join(
        [
            (
                f"CI Resume: {record.source_attempt} offers "
                f"#{record.pull_request}@{record.head_sha[:7]} under "
                f"{record.resume_label} ({record.used}/{record.limit})"
            ),
            (
                f"Originating authorisation: {record.origin.actor} "
                f"(id {record.origin.actor_id})"
                + (f" at {record.origin.actor_at}" if record.origin.actor_at else "")
            ),
            render_ci_resume_block(record),
        ]
    )


def render_resume_diagnostic(reason: str, detail: str) -> str:
    """Render the operator-visible diagnostic where no offer is made (§23)."""
    return f"CI Resume: {reason}: {detail}"


def parse_ci_resume_block(comment_body: str) -> CiResumeRecord | None:
    """Parse the machine-readable record block (§23).

    The newest-versioned fence only: an absent, malformed, forged or
    newer-version block reads as absent, never as a guess.
    """
    start = comment_body.find(CI_RESUME_FENCE)
    if start < 0:
        return None
    rest = comment_body[start + len(CI_RESUME_FENCE):]
    if not rest.startswith("\n"):
        return None
    lines = rest[1:].splitlines()
    try:
        close_at = lines.index(CI_RESUME_FENCE_CLOSE)
    except ValueError:
        return None
    fields: dict[str, str] = {}
    for line in lines[:close_at]:
        key, separator, value = line.partition(": ")
        if not separator or not key or " " in key or key in fields:
            return None
        fields[key] = value
    try:
        pull_request = int(fields["pull_request"])
        origin_actor_id = int(fields["origin_actor_id"])
        used = int(fields["used"])
        limit = int(fields["limit"])
        source_attempt = fields["source_attempt"]
        workflow = fields["workflow"]
        head_sha = fields["head_sha"]
        resume_label = fields["resume_label"]
        origin_actor = fields["origin_actor"]
    except (KeyError, ValueError):
        return None
    if (
        not source_attempt
        or not workflow
        or pull_request < 1
        or len(head_sha) != 40
        or not all(c in "0123456789abcdef" for c in head_sha)
        or not resume_label
        or not origin_actor
        or origin_actor_id < 1
        or used < 0
        or limit < 1
        or used > limit
    ):
        return None
    return CiResumeRecord(
        source_attempt=source_attempt,
        workflow=workflow,
        pull_request=pull_request,
        head_sha=head_sha,
        resume_label=resume_label,
        origin=ResumeOriginAuthorisation(
            actor=origin_actor,
            actor_id=origin_actor_id,
            actor_type=fields.get("origin_actor_type", ""),
            actor_at=fields.get("origin_actor_at", ""),
        ),
        used=used,
        limit=limit,
        identity_mode=fields.get("identity_mode", ""),
    )
