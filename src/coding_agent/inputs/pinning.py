"""Pinned input state: Fingerprint, Base Revision and Input Head (§7.1, §7.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §7.1 (an
issue input pins the Fingerprint — the digest of the title and body taken
from the Claim read-back, the same content the model sees — and the Base
Revision, the base-branch tip at Claim; the workspace is checked out
exactly at it) and §7.2 (a pull-request input pins the title/body digest,
the head SHA, the base branch name and the base-branch tip; the Base
Revision is the merge base of the pinned head and that tip; the Input Head
is the pinned head, which the Attempt reviews or changes; the Attempt's
own compare-and-swap push advances the Input Head and is not Drift).

Row ids: INP-1, INP-2, INP-14, INP-15.

The merge base itself is computed by the caller through git: this module
takes it as an argument and records it, so the pinning stays pure.
"""

from __future__ import annotations

from dataclasses import dataclass

from coding_agent.inputs.authorisation import IdentityMode
from coding_agent.inputs.port import InputType, TrackedInput
from coding_agent.ledger.store import AttemptPin
from coding_agent.runtime.fingerprint import compute_fingerprint


@dataclass(frozen=True)
class PinnedInput:
    """The input state pinned at Claim, from the Claim read-back (§7).

    The Fingerprint is the read-back's title and body digest (INP-14: a
    body change between listing and read-back is caught because the pin
    comes from the read-back, never the listing). For a pull-request input
    ``input_head`` is the pinned head, ``base_branch`` its base branch
    name, and ``base_revision`` the merge base of the two. New commits on
    the base branch are not Drift; they are only disclosed (INP-18).
    """

    workflow_id: str
    input_type: InputType
    input_number: int
    title: str
    body: str
    fingerprint: str
    base_revision: str
    base_tip: str | None = None
    input_head: str | None = None
    head_branch: str | None = None
    base_branch: str | None = None
    selection_actor: str | None = None
    selection_actor_id: int | None = None
    selection_actor_type: str | None = None
    selection_actor_at: str | None = None
    identity_mode: IdentityMode | None = None
    relay_source_attempt: str | None = None
    relay_rounds: str | None = None
    """The bounded-edge round counters the claimed Relay record carries (§22)."""
    pickup_source_attempt: str | None = None
    """The source Attempt of the pickup Claim this Continuation consumed, if any (§17).

    ``None`` for ordinary selection and relayed Claims. For a pickup Claim it
    names the offered source Attempt, so the round decision can reuse the
    claimed offer's named ref and carry its counter forward.
    """
    pickup_ref: str | None = None
    """The named remote ref the claimed offer serves its work commit at (§17)."""
    pickup_work_commit: str | None = None
    """The work commit the claimed offer publishes (§17)."""
    pickup_used: int | None = None
    """The pickups the claimed offer's series consumed before its round (§17)."""
    pickup_limit: int | None = None
    """The human-authorised limit the claimed offer's series keeps (§17)."""
    ci_status_result: str | None = None
    """The CI Status result the ``ci-status`` filter judged (ADR 0040, §5.3)."""
    ci_status_sha: str | None = None
    """The Input Head SHA the ``ci-status`` filter judged (ADR 0040, §5.3)."""
    resume_source_attempt: str | None = None
    """The source Attempt of the Resume Offer this CI Resume consumed, if any (§23)."""
    resume_head_sha: str | None = None
    """The published Input Head SHA the claimed Resume Offer records (§23)."""
    resume_used: int | None = None
    """The resumes the claimed offer's series consumed including this Claim (§23)."""
    resume_limit: int | None = None
    """The human-authorised limit the claimed offer's series keeps (§23)."""
    resume_reason: str | None = None
    """Why this CI Resume was claimed: ``base-conflict`` or ``ci-settled`` (ADR 0043, §23)."""
    relay_note: str | None = None
    """The note the claimed Relay record carries, pinned at Claim (§22).

    ``None`` for a Selection, a CI Resume, and a Relay without a note;
    editing the sender's comment afterwards never reaches this pin."""
    relay_source_issue: int | None = None
    """The source issue the claimed Relay record names, pinned at Claim (§22).

    Set only where a Relay Claim takes a pull request: the record's
    ``issue``, so a chain keeps its origin issue even where every Workflow
    holds its own ledger and the pin chain cannot reach the first hop.
    ``None`` for a Selection, a CI Resume, an issue Relay, and a Relay
    whose record names no issue."""


