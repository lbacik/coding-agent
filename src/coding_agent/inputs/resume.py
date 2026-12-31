"""CI Resume intake: claim a settled offer ahead of the Selection Label (§23).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §23 (a
pull-request Attempt that ended ``unfinished`` on a ``pending``/``none``
``read-ci-status`` read offers a Resume Offer; another Worker claims it
once CI on the published head settles to ``red``/``green`` or the pull
request has a Base Conflict, ADR 0043) and §5.2/§6
(the lane order and the Claim sequence).

The lane order for a pull-request Worker with ``ci-resume`` is Resume
Label, then Selection Label. A pull request carrying the Resume Label is
claimed as a CI Resume only when the offer record is trusted: authored by
the Agent Identity's numeric id, carrying the canonical terminal marker of
its exact source Attempt, naming this Workflow, this pull request, the
published head SHA and this Resume Label, being the **newest terminal
comment of any Workflow** on the pull request, and declared by the
receiver's own pinned Effective Configuration. Eligibility additionally
needs the Input Head to equal the recorded SHA and (CI on that head to be
``red`` or ``green`` or the pull request to have a Base Conflict)
(code-owned, never YAML). A human cannot forge it.

The §5.1 ``labeled``-event actor test does not apply to this lane. The
record's originating human authorisation is pinned unchanged as the
resumed Attempt's selection actor.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from coding_agent.inputs.authorisation import IdentityMode
from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    ReleasedClaim,
    in_force_claim_comments,
    lane_readback_failure,
    terminal_marker_for,
)
from coding_agent.inputs.claim import (
    execute_claim as execute_claim,  # noqa: PLC0414 -- re-exported; tests assert resume.execute_claim is claim.execute_claim
)
from coding_agent.inputs.claim import (
    priority_issue_and_request as priority_issue_and_request,  # noqa: PLC0414 -- re-exported
)
from coding_agent.inputs.lane import LaneConfig
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.pinning import PinnedInput
from coding_agent.inputs.port import (
    CodeHostPort,
    InputComment,
    InputPort,
    IssueTrackerPort,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.ledger.protocols import AttemptLookup, ClaimLedger
from coding_agent.operator.commands import CommandRecord
from coding_agent.runtime.ci_resume import CiResumeRecord, parse_ci_resume_block
from coding_agent.workflow.effective import effective_ci_resume

ResumeExclusionReason = Literal[
    "closed",
    "resume-label",
    "resume-replaced",
    "resume-undeclared",
    "resume-exhausted",
    "resume-not-settled",
    "ci-status-unavailable",
    "base-conflict-unavailable",
    "assigned",
    "blocker",
    "claim",
    "fork",
    "require-all",
    "require-any",
    "exclude",
    "draft",
]
"""CI Resume-lane ineligibility reasons (§23)."""

ResumeDiagnostic = Callable[[int, str], None]
"""Report an invalid Resume signal with no Claim and no write (§23)."""


@dataclass(frozen=True)
class ResumeConfig(LaneConfig):
    """The CI Resume intake parameters (§23)."""

    resume_label: str
    entry: str
    limit: int

    def __init__(
        self,
        workflow_id: str,
        resume_label: str,
        entry: str,
        limit: int,
        agent_login: str = "",
        agent_id: int | None = None,
        base_branch: str = "main",
        effective_configuration: Mapping[str, object] | None = None,
        prompt_texts: Mapping[str, str] | None = None,
        activation_deliveries: Mapping[str, str] | None = None,
        activation_components: Mapping[str, Mapping[str, bytes]] | None = None,
        profile_text: str | None = None,
    ) -> None:
        object.__setattr__(self, "workflow_id", workflow_id)
        object.__setattr__(self, "resume_label", resume_label)
        object.__setattr__(self, "entry", entry)
        object.__setattr__(self, "limit", limit)
        object.__setattr__(self, "agent_login", agent_login)
        object.__setattr__(self, "agent_id", agent_id)
        object.__setattr__(self, "base_branch", base_branch)
        object.__setattr__(
            self,
            "effective_configuration",
            {} if effective_configuration is None else effective_configuration,
        )
        object.__setattr__(
            self, "prompt_texts", {} if prompt_texts is None else prompt_texts
        )
        object.__setattr__(
            self,
            "activation_deliveries",
            {} if activation_deliveries is None else activation_deliveries,
        )
        object.__setattr__(
            self,
            "activation_components",
            {} if activation_components is None else activation_components,
        )
        object.__setattr__(self, "profile_text", profile_text)


def _valid_resume_config(config: ResumeConfig) -> bool:
    return (
        isinstance(config.workflow_id, str)
        and bool(config.workflow_id)
        and isinstance(config.resume_label, str)
        and bool(config.resume_label)
        and isinstance(config.entry, str)
        and bool(config.entry)
        and isinstance(config.limit, int)
        and not isinstance(config.limit, bool)
        and config.limit >= 1
    )


def newest_terminal_resume(
    comments: Sequence[InputComment],
    *,
    agent_id: int | None,
    workflow_id: str,
    resume_label: str,
    pull_number: int,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> tuple[CiResumeRecord, InputComment] | None:
    """The newest trusted terminal comment's Resume record (§23)."""
    if agent_id is None:
        return None
    if format_marker is None:
        format_marker = format_attempt_marker
    from coding_agent.inputs.numbering import parse_attempt_marker

    best_id: int | None = None
    best: tuple[CiResumeRecord | None, InputComment] | None = None
    for comment in comments:
        if comment.author_id != agent_id:
            continue
        parsed = parse_attempt_marker(comment.body)
        if parsed is None:
            continue
        raw_attempt = str(parsed)
        if format_marker(terminal_marker_for(raw_attempt)) not in comment.body:
            continue
        if parsed.input_number != pull_number:
            continue
        record = parse_ci_resume_block(comment.body)
        if record is not None and (
            record.source_attempt != raw_attempt
            or record.workflow != workflow_id
            or record.workflow != parsed.workflow
            or record.resume_label != resume_label
            or record.pull_request != pull_number
        ):
            record = None
        if best_id is None or comment.comment_id > best_id:
            best_id = comment.comment_id
            best = (record, comment)
    if best is None or best[0] is None:
        return None
    return (best[0], best[1])