def pin_from_readback(
    readback: TrackedInput,
    *,
    workflow_id: str,
    base_tip: str,
    merge_base: str | None = None,
    selection_actor: str | None = None,
    selection_actor_id: int | None = None,
    selection_actor_type: str | None = None,
    selection_actor_at: str | None = None,
    identity_mode: IdentityMode | None = None,
) -> PinnedInput:
    """Pin the Claim read-back (§7.1, §7.2).

    ``base_tip`` is the base-branch tip at Claim. For a pull-request
    input the caller also passes the merge base of the pinned head and
    that tip as ``merge_base`` — computed through git, recorded here.
    """
    fingerprint = compute_fingerprint(readback.title, readback.body)
    if readback.input_type == "pull-request":
        if merge_base is None:
            raise ValueError("a pull-request pin needs its merge base")
        if readback.head_sha is None:
            raise ValueError("a pull-request read-back needs its head SHA")
        return PinnedInput(
            workflow_id=workflow_id,
            input_type=readback.input_type,
            input_number=readback.number,
            title=readback.title,
            body=readback.body,
            fingerprint=fingerprint,
            base_revision=merge_base,
            base_tip=base_tip,
            input_head=readback.head_sha,
            head_branch=readback.head_branch,
            base_branch=readback.base_branch,
            selection_actor=selection_actor,
            selection_actor_id=selection_actor_id,
            selection_actor_type=selection_actor_type,
            selection_actor_at=selection_actor_at,
            identity_mode=identity_mode,
        )
    return PinnedInput(
        workflow_id=workflow_id,
        input_type=readback.input_type,
        input_number=readback.number,
        title=readback.title,
        body=readback.body,
        fingerprint=fingerprint,
        base_revision=base_tip,
        base_tip=base_tip,
        selection_actor=selection_actor,
        selection_actor_id=selection_actor_id,
        selection_actor_type=selection_actor_type,
        selection_actor_at=selection_actor_at,
        identity_mode=identity_mode,
    )


def attempt_pin_from_pin(pin: PinnedInput, attempt: str) -> AttemptPin:
    """Record a Claim pin as its ledger row: the single pin conversion (§7).

    The one field-by-field ``PinnedInput`` → ``AttemptPin`` copy both Claim
    lanes share. The worker recovery reverse conversion
    (``worker/run.py`` ``_pin_to_input``) copies the same fields back.
    """
    return AttemptPin(
        attempt_id=attempt,
        workflow_id=pin.workflow_id,
        input_type=pin.input_type,
        input_number=pin.input_number,
        title=pin.title,
        body=pin.body,
        fingerprint=pin.fingerprint,
        base_revision=pin.base_revision,
        base_tip=pin.base_tip,
        input_head=pin.input_head,
        head_branch=pin.head_branch,
        base_branch=pin.base_branch,
        selection_actor=pin.selection_actor,
        selection_actor_id=pin.selection_actor_id,
        selection_actor_type=pin.selection_actor_type,
        selection_actor_at=pin.selection_actor_at,
        identity_mode=pin.identity_mode,
        relay_source_attempt=pin.relay_source_attempt,
        relay_rounds=pin.relay_rounds,
        relay_note=pin.relay_note,
        relay_source_issue=pin.relay_source_issue,
        pickup_source_attempt=pin.pickup_source_attempt,
        pickup_ref=pin.pickup_ref,
        pickup_work_commit=pin.pickup_work_commit,
        pickup_used=pin.pickup_used,
        pickup_limit=pin.pickup_limit,
        ci_status_result=pin.ci_status_result,
        ci_status_sha=pin.ci_status_sha,
        resume_source_attempt=pin.resume_source_attempt,
        resume_head_sha=pin.resume_head_sha,
        resume_used=pin.resume_used,
        resume_limit=pin.resume_limit,
        resume_reason=pin.resume_reason,
    )