def resume_exclusion_reason(
    candidate: TrackedInput,
    *,
    record: CiResumeRecord | None,
    declared: bool,
    resume_label: str,
    blocker_open: bool,
    claim_in_force: bool,
    ci_result: str | None = None,
    ci_unavailable: bool = False,
    base_conflict: bool = False,
    base_unavailable: bool = False,
    require_all: Sequence[str] = (),
    require_any: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> ResumeExclusionReason | None:
    """The reason ``candidate`` is ineligible for a CI Resume, or ``None`` (§23, ADR 0043)."""
    if not candidate.is_open:
        return "closed"
    if resume_label not in candidate.labels:
        return "resume-label"
    if record is None:
        return "resume-replaced"
    if not declared:
        return "resume-undeclared"
    if record.used >= record.limit:
        return "resume-exhausted"
    if candidate.assignees:
        return "assigned"
    if blocker_open:
        return "blocker"
    if claim_in_force:
        return "claim"
    if candidate.head_sha != record.head_sha:
        return "resume-replaced"
    if ci_unavailable:
        return "ci-status-unavailable"
    if base_unavailable:
        return "base-conflict-unavailable"
    settled = ci_result is not None and ci_result in ("red", "green")
    if not settled and not base_conflict:
        return "resume-not-settled"
    labels = set(candidate.labels)
    if any(required not in labels for required in require_all):
        return "require-all"
    if require_any and not any(required in labels for required in require_any):
        return "require-any"
    if any(excluded in labels for excluded in exclude):
        return "exclude"
    return None


def _declared(resume: ResumeConfig, record: CiResumeRecord | None) -> bool:
    if record is None:
        return False
    policy = effective_ci_resume(resume.effective_configuration)
    return policy is not None


def _resume_ci_result(
    code_host: CodeHostPort,
    head_sha: str | None,
    exclude: Sequence[str],
) -> tuple[str | None, bool]:
    """The CI Status of ``head_sha`` for the Resume lane (§23).

    Returns ``(result, unavailable)``: ``unavailable`` where the read
    failed (fail-closed, excluded for this poll); otherwise the result,
    which must be ``red``/``green`` to be eligible.
    """
    if not head_sha:
        return None, False
    try:
        from coding_agent.runtime.ci_status import read_ci_result

        result, _ = read_ci_result(
            host=code_host, head_sha=head_sha, exclude=tuple(exclude)
        )
        return result, False
    except Exception:
        return None, True


def _resume_base_conflict(
    code_host: CodeHostPort,
    number: int,
    head_sha: str | None,
) -> tuple[bool, bool]:
    """The Base Conflict for the Resume lane (ADR 0043, §23).

    Returns ``(conflicting, unavailable)``: ``conflicting`` only where the
    host reports ``mergeable_state == "dirty"``; ``unknown`` counts as no
    conflict; a failed read or a judged head that differs from ``head_sha``
    is ``unavailable`` (fail-closed, excluded for this poll).
    """
    if not head_sha:
        return False, False
    try:
        from coding_agent.runtime.base_conflict import read_base_conflict_result

        conflicting, unavailable, _, _ = read_base_conflict_result(
            host=code_host, number=number, expected_head=head_sha
        )
        if unavailable:
            return False, True
        return bool(conflicting), False
    except Exception:
        return False, True


def _resume_claim_reason(
    code_host: CodeHostPort,
    claim_config: ClaimConfig,
    readback: TrackedInput,
) -> str | None:
    """Why this CI Resume is claimed: ``base-conflict`` or ``ci-settled`` (§23, ADR 0043).

    Read fresh at Claim: a Base Conflict wins where both hold; ``None``
    where neither holds yet (the guard already refused that read-back).
    """
    ci_result, _ = _resume_ci_result(
        code_host, readback.head_sha, tuple(claim_config.ci_exclude)
    )
    conflicting, _ = _resume_base_conflict(
        code_host, readback.number, readback.head_sha
    )
    if conflicting:
        return "base-conflict"
    if ci_result in ("red", "green"):
        return "ci-settled"
    return None


def _resume_guard_reason(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    claim_config: ClaimConfig,
    resume: ResumeConfig,
    readback: TrackedInput,
    record: CiResumeRecord | None,
    *,
    agent_id: int | None,
    exclude_comment_id: int | None = None,
    open_pull_requests: Sequence[TrackedInput] | None = None,
) -> str | None:
    """The Resume-lane guard reason for ``readback``, read fresh (§23, ADR 0043).

    ``exclude_comment_id`` is not ``None`` only at the Claim read-back
    (``lane_readback_failure`` passes the Worker's own comment id there):
    the winner check has already disposed of the Claim race, so any other
    in-force comment is a higher-id loser and must not trip ``claim``
    here, and the Worker's own assignment is stripped (as Pickup/Relay
    strip theirs) so it cannot mask later guards as ``assigned``. At
    intake (``exclude_comment_id is None``) an in-force comment and any
    assignee still exclude.
    """
    comments = inputs.list_comments(readback.number, readback.input_type)
    in_force = [
        comment
        for comment in in_force_claim_comments(
            comments, ledger, agent_id, inputs.format_marker
        )
        if comment.comment_id != exclude_comment_id
    ]
    ci_result: str | None = None
    ci_unavailable = False
    base_conflict = False
    base_unavailable = False
    if record is not None and readback.head_sha == record.head_sha:
        ci_result, ci_unavailable = _resume_ci_result(
            code_host, readback.head_sha, tuple(claim_config.ci_exclude)
        )
        base_conflict, base_unavailable = _resume_base_conflict(
            code_host, readback.number, readback.head_sha
        )
    effective = readback
    if exclude_comment_id is not None:
        effective = replace(
            readback,
            assignees=tuple(
                login for login in readback.assignees if login != resume.agent_login
            ),
        )
    return resume_exclusion_reason(
        effective,
        record=record,
        declared=_declared(resume, record),
        resume_label=resume.resume_label,
        blocker_open=inputs.has_open_blocker(
            readback.number,
            readback.input_type,
            description_blockers=claim_config.description_blockers,
        ),
        claim_in_force=bool(in_force) and exclude_comment_id is None,
        ci_result=ci_result,
        ci_unavailable=ci_unavailable,
        base_conflict=base_conflict,
        base_unavailable=base_unavailable,
        require_all=claim_config.require_all,
        require_any=claim_config.require_any,
        exclude=claim_config.exclude,
    )


def _resume_readback_failure(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    claim_config: ClaimConfig,
    resume: ResumeConfig,
    readback: TrackedInput,
    *,
    record: CiResumeRecord,
    source_comment_id: int,
    own_comment_id: int,
    agent_id: int | None,
) -> tuple[str | None, None]:
    """The Resume Claim read-back verdict (§6.2, §23)."""
    def validate_source(
        comments: Sequence[InputComment], source_agent_id: int | None
    ) -> str | None:
        current = newest_terminal_resume(
            comments,
            agent_id=source_agent_id,
            workflow_id=resume.workflow_id,
            resume_label=resume.resume_label,
            pull_number=readback.number,
            format_marker=inputs.format_marker,
        )
        if (
            current is None
            or current[0] != record
            or current[1].comment_id != source_comment_id
        ):
            return "resume-replaced"
        return None

    def guard_reason(exclude_comment_id: int | None) -> str | None:
        return _resume_guard_reason(
            inputs,
            code_host,
            ledger,
            claim_config,
            resume,
            readback,
            record,
            agent_id=agent_id,
            exclude_comment_id=exclude_comment_id,
        )

    failure = lane_readback_failure(
        inputs,
        ledger,
        readback,
        lane_label=resume.resume_label,
        lane_reason="resume-replaced",
        agent_login=resume.agent_login,
        agent_id=agent_id,
        own_comment_id=own_comment_id,
        validate_source=validate_source,
        guard_reason=guard_reason,
        allowed_guard_reasons=(
            "blocker",
            "require-all",
            "require-any",
            "exclude",
            "resume-not-settled",
            "ci-status-unavailable",
            "base-conflict-unavailable",
            "resume-replaced",
            "resume-undeclared",
            "resume-exhausted",
        ),
    )
    return (failure, None)


def attempt_resume_claim(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    claim_config: ClaimConfig,
    resume: ResumeConfig,
    candidate: TrackedInput,
    *,
    identity_mode: IdentityMode,
    record: CiResumeRecord,
    source_comment: InputComment,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    merge_base_resolver: Callable[[str, str], str] | None = None,
    priority_request_id: str | None = None,
    issue_tracker: IssueTrackerPort | None = None,
) -> ConfirmedClaim | ReleasedClaim | None:
    """Claim one trusted offer as a CI Resume (§23, §6.2)."""
    claim_agent_id = (
        resume.agent_id if resume.agent_id is not None else inputs.agent_id
    )

    def revalidate(
        readback: TrackedInput, attempt: str, own_comment_id: int
    ) -> tuple[str | None, None]:
        return _resume_readback_failure(
            inputs,
            code_host,
            ledger,
            claim_config,
            resume,
            readback,
            record=record,
            source_comment_id=source_comment.comment_id,
            own_comment_id=own_comment_id,
            agent_id=claim_agent_id,
        )

    def finish_pin(
        readback: TrackedInput, _event: LabeledEvent | None, base_tip: str
    ) -> PinnedInput:
        from coding_agent.inputs.pinning import pin_from_readback

        merge_base: str | None = None
        if readback.input_type == "pull-request":
            if readback.head_sha is None:
                from coding_agent.inputs.claim import _ClaimPinFailure as _PinFailure

                raise _PinFailure("head-missing")
            if merge_base_resolver is None:
                raise ValueError("a pull-request Claim needs a merge-base resolver")
            merge_base = merge_base_resolver(readback.head_sha, base_tip)
        pin = pin_from_readback(
            readback,
            workflow_id=resume.workflow_id,
            base_tip=base_tip,
            merge_base=merge_base,
            selection_actor=record.origin.actor,
            selection_actor_id=record.origin.actor_id,
            selection_actor_type=record.origin.actor_type or None,
            selection_actor_at=record.origin.actor_at or None,
            identity_mode=identity_mode,
        )
        return replace(
            pin,
            resume_source_attempt=record.source_attempt,
            resume_head_sha=record.head_sha,
            resume_used=record.used + 1,
            resume_limit=record.limit,
            resume_reason=_resume_claim_reason(code_host, claim_config, readback),
        )

    claimed = execute_claim(
        inputs,
        code_host,
        ledger,
        candidate=candidate,
        content=claim_config,
        workflow_id=resume.workflow_id,
        agent_login=resume.agent_login,
        agent_id=resume.agent_id,
        effective_configuration=resume.effective_configuration,
        base_branch=resume.base_branch,
        known_branches=known_branches,
        known_markers=known_markers,
        priority_request_id=priority_request_id,
        revalidate=revalidate,
        finish_pin=finish_pin,
        pickup_offer=None,
        issue_tracker=issue_tracker,
    )
    if isinstance(claimed, ConfirmedClaim):
        return replace(claimed, resume_offer=record)
    return claimed


def _sort_key(candidate: TrackedInput) -> tuple[object, int]:
    return (candidate.created_at, candidate.number)


def sweep_resume(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    claim_config: ClaimConfig,
    resume: ResumeConfig,
    *,
    identity_mode: IdentityMode,
    priority: CommandRecord | int | None = None,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    merge_base_resolver: Callable[[str, str], str] | None = None,
    diagnose: ResumeDiagnostic | None = None,
    issue_tracker: IssueTrackerPort | None = None,
) -> ConfirmedClaim | ReleasedClaim | None:
    """Run one CI Resume sweep: the first eligible offer wins (§23)."""
    if not _valid_resume_config(resume):
        return None
    if claim_config.input_type != "pull-request":
        return None
    from coding_agent.inputs.queue import iter_resume_eligible

    priority_issue, priority_request_id = priority_issue_and_request(priority)
    try:
        eligible = iter_resume_eligible(
            inputs,
            code_host,
            ledger,
            claim_config,
            resume,
            identity_mode=identity_mode,
            on_ineligible=diagnose,
        )
    except Exception:
        # The sweep skips a listing failure with no Claim and no write.
        return None
    for candidate, record, source_comment in eligible:
        claimed = attempt_resume_claim(
            inputs,
            code_host,
            ledger,
            claim_config,
            resume,
            candidate,
            identity_mode=identity_mode,
            record=record,
            source_comment=source_comment,
            known_branches=known_branches,
            known_markers=known_markers,
            merge_base_resolver=merge_base_resolver,
            priority_request_id=(
                priority_request_id if candidate.number == priority_issue else None
            ),
            issue_tracker=issue_tracker,
        )
        if isinstance(claimed, (ConfirmedClaim, ReleasedClaim)):
            return claimed
        if claimed is None:
            return None
    return None

