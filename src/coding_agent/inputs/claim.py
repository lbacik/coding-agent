"""The Claim sequence: intent, assignment, Claim Comment, read-back, pin (§6.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §6.1
(exclusivity is global per input; the visible ownership record is the
Agent Identity's assignment plus a Claim Comment bearing an Attempt Marker
with ``kind=claim``, the Workflow id and the Attempt id; among Claim
Comments in force the lowest comment id wins; a Claim Comment stops being
in force when its Attempt's terminal comment is published, or when recovery
deletes it), §6.2 (the Claim sequence: record the Claim intent in the
transaction of the Intake check; assign the Agent Identity; post the Claim
Comment; read the input back; pin from the read-back and record
``claim-confirmed``; a Worker whose read-back fails or loses deletes its
own Claim Comment, removes the assignment only if no other Claim Comment
is in force, and records the Claim ``released`` — no terminal comment, no
label change, and a ``released`` Claim is not a Terminal Outcome), §6.3
(Attempt identity and ``n``), §6.4 (a Claim orphaned by a permanently lost
volume is released by a human) and §16.2 (an unconfirmed Claim found at
restart is released the same way: own Claim Comment deleted by key,
assignment removed if no other Claim is in force, ``released`` recorded).

Row ids: INP-1, INP-2, INP-5, INP-6, INP-13, REC-10, REC-22.

The Agent Identity's assignment is always ours (§6.1: every assignment the
Worker makes has a Claim intent in the ledger), so recovery can always
release or finish it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast
from uuid import uuid4

if TYPE_CHECKING:
    from coding_agent.inputs.comments import PinnedComment
    from coding_agent.inputs.linked_issue import (
        LinkedIssueCommentsPin,
        LinkedIssuePin,
    )
    from coding_agent.inputs.pickup import PickupConfig
    from coding_agent.inputs.relay import RelayConfig, RelayDiagnostic
    from coding_agent.inputs.resume import ResumeConfig, ResumeDiagnostic

from coding_agent.inputs.authorisation import (
    IdentityMode,
    detect_identity_mode,
    gitlab_label_authorised,
    label_authorised,
)
from coding_agent.inputs.errors import (
    CredentialFailure,
    HostFailure,
    PermissionRefusal,
    StepTrackerError,
)
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.numbering import (
    attempt_id,
    next_n,
    parse_attempt_marker,
)
from coding_agent.inputs.pinning import (
    PinnedInput,
    attempt_pin_from_pin,
    pin_from_readback,
)
from coding_agent.inputs.port import (
    CodeHostPort,
    InputComment,
    InputPort,
    InputType,
    IssueTrackerPort,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.selection import (
    exclusion_reason,
    open_agent_pr_for_issue,
    sort_inputs,
)
from coding_agent.ledger.protocols import AttemptLookup, ClaimLedger
from coding_agent.ledger.store import (
    step_effect_key,
)
from coding_agent.operator.commands import (
    ACK_NOT_FULFILLED,
    NEXT_COMPLETED_DETAIL,
    CommandRecord,
)
from coding_agent.runtime.round_handoff import RoundHandoffOffer

CLAIM_STEP = ""
"""The reserved step position of Claim writes in Effect Intent keys (§14.1)."""

CLAIM_EXECUTION = 0
"""The reserved Step Execution number of Claim writes (§14.1)."""

ASSIGN_ORDINAL = 0
"""The write ordinal of the Claim's assignment write (§14.1)."""

CLAIM_COMMENT_ORDINAL = 1
"""The write ordinal of the Claim Comment write (§14.1)."""

CLAIM_KIND = "claim"
"""The Attempt Marker kind of the Claim Comment (§6.1)."""

TERMINAL_MARKER_KIND = "terminal"
"""The Attempt Marker kind of the trusted terminal comment (§6.1, §15.3)."""

TERMINAL_MARKER_STEP = ""
"""The reserved step position of the terminal marker checked for trust (§14.1)."""

TERMINAL_MARKER_EXECUTION = 0
"""The reserved Step Execution number of the terminal marker (§14.1)."""

TERMINAL_MARKER_ORDINAL = 0
"""The write ordinal of the terminal comment marker (§14.1)."""


def terminal_marker_for(raw_attempt_id: str) -> AttemptMarker:
    """The canonical terminal marker a trusted terminal comment carries (§15.3).

    The structured value at the finalisation position
    (``step="" n=0 ordinal=0``) with ``kind=terminal``. The adapter renders
    it to its embedded form; only a comment carrying exactly that rendering
    for the Claim's exact Attempt id counts as trusted terminal evidence;
    a malformed marker never matches.
    """
    return AttemptMarker(
        attempt=raw_attempt_id,
        kind=TERMINAL_MARKER_KIND,
        step=TERMINAL_MARKER_STEP,
        execution_number=TERMINAL_MARKER_EXECUTION,
        ordinal=TERMINAL_MARKER_ORDINAL,
    )


def trusted_terminal_attempt_ids(
    comments: Sequence[InputComment],
    agent_id: int | None,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> set[str]:
    """The Attempt ids a trusted terminal comment ends (§6.1, §14).

    A terminal comment is trusted only where it carries the canonical
    terminal marker for its exact Attempt id and is authored by the
    configured Agent Identity's numeric id. A forged author, a malformed
    marker or a mismatched Attempt never enters the set. ``None`` where the
    numeric id is unknown trusts nothing. The GitHub rendering stands in
    where no renderer is supplied; production passes the tracker's own.
    """
    if format_marker is None:
        from coding_agent.inputs.marker import format_attempt_marker as _format

        format_marker = _format
    if agent_id is None:
        return set()
    trusted: set[str] = set()
    for comment in comments:
        if f"kind={TERMINAL_MARKER_KIND}" not in comment.body:
            continue
        if comment.author_id != agent_id:
            continue
        parsed = parse_attempt_marker(comment.body)
        if parsed is None:
            continue
        raw_attempt_id = str(parsed)
        if format_marker(terminal_marker_for(raw_attempt_id)) not in comment.body:
            continue
        trusted.add(raw_attempt_id)
    return trusted


def has_trusted_terminal_comment(
    comments: Sequence[InputComment],
    raw_attempt_id: str,
    agent_id: int | None,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> bool:
    """Whether a trusted terminal comment ends ``raw_attempt_id`` (§6.1).

    Matches the published terminal comment to the Claim's exact Attempt id
    and requires the configured Agent Identity's numeric author id plus the
    canonical terminal marker. A forged author, malformed marker or
    mismatched Attempt reads as absent.
    """
    return raw_attempt_id in trusted_terminal_attempt_ids(
        comments, agent_id, format_marker
    )


@dataclass(frozen=True)
class ClaimConfig:
    """What one Selection-and-Claim sweep runs under (§5, §6).

    ``selection_label`` is the Workflow's Selection Label;
    ``require_all``, ``require_any`` and ``exclude`` are its filters,
    re-evaluated at the Claim read-back and never at a later Gate;
    ``drafts`` (``include``/``exclude``) applies to pull-request inputs
    only; ``skip_open_agent_pr`` applies to issue inputs only;
    ``base_branch`` is the configured base branch the Base Revision is
    resolved from; ``agent_login`` and ``agent_id`` are the Agent Identity;
    ``effective_configuration`` is the record the Claim pins on the
    Attempt (contract §2.10, CFG-41). ``prompt_texts``,
    ``activation_deliveries`` and ``activation_components`` carry the exact
    startup bytes the Attempt Archive digest-addresses before the ledger
    transaction the Claim depends on — every prompt the Workflow needs and
    every available activation's components and delivery bytes, including
    on-demand-only members.
    """

    workflow_id: str
    input_type: InputType
    selection_label: str
    require_all: tuple[str, ...] = ()
    require_any: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    drafts: str = "exclude"
    skip_open_agent_pr: bool = False
    description_blockers: bool = False
    """The pinned ``input.description-blockers`` setting (§5.3, #939): on a
    GitLab tracker, blockers declared in the issue description count as
    open blockers in every lane that reads ``has_open_blocker``."""
    base_branch: str = "main"
    agent_login: str = ""
    agent_id: int | None = None
    effective_configuration: Mapping[str, object] = field(default_factory=dict)
    prompt_texts: Mapping[str, str] = field(default_factory=dict)
    activation_deliveries: Mapping[str, str] = field(default_factory=dict)
    activation_components: Mapping[str, Mapping[str, bytes]] = field(
        default_factory=dict
    )
    profile_text: str | None = None
    ci_status: tuple[str, ...] | None = None
    """The pinned ``input.ci-status`` filter, if any (ADR 0040, §5.3)."""
    ci_exclude: tuple[str, ...] = ()
    """Check names excluded from the CI Status judgement (ADR 0040)."""
    comments_declared: bool = False
    """Whether an agent step of the Workflow declares ``input.comments`` (§7.4).

    Where true, an issue Claim reads the input's comments back, pins the
    Trusted Comments (ADR 0035) and carries them on the confirmed Claim;
    where false no comment is read and nothing is archived or recorded.
    """
    linked_issue_declared: bool = False
    """Whether an agent step declares ``{optional: input.linked-issue}`` (§7.4).

    Where true, a pull-request Claim reads the linked issue once at the
    Claim read-back, pins it (ADR 0046) and carries it on the confirmed
    Claim; where false no linked-issue read happens and nothing is
    archived or recorded.
    """
    linked_issue_comments_declared: bool = False
    """Whether an agent step declares ``input.linked-issue.comments`` (§7.4).

    Where true, a pull-request Claim resolves the linked issue once
    (as ``linked_issue_declared`` does) and, where a present issue was
    pinned, reads its Trusted Comments once through the Issue Tracker,
    pins them (ADR 0052) and carries them on the confirmed Claim.
    Declaring it alone triggers the resolution; declaring only
    ``input.linked-issue`` reads no comments.
    """
    issue_workflow_ids: frozenset[str] = frozenset()
    """The ``issue`` Workflows of the configuration (§7.4).

    The marker source trusts an Attempt Marker only where it names one
    of these Workflows' Attempts.
    """


@dataclass(frozen=True)
class ConfirmedClaim:
    """The Attempt one sweep claimed and confirmed (contract §6.2)."""

    attempt_id: str
    workflow_id: str
    input_number: int
    n: int
    pin: PinnedInput
    pickup_offer: RoundHandoffOffer | None = None
    """The Round Handoff offer this pickup Claim consumed, if any (§8).

    ``None`` for ordinary selection Claims. A pickup Claim carries the
    live offer so the Continuation opens at the exact published work
    commit with the pinned note as input data.
    """
    resume_offer: object | None = None
    """The CI Resume offer this resume Claim consumed, if any (§23)."""
    pinned_comments: tuple[PinnedComment, ...] = ()
    """The Trusted Comments pinned at Claim, oldest first (§7.4, ADR 0035).

    Empty where the Workflow declares no ``input.comments`` step: the
    input is always present, and an empty set is present, not absent.
    """
    linked_issue: LinkedIssuePin | None = None
    """The linked-issue resolution pinned at Claim (§7.2, ADR 0046).

    ``None`` where the Workflow declares no ``input.linked-issue``
    step. A failed read pins an absent resolution with its reason; the
    Claim still confirms.
    """
    linked_issue_comments: LinkedIssueCommentsPin | None = None
    """The linked issue's Trusted Comments pinned at Claim (ADR 0052).

    ``None`` where the Workflow declares no
    ``input.linked-issue.comments`` step. Present (possibly empty) or
    unavailable with its reason; the Claim still confirms either way.
    """


@dataclass(frozen=True)
class ReleasedClaim:
    """A Claim the read-back refused: released, never an Attempt (§6.2)."""

    input_number: int
    reason: str


def claim_comment_body(
    attempt: str, intent_key: str, marker_text: str, claim_token: str | None = None
) -> str:
    """Render the Claim Comment body: the Attempt id and its marker (§6.1).

    ``marker_text`` is the adapter's rendering of the Claim Attempt Marker;
    core never formats marker text itself. ``claim_token``, when given, is
    the per-Claim token (#966): a fresh value per Claim write proving this
    Worker's note against another Worker sharing the Agent Identity and
    Attempt id. The default preserves the legacy rendering, so existing
    Claim Comments stay readable.
    """
    body = (
        f"coding-agent claims {attempt} for the {CLAIM_KIND}.\n\n{marker_text}\n"
        f"<!-- effect-intent {intent_key} -->\n"
    )
    if claim_token is not None:
        body += f"<!-- coding-agent claim-token {claim_token} -->\n"
    return body


CLAIM_TOKEN_RE = re.compile(r"<!-- coding-agent claim-token ([A-Za-z0-9._-]+) -->")
"""A well-formed per-Claim token line in a Claim Comment body (§6.1, #966)."""

_CLAIM_TOKEN_OPEN = "<!-- coding-agent claim-token"


def _claim_token_state(body: str) -> tuple[str, str | None]:
    """Classify a body's claim token: ``absent``, ``present`` or ``malformed``.

    Exactly one well-formed token line is ``present``; zero opens is
    ``absent`` (a legacy body); any other shape — multiple tokens, a
    truncated or malformed token line, or the words ``claim-token``
    without a well-formed line — is ``malformed`` evidence.
    """
    opens = body.count(_CLAIM_TOKEN_OPEN)
    matches = CLAIM_TOKEN_RE.findall(body)
    if opens == 0:
        if "claim-token" in body:
            return ("malformed", None)
        return ("absent", None)
    if opens != len(matches) or len(matches) != 1:
        return ("malformed", None)
    return ("present", matches[0])


@dataclass(frozen=True)
class _ClaimIntentEvidence:
    """What the ledger proves about one Claim Comment intent (#966)."""

    state: str
    """``absent`` (cleanly), ``legacy`` (present, no token), ``token`` or
    ``unreadable`` (getter/lister raised or the record is malformed)."""
    token: str | None = None


def _intent_evidence_from_record(
    record: object, attempt: str, marker_text: str | None
) -> _ClaimIntentEvidence:
    """Classify one candidate intent record; malformed records are unreadable."""
    attempt_id = getattr(record, "attempt_id", None)
    step_id = getattr(record, "step_id", None)
    execution = getattr(record, "execution_number", None)
    ordinal = getattr(record, "ordinal", None)
    status = getattr(record, "status", None)
    payload = getattr(record, "rendered_payload", None)
    target = getattr(record, "expected_target", None)
    if (
        attempt_id != attempt
        or step_id != CLAIM_STEP
        or execution != CLAIM_EXECUTION
        or ordinal != CLAIM_COMMENT_ORDINAL
        or not isinstance(status, str)
        or not isinstance(payload, str)
        or not isinstance(target, Mapping)
    ):
        return _ClaimIntentEvidence("unreadable")
    if status != "intent":
        # A receipt row is ownership evidence only through its remote
        # id (checked by callers first); as intent evidence it is
        # unreadable, never token evidence (#966 review).
        return _ClaimIntentEvidence("unreadable")
    state, token = _claim_token_state(payload)
    if state == "malformed":
        return _ClaimIntentEvidence("unreadable")
    if state == "present":
        if marker_text is not None and marker_text not in payload:
            return _ClaimIntentEvidence("unreadable")
        return _ClaimIntentEvidence("token", token)
    return _ClaimIntentEvidence("legacy")


def _claim_intent_evidence(
    ledger: AttemptLookup, attempt: str, marker_text: str | None = None
) -> _ClaimIntentEvidence:
    """Read the Claim Comment intent without swallowing failures (#966).

    Unlike :func:`_claim_comment_remote_id`, a getter/lister that raises
    or returns a malformed record is ``unreadable`` evidence, never
    treated as a cleanly absent intent.
    """
    getter = getattr(ledger, "get_step_effect", None)
    if callable(getter):
        try:
            effect = getter(attempt, CLAIM_STEP, CLAIM_EXECUTION, CLAIM_COMMENT_ORDINAL)
        except Exception:
            return _ClaimIntentEvidence("unreadable")
        if effect is None:
            return _ClaimIntentEvidence("absent")
        return _intent_evidence_from_record(effect, attempt, marker_text)
    lister = getattr(ledger, "list_step_effects", None)
    if callable(lister):
        try:
            effects = lister(attempt)
        except Exception:
            return _ClaimIntentEvidence("unreadable")
        if effects is None:
            return _ClaimIntentEvidence("unreadable")
        try:
            candidates = list(effects)
        except Exception:
            return _ClaimIntentEvidence("unreadable")
        for candidate in candidates:
            if (
                getattr(candidate, "step_id", None) == CLAIM_STEP
                and getattr(candidate, "execution_number", None) == CLAIM_EXECUTION
                and getattr(candidate, "ordinal", None) == CLAIM_COMMENT_ORDINAL
            ):
                return _intent_evidence_from_record(candidate, attempt, marker_text)
        return _ClaimIntentEvidence("absent")
    return _ClaimIntentEvidence("unreadable")


def _authoritative_claim_comments(
    inputs: InputPort, number: int, input_type: InputType, attempt: str
) -> list[InputComment]:
    """Every Agent-authored comment carrying this Attempt's Claim marker.

    Uses the port's plural body-marker lookup, which filters by each
    provider's own Agent Identity rule (Jira by ``accountId``). A double
    predating the plural lookup falls back to filtering its full comment
    list the same way. Unreadable evidence raises ``StepTrackerError``.
    """
    marker = claim_marker_for(attempt)
    lookup = getattr(inputs, "find_comments_by_body_marker", None)
    try:
        if callable(lookup):
            found = lookup(number, input_type, marker)
            if found is None:
                raise StepTrackerError(
                    f"claim comments on {input_type} {number} could not be read",
                    method="GET",
                    path=f"{input_type}/{number}/comments",
                    failure_class="tracker",
                )
            return list(found)
        rendered = inputs.format_marker(marker)
        return [
            comment
            for comment in inputs.list_comments(number, input_type)
            if rendered in comment.body
            and input_author_matches_comment(inputs, comment)
        ]
    except (StepTrackerError, CredentialFailure, PermissionRefusal):
        raise
    except Exception as exc:
        raise StepTrackerError(
            f"claim comments on {input_type} {number} could not be read",
            method="GET",
            path=f"{input_type}/{number}/comments",
            failure_class="tracker",
        ) from exc


def claim_marker_for(attempt: str) -> AttemptMarker:
    """The structured Claim Comment Attempt Marker (§6.1)."""
    return AttemptMarker(
        attempt=attempt,
        kind=CLAIM_KIND,
        step=CLAIM_STEP,
        execution_number=CLAIM_EXECUTION,
        ordinal=CLAIM_COMMENT_ORDINAL,
    )


def _claim_comment_remote_id(
    ledger: AttemptLookup, raw_attempt_id: str
) -> int | None:
    """The Claim Comment id this Worker posted for ``raw_attempt_id`` (§6.1).

    The ledger records the Claim Comment receipt under the Claim write key
    ``("", 0, 1)``; the receipt's ``remote_id`` is the posted comment id.
    ``None`` where the Worker recorded no receipt — the Attempt never posted
    through this ledger, the receipt is not yet written, or the ledger does
    not expose step effects — so the caller cannot prove ownership.
    """
    getter = getattr(ledger, "get_step_effect", None)
    if callable(getter):
        try:
            effect = getter(
                raw_attempt_id, CLAIM_STEP, CLAIM_EXECUTION, CLAIM_COMMENT_ORDINAL
            )
        except Exception:
            effect = None
        if effect is not None:
            remote = getattr(effect, "remote_id", None)
            if remote is None:
                return None
            try:
                return int(str(remote))
            except (TypeError, ValueError):
                return None
        return None
    lister = getattr(ledger, "list_step_effects", None)
    if callable(lister):
        try:
            effects = lister(raw_attempt_id)
        except Exception:
            return None
        if effects is None:
            return None
        for candidate in effects:
            if (
                getattr(candidate, "step_id", None) == CLAIM_STEP
                and getattr(candidate, "execution_number", None)
                == CLAIM_EXECUTION
                and getattr(candidate, "ordinal", None) == CLAIM_COMMENT_ORDINAL
            ):
                remote = getattr(candidate, "remote_id", None)
                if remote is None:
                    return None
                try:
                    return int(str(remote))
                except (TypeError, ValueError):
                    return None
        return None
    return None


def _ledger_ends_claim_comment(
    ledger: AttemptLookup,
    raw_attempt_id: str,
    comment_id: int,
    comments: Sequence[InputComment] | None = None,
    marker_text: str | None = None,
) -> bool:
    """Whether ledger evidence ends this specific Claim Comment (§6.1).

    The ledger's ``finished``/``released`` state or recorded outcome ends
    only the Claim Comment whose id the ledger's Claim receipt carries.
    A released record from one Worker — even with the same Attempt id —
    leaves another Worker's live Claim in force. Without a receipt the
    record ends a comment only where the intent carries a well-formed
    per-Claim token and this comment is the token's unique match in the
    complete input-scoped ``comments`` list (#966); missing, mismatched,
    duplicate or unreadable evidence leaves the comment in force.
    """
    try:
        record = ledger.get_attempt(raw_attempt_id)
    except AssertionError:
        return False
    except Exception:
        return False
    if record is None:
        # The read-only ledger returns ``None`` where the writable ledger
        # asserts: an unknown id stays in force either way (§6.4, §16.5).
        return False
    is_over = False
    if getattr(record, "state", None) in ("finished", "released"):
        is_over = True
    else:
        try:
            outcome = ledger.get_outcome(raw_attempt_id)
        except AssertionError:
            outcome = None
        except Exception:
            outcome = None
        if outcome is not None:
            is_over = True
    if not is_over:
        return False
    owned = _claim_comment_remote_id(ledger, raw_attempt_id)
    if owned is not None:
        return owned == comment_id
    if comments is None:
        return False
    evidence = _claim_intent_evidence(ledger, raw_attempt_id, marker_text)
    if evidence.state != "token" or evidence.token is None:
        return False
    matches = [
        comment
        for comment in comments
        if _claim_token_state(comment.body) == ("present", evidence.token)
    ]
    return len(matches) == 1 and matches[0].comment_id == comment_id


def attempt_finished_in_ledger(
    ledger: AttemptLookup,
    raw_attempt_id: str,
    comment_id: int | None = None,
    *,
    comments: Sequence[InputComment] | None = None,
    marker_text: str | None = None,
) -> bool:
    """Whether an Attempt id parsed from a marker is over in the ledger (§6.1).

    A Claim Comment stops being in force when its Attempt ends: the state
    is ``finished`` or ``released``, or an outcome is recorded. Unknown ids
    — a ledger loss, another volume — stay in force: a human releases them
    (§6.4, §16.5).

    Where ``comment_id`` is given, the ledger record ends only the Claim
    Comment it belongs to: the recorded Claim receipt must carry that
    comment id, or — with no receipt — the comment must be the unique
    match for the intent's per-Claim token in ``comments`` (#966). A
    released record for the same Attempt id from another Worker leaves
    this comment in force.
    """
    if comment_id is not None:
        return _ledger_ends_claim_comment(
            ledger, raw_attempt_id, comment_id, comments, marker_text
        )
    try:
        record = ledger.get_attempt(raw_attempt_id)
    except AssertionError:
        return False
    if record is None:
        # The read-only ledger returns ``None`` where the writable ledger
        # asserts: an unknown id stays in force either way (§6.4, §16.5).
        return False
    if record.state in ("finished", "released"):
        return True
    return ledger.get_outcome(raw_attempt_id) is not None


def in_force_claim_comments(
    comments: Sequence[InputComment],
    ledger: AttemptLookup,
    agent_id: int | None = None,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> list[InputComment]:
    """The Claim Comments still in force: the Agent Identity's, Attempt not over (§6.1).

    A comment counts only where its ``author_id`` equals the numeric Agent
    Identity id (the author condition is skipped where ``agent_id`` is
    ``None``, always so on Jira; logins and display names are never
    compared), ``parse_attempt_marker`` reads an Attempt Id from it, and it
    carries the exact rendered Claim marker for that Attempt Id
    (``format_marker(claim_marker_for(...))``). For now all Workers of one
    Target Repository share one Agent Identity, so only that identity's
    Claims arbitrate. An Attempt is over where the local Run Ledger says so
    (``finished`` / ``released`` or a recorded outcome) or — where the
    Worker holds no local record of the old Claim, e.g. an independent
    state volume — where a trusted terminal comment on the Workflow Input
    ends its exact Attempt id (the Agent Identity's numeric author id plus
    the canonical terminal marker). Unknown ids without trusted terminal
    evidence stay in force.
    """
    if format_marker is None:
        from coding_agent.inputs.marker import format_attempt_marker as _fmt

        format_marker = _fmt
    trusted = trusted_terminal_attempt_ids(comments, agent_id, format_marker)
    in_force: list[InputComment] = []
    for comment in comments:
        if agent_id is not None and comment.author_id != agent_id:
            continue
        parsed = parse_attempt_marker(comment.body)
        if parsed is None:
            continue
        raw_attempt_id = str(parsed)
        rendered_marker = format_marker(claim_marker_for(raw_attempt_id))
        if rendered_marker not in comment.body:
            continue
        if attempt_finished_in_ledger(
            ledger,
            raw_attempt_id,
            comment.comment_id,
            comments=comments,
            marker_text=rendered_marker,
        ):
            continue
        if raw_attempt_id in trusted:
            continue
        in_force.append(comment)
    return in_force


def winning_claim(
    comments: Sequence[InputComment],
    ledger: AttemptLookup,
    agent_id: int | None = None,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> InputComment | None:
    """The winning Claim Comment: the lowest comment id in force (§6.1)."""
    in_force = in_force_claim_comments(
        comments, ledger, agent_id, format_marker
    )
    if not in_force:
        return None
    return min(in_force, key=lambda comment: comment.comment_id)


LaneSourceCheck = Callable[[Sequence[InputComment], int | None], str | None]
"""Revalidate the lane's trusted source at the Claim read-back (§6.2, §8, §22).

Receives the fresh comments and the resolved numeric Agent Identity; returns
the failure reason where the source no longer holds, ``None`` where current.
"""

LaneGuardCheck = Callable[[int | None], str | None]
"""Re-run the lane's guards at the Claim read-back (§6.2, §8, §22).

Receives the own-Claim-comment exclusion; returns the guard reason or ``None``.
"""


def lane_readback_failure(
    inputs: InputPort,
    ledger: AttemptLookup,
    readback: TrackedInput,
    *,
    lane_label: str,
    lane_reason: str,
    agent_login: str,
    agent_id: int | None,
    own_comment_id: int,
    validate_source: LaneSourceCheck,
    guard_reason: LaneGuardCheck,
    allowed_guard_reasons: Collection[str],
) -> str | None:
    """The shared Pickup/Relay Claim read-back skeleton (§6.2, §8, §22).

    Runs the checks both intake lanes share in fixed order against the
    accepted Claim read-back: the input is open; the lane label is still
    present; no other assignee holds the input and our own assignment is
    present; our own Claim Comment still wins; the lane's trusted source
    is still current; then the lane's guards, of which only
    ``allowed_guard_reasons`` can still refuse here. The caller fetches
    the read-back once and reuses it for validation and pinning, so the
    Fingerprint never describes a different observation. The numeric
    identity resolves with the explicit ``is not None`` fallback, so a
    ``0`` id is never mistaken for unknown.

    The guard receives the Worker's own comment id as its exclusion
    (``exclude_comment_id`` is not ``None`` only here, at the read-back):
    each lane's guard treats that as read-back context — the winner
    check above has already disposed of the Claim race, so other
    in-force comments are higher-id losers and never trip ``claim``.
    Intake callers pass no exclusion and still exclude on ``claim``.
    """
    if not readback.is_open:
        return "closed"
    if lane_label not in readback.labels:
        return lane_reason
    others = tuple(login for login in readback.assignees if login != agent_login)
    if others:
        return "assigned"
    if agent_login not in readback.assignees:
        return "assignment-missing"
    effective_agent_id = agent_id if agent_id is not None else inputs.agent_id
    comments = inputs.list_comments(readback.number, readback.input_type)
    winner = winning_claim(comments, ledger, effective_agent_id, inputs.format_marker)
    if winner is None or winner.comment_id != own_comment_id:
        return "claim-lost"
    source_failure = validate_source(comments, effective_agent_id)
    if source_failure is not None:
        return source_failure
    guard = guard_reason(own_comment_id)
    if guard in allowed_guard_reasons:
        return guard
    return None


def _is_jira_tracker(inputs: InputPort) -> bool:
    """Whether ``inputs`` is the Jira tracker (opaque ``accountId`` identity)."""
    return isinstance(getattr(inputs, "account_id", None), str)


def _is_gitlab_tracker(inputs: InputPort) -> bool:
    """Whether ``inputs`` serves GitLab issues (numeric-id identity, §5.1)."""
    return getattr(inputs, "is_gitlab_tracker", False) is True


def _selection_authorised(
    inputs: InputPort,
    event: LabeledEvent | None,
    config: ClaimConfig,
    identity_mode: IdentityMode,
) -> bool:
    """Test the Selection Label actor for the tracker's own rule (§5.1).

    The GitLab tracker uses the dedicated-only rule on numeric ids: a
    verified ``User`` actor distinct from the Agent Identity, unknown
    actor types refused, and no identity mode detected (#881). The Jira
    tracker needs direct label evidence: a recorded opaque
    account id with a verified human account type distinct from the Agent
    Identity. Every other tracker uses the detected identity-mode rule.
    """
    if _is_gitlab_tracker(inputs):
        effective_agent_id = (
            config.agent_id if config.agent_id is not None else inputs.agent_id
        )
        if effective_agent_id is None:
            return False
        return gitlab_label_authorised(event, agent_id=effective_agent_id)
    account_id = getattr(inputs, "account_id", None)
    if isinstance(account_id, str):
        if event is None:
            return False
        if not event.actor_account_id:
            return False
        if event.actor_account_id == account_id:
            return False
        return event.actor_type == "User"
    return label_authorised(
        event,
        agent_login=config.agent_login,
        agent_id=config.agent_id,
        identity_mode=identity_mode,
    )


def _guard_reason(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    config: ClaimConfig,
    candidate: TrackedInput,
    *,
    identity_mode: IdentityMode,
    open_pull_requests: Sequence[TrackedInput] | None = None,
) -> str | None:
    """The reason ``candidate`` is excluded, or ``None`` where selectable.

    Every guard input is read fresh — the ``labeled`` event and its §5.1
    actor test, the native blocker, another Workflow's Claim in force, the
    Agent Identity's open pull request for this issue — so the read-back
    re-evaluates the same predicate the intake did. The ``skip-open-agent-pr``
    scan is explicit orchestration across both ports: ``code_host``
    lists the open pull requests while ``inputs`` checks the per-input
    blocker.
    """
    event = inputs.read_labeled_event(
        candidate.number, candidate.input_type, config.selection_label
    )
    authorised = _selection_authorised(inputs, event, config, identity_mode)
    claim_agent_id = (
        config.agent_id if config.agent_id is not None else inputs.agent_id
    )
    in_force = in_force_claim_comments(
        inputs.list_comments(candidate.number, candidate.input_type),
        ledger,
        claim_agent_id,
        inputs.format_marker,
    )
    agent_pr_open = False
    if config.input_type == "issue" and config.skip_open_agent_pr:
        agent_pr_open = (
            open_agent_pr_for_issue(
                open_pull_requests
                if open_pull_requests is not None
                else code_host.list_open_pull_requests(),
                candidate.number,
                workflow_id=config.workflow_id,
                agent_login=config.agent_login,
                agent_id=config.agent_id,
                target_repo=code_host.target_repo,
            )
            is not None
        )
    reason = exclusion_reason(
        candidate,
        selection_label=config.selection_label,
        label_authorised=authorised,
        blocker_open=inputs.has_open_blocker(
            candidate.number,
            candidate.input_type,
            description_blockers=config.description_blockers,
        ),
        claim_in_force=bool(in_force),
        target_repo=inputs.target_repo,
        agent_pr_open=agent_pr_open,
        require_all=config.require_all,
        require_any=config.require_any,
        exclude=config.exclude,
        drafts=config.drafts,
    )
    if reason is not None:
        return reason
    if (
        config.input_type == "pull-request"
        and candidate.input_type == "pull-request"
        and config.ci_status is not None
    ):
        from coding_agent.runtime.ci_status import read_ci_result

        head_sha = candidate.head_sha
        if not head_sha:
            result = "none"
        else:
            try:
                result, _ = read_ci_result(
                    host=code_host,
                    head_sha=head_sha,
                    exclude=tuple(config.ci_exclude),
                )
            except Exception:
                return "ci-status-unavailable"
        if result not in config.ci_status:
            return "ci-status"
    return None


def check_eligibility(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    config: ClaimConfig,
    number: int,
    *,
    identity_mode: IdentityMode,
) -> str | None:
    """The guard reason for a ``next issue N`` priority input (§5.4).

    Applies the same guards the sweep uses, read fresh through the
    caller's own tracker instance. Returns the guard reason where N is
    definitely ineligible, ``None`` where it may be claimed.
    """
    try:
        candidate = inputs.fetch_input(number, config.input_type)
    except Exception:
        return "unreadable"
    return _guard_reason(
        inputs, code_host, ledger, config, candidate, identity_mode=identity_mode
    )


def _release_tracker_state(
    inputs: InputPort,
    ledger: ClaimLedger,
    number: int,
    input_type: InputType,
    own_comment_id: int | None,
    attempt: str,
) -> None:
    """Undo the Claim's tracker writes: delete, unassign where free (§6.2).

    Deletes only the Worker's own verified Claim Comment and removes
    the assignment only if no other Claim Comment is in force. The
    ledger write — a plain release or a priority-resolving one — is
    the caller's, and never runs when this cleanup fails closed: an
    unreadable comment list, an identity/marker mismatch on the
    receipted note, or ambiguous ownership raises instead, deleting
    nothing and unassigning nothing (#945, #966). A receipted note that
    is reliably absent from this input's list is already deleted (the
    successful no-op).

    Without a receipt, ownership is proved by the per-Claim token in
    the recorded intent matched against the authoritative plural
    body-marker lookup: exactly one token match deletes, zero matches
    deletes nothing, and duplicate, malformed or unreadable evidence —
    or a legacy intent carrying no token — fails closed with nothing
    deleted, unassigned or released. A cleanly absent intent (the
    interruption fell after assignment, before the intent) attempted
    no comment, so nothing is deleted.

    The unassign decision always uses a comment list read *after* the
    delete (or after verified absence): a Claim posted between the
    first list and the delete is therefore seen. This narrows, but
    cannot eliminate, the race of a Claim posted after that fresh
    read; there is no list-and-unassign transaction.
    """
    comments = inputs.list_comments(number, input_type)
    marker_text = inputs.format_marker(claim_marker_for(attempt))

    def _fail(message: str, comment_id: int | None = None) -> StepTrackerError:
        path = f"{input_type}/{number}/comments"
        if comment_id is not None:
            path += f"/{comment_id}"
        return StepTrackerError(
            message, method="DELETE", path=path, failure_class="tracker"
        )

    delete_target_id: int | None = None
    expected_absent_id: int | None = None
    if own_comment_id is not None:
        authoritative = _authoritative_claim_comments(inputs, number, input_type, attempt)
        verified = [c for c in authoritative if c.comment_id == own_comment_id]
        if len(verified) > 1:
            raise _fail(
                f"claim comment {own_comment_id} on {input_type} {number} "
                "is ambiguous",
                own_comment_id,
            )
        matches = [c for c in comments if c.comment_id == own_comment_id]
        if verified:
            delete_target_id = own_comment_id
        elif matches:
            raise _fail(
                f"claim comment {own_comment_id} on {input_type} {number} "
                "is not this Worker's verified Claim Comment",
                own_comment_id,
            )
        else:
            # Reliably absent (also absent from the authoritative
            # lookup): already deleted; nothing to delete.
            expected_absent_id = own_comment_id
    else:
        evidence = _claim_intent_evidence(ledger, attempt, marker_text)
        if evidence.state == "unreadable":
            raise _fail(
                f"claim intent for {attempt} on {input_type} {number} "
                "is unreadable; refusing to release an unproved Claim Comment"
            )
        if evidence.state == "legacy":
            raise _fail(
                f"claim intent for {attempt} on {input_type} {number} "
                "predates per-Claim tokens and carries no receipt; "
                "manual cleanup by an operator is required"
            )
        if evidence.state == "token":
            token = evidence.token
            assert token is not None
            candidates = _authoritative_claim_comments(
                inputs, number, input_type, attempt
            )
            token_matches: list[InputComment] = []
            for candidate in candidates:
                state, candidate_token = _claim_token_state(candidate.body)
                if state == "malformed":
                    raise _fail(
                        f"claim comment {candidate.comment_id} on {input_type} "
                        f"{number} carries malformed claim-token evidence",
                        candidate.comment_id,
                    )
                if state == "present" and candidate_token == token:
                    token_matches.append(candidate)
            if len(token_matches) > 1:
                raise _fail(
                    f"claim token for {attempt} on {input_type} {number} "
                    "matches more than one comment; ownership is ambiguous",
                    token_matches[0].comment_id,
                )
            if token_matches:
                delete_target_id = token_matches[0].comment_id
        # Cleanly absent intent: no comment was attempted; delete nothing.

    if delete_target_id is not None:
        inputs.delete_comment(number, input_type, delete_target_id)
    fresh = inputs.list_comments(number, input_type)
    watched_id = delete_target_id if delete_target_id is not None else expected_absent_id
    if watched_id is not None and any(c.comment_id == watched_id for c in fresh):
        raise _fail(
            f"claim comment {watched_id} on {input_type} {number} "
            "is still present after its delete",
            watched_id,
        )
    remaining = in_force_claim_comments(
        fresh,
        ledger,
        inputs.agent_id,
        inputs.format_marker,
    )
    if not remaining:
        inputs.unassign_input(number, input_type)

def release_claim(
    inputs: InputPort,
    ledger: ClaimLedger,
    attempt: str,
    number: int,
    input_type: InputType,
    own_comment_id: int | None,
    *,
    reason: str | None = None,
) -> None:
    """Release an unconfirmed Claim: delete, unassign, record (REC-10) (§16.2).

    Deletes the Worker's own Claim Comment, removes the assignment only if
    no other Claim Comment is in force, and marks the Attempt ``released``
    — the same path the Claim read-back failure and restart recovery share.
    There is no Terminal Outcome and no terminal comment. ``reason``, where
    the caller knows why the Claim failed, rides the ``attempt_released``
    operator event; recovery callers pass none.
    """
    _release_tracker_state(inputs, ledger, number, input_type, own_comment_id, attempt)
    ledger.set_attempt_state(attempt, "released", reason=reason)


def release_priority_claim(
    inputs: InputPort,
    ledger: ClaimLedger,
    attempt: str,
    number: int,
    input_type: InputType,
    own_comment_id: int | None,
    *,
    request_id: str,
    reason: str,
) -> None:
    """Release a priority Claim and resolve it ``not_fulfilled`` (§8.3).

    The same tracker cleanup as :func:`release_claim`, but the ledger
    write also resolves the ``next issue N`` priority ``not_fulfilled``
    with the reason, in the same write transaction as the release — so
    the Claim boundary settles the command it tried.
    """
    _release_tracker_state(inputs, ledger, number, input_type, own_comment_id, attempt)
    ledger.release_priority_claim(
        attempt,
        request_id,
        detail=f"priority for #{number} not fulfilled: {reason}",
        reason=reason,
    )


def _settle_failed_claim(
    inputs: InputPort,
    ledger: ClaimLedger,
    candidate: TrackedInput,
    attempt: str,
    own_comment_id: int | None,
    *,
    reason: str,
    priority_request_id: str | None,
) -> ReleasedClaim:
    """Release a refused Claim, settling a tried priority where one rides (§6.2, §8.3).

    The tracker cleanup is the same either way; the ledger write resolves
    the ``next issue N`` priority ``not_fulfilled`` with the reason where
    the sweep tried one, and records a plain release otherwise.
    """
    if priority_request_id is not None:
        release_priority_claim(
            inputs,
            ledger,
            attempt,
            candidate.number,
            candidate.input_type,
            own_comment_id,
            request_id=priority_request_id,
            reason=reason,
        )
    else:
        release_claim(
            inputs,
            ledger,
            attempt,
            candidate.number,
            candidate.input_type,
            own_comment_id,
            reason=reason,
        )
    return ReleasedClaim(input_number=candidate.number, reason=reason)


def _record_claim_receipts(
    ledger: ClaimLedger,
    attempt: str,
    *,
    comment_id: int | None,
    agent_login: str,
) -> None:
    """Record the receipts of the Claim's two writes (§14.1)."""
    ledger.record_step_effect_receipt(
        attempt, CLAIM_STEP, CLAIM_EXECUTION, ASSIGN_ORDINAL, remote_id=agent_login
    )
    if comment_id is not None:
        ledger.record_step_effect_receipt(
            attempt,
            CLAIM_STEP,
            CLAIM_EXECUTION,
            CLAIM_COMMENT_ORDINAL,
            remote_id=str(comment_id),
        )


class _ClaimPinFailure(Exception):
    """A lane pin-finish refusal: settle the Claim ``released`` (§6.2).

    Raised by a lane's ``finish_pin`` where the pin cannot be built (e.g.
    a pull-request read-back with no head SHA); the core settles it like
    any other failed Claim instead of propagating.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _write_claim_writes(
    inputs: InputPort,
    ledger: ClaimLedger,
    *,
    attempt: str,
    candidate: TrackedInput,
    agent_login: str,
) -> InputComment:
    """Perform the Claim's two writes, each one Effect Intent settled once (§6.2, ADR 0028).

    Records the assignment intent, assigns, then records the Claim Comment
    intent, posts the Claim Comment bearing the Attempt Marker with
    ``CLAIM_KIND``, and records both receipts through the shared helper.
    The single intent → write → receipt path both lanes share.

    The Claim Comment body carries a fresh per-Claim token (#966). The
    returned intent record is checked before any POST: its payload must
    exactly equal the rendered body, it must target this input and kind,
    and it must carry no receipt. A missing, malformed, redacted or
    mismatched record — including a pre-existing intent or receipt from
    an earlier entry — fails closed before the POST; settlement and
    recovery own re-entry and never blindly repost fresh bytes.
    """
    ledger.record_step_effect_intent(
        attempt,
        CLAIM_STEP,
        CLAIM_EXECUTION,
        ASSIGN_ORDINAL,
        rendered_payload=f"assign {agent_login} on {candidate.input_type} #{candidate.number}",
        expected_target={
            "input": f"{candidate.input_type}#{candidate.number}",
            "assignee": agent_login,
        },
    )
    inputs.assign_input(candidate.number, candidate.input_type)
    ledger.set_assigned_by_us(attempt, True)
    comment_key = step_effect_key(
        attempt, CLAIM_STEP, CLAIM_EXECUTION, CLAIM_COMMENT_ORDINAL
    )
    marker = claim_marker_for(attempt)
    marker_text = inputs.format_marker(marker)
    claim_token = uuid4().hex
    body = claim_comment_body(attempt, comment_key, marker_text, claim_token)
    expected_target: dict[str, object] = {
        "input": f"{candidate.input_type}#{candidate.number}",
        "kind": CLAIM_KIND,
    }
    intent_record = ledger.record_step_effect_intent(
        attempt,
        CLAIM_STEP,
        CLAIM_EXECUTION,
        CLAIM_COMMENT_ORDINAL,
        rendered_payload=body,
        expected_target=expected_target,
    )
    if (
        intent_record is None
        or getattr(intent_record, "attempt_id", None) != attempt
        or getattr(intent_record, "step_id", None) != CLAIM_STEP
        or getattr(intent_record, "execution_number", None) != CLAIM_EXECUTION
        or getattr(intent_record, "ordinal", None) != CLAIM_COMMENT_ORDINAL
        or getattr(intent_record, "status", None) != "intent"
        or getattr(intent_record, "remote_id", None) is not None
        or getattr(intent_record, "rendered_payload", None) != body
        or getattr(intent_record, "expected_target", None) != expected_target
    ):
        raise StepTrackerError(
            f"claim intent for {attempt} on {candidate.input_type} "
            f"{candidate.number} does not match the rendered Claim "
            "Comment; refusing to post",
            method="POST",
            path=f"{candidate.input_type}/{candidate.number}/comments",
            failure_class="tracker",
        )
    posted = inputs.post_claim_comment(
        candidate.number,
        candidate.input_type,
        body,
        marker,
    )
    _record_claim_receipts(
        ledger, attempt, comment_id=posted.comment_id, agent_login=agent_login
    )
    return posted


def execute_claim(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    *,
    candidate: TrackedInput,
    content: ClaimConfig,
    workflow_id: str,
    agent_login: str,
    agent_id: int | None,
    effective_configuration: Mapping[str, object],
    base_branch: str,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    priority_request_id: str | None = None,
    revalidate: Callable[
        [TrackedInput, str, int], tuple[str | None, LabeledEvent | None]
    ],
    finish_pin: Callable[[TrackedInput, LabeledEvent | None, str], PinnedInput],
    pickup_offer: RoundHandoffOffer | None = None,
    issue_tracker: IssueTrackerPort | None = None,
    relay_issue_number: int | None = None,
) -> ConfirmedClaim | ReleasedClaim | None:
    """Run the ordered Claim sequence both lanes share (§6.2).

    Numbering (ledger count plus live terminal markers) → the Attempt
    Archive holds the startup blobs → the Attempt row opens in the
    transaction of the Intake check (ADR 0026: the check stays atomic with
    the open, inside this module) → the two writes via the shared helper →
    the Claim read-back → the lane-injected validation of that read-back →
    the base-tip fetch → the lane-injected pin finish from the accepted
    evidence → comment pinning where declared → the single pin recording →
    priority/settle.

    Only the lane callbacks vary: ``revalidate`` checks the lane's rules
    against the accepted read-back (``(readback, attempt, own_comment_id)``
    to ``(failure, checked_event)``, ``None`` failure where the Claim
    holds), and ``finish_pin`` builds the lane's pin from
    ``(readback, checked_event, base_tip)`` (raising ``_ClaimPinFailure``
    where the pin cannot be built). Everything else — numbering, the
    Intake-atomic open, both writes, both receipts, comment pinning, pin
    recording and settling — is the one shared sequence.
    """
    ledger_n = ledger.next_workflow_attempt_number(workflow_id, candidate.number)
    claim_agent_id = agent_id if agent_id is not None else inputs.agent_id
    live_markers: list[str] = list(known_markers)
    try:
        live_comments = inputs.list_comments(
            candidate.number, candidate.input_type
        )
        for raw_finished in trusted_terminal_attempt_ids(
            live_comments, claim_agent_id, inputs.format_marker
        ):
            live_markers.append(
                inputs.format_marker(terminal_marker_for(raw_finished))
            )
        if _is_gitlab_tracker(inputs):
            # After a ledger loss the next ``n`` also comes from the
            # markers on the surviving GitLab notes themselves (#881,
            # §16.5): every Agent-authored note body is a numbering
            # source beside the Attempt branches, never only the
            # terminal notes.
            for comment in live_comments:
                if input_author_matches_comment(inputs, comment):
                    live_markers.append(comment.body)
    except Exception:
        pass
    n = next_n(
        workflow_id,
        candidate.number,
        ledger_n=ledger_n - 1,
        branches=known_branches,
        markers=live_markers,
    )
    attempt = attempt_id(workflow_id, candidate.number, n)
    store_claim_content(ledger, attempt, content)
    opened = ledger.open_attempt_if_intake_open(
        attempt,
        effective_configuration=effective_configuration,
        agent_identity_id=agent_id,
    )
    if opened is None:
        if priority_request_id is not None:
            return None
        return ReleasedClaim(input_number=candidate.number, reason="intake-closed")
    posted = _write_claim_writes(
        inputs, ledger, attempt=attempt, candidate=candidate, agent_login=agent_login
    )

    readback = inputs.fetch_input(candidate.number, candidate.input_type)
    failure, checked_event = revalidate(readback, attempt, posted.comment_id)
    if failure is not None:
        return _settle_failed_claim(
            inputs,
            ledger,
            candidate,
            attempt,
            posted.comment_id,
            reason=failure,
            priority_request_id=priority_request_id,
        )

    base_tip = code_host.fetch_base_tip(base_branch)
    try:
        pin = finish_pin(readback, checked_event, base_tip)
    except _ClaimPinFailure as pin_failure:
        return _settle_failed_claim(
            inputs,
            ledger,
            candidate,
            attempt,
            posted.comment_id,
            reason=pin_failure.reason,
            priority_request_id=priority_request_id,
        )
    pinned_comments: tuple[PinnedComment, ...] = ()
    if content.comments_declared and readback.input_type == "issue":
        try:
            pinned_comments = pin_claim_comments(
                inputs,
                ledger,
                attempt=attempt,
                number=candidate.number,
                input_type=readback.input_type,
                issue_author_id=readback.author_id,
                agent_login=agent_login,
                agent_id=claim_agent_id,
            )
        except Exception:
            return _settle_failed_claim(
                inputs,
                ledger,
                candidate,
                attempt,
                posted.comment_id,
                reason="comments-unreadable",
                priority_request_id=priority_request_id,
            )
    linked_issue: LinkedIssuePin | None = None
    linked_issue_comments: LinkedIssueCommentsPin | None = None
    if (
        content.linked_issue_declared or content.linked_issue_comments_declared
    ) and readback.input_type == "pull-request":
        # ADR 0046: a failed linked-issue read makes the input absent
        # with its reason; it neither fails the Claim nor ends the
        # Attempt, so every failure is folded into the pin itself.
        # ADR 0052: the comments ride the same one resolution, read
        # only where the Workflow declares them, and fail the same way.
        try:
            if content.linked_issue_comments_declared:
                linked_issue, linked_issue_comments = (
                    pin_claim_linked_issue_comments(
                        inputs,
                        code_host,
                        ledger,
                        attempt=attempt,
                        readback=readback,
                        agent_id=claim_agent_id,
                        agent_login=agent_login,
                        issue_workflow_ids=content.issue_workflow_ids,
                        relay_issue_number=relay_issue_number,
                        issue_tracker=issue_tracker,
                    )
                )
            else:
                linked_issue = pin_claim_linked_issue(
                    inputs,
                    code_host,
                    ledger,
                    attempt=attempt,
                    readback=readback,
                    agent_id=claim_agent_id,
                    issue_workflow_ids=content.issue_workflow_ids,
                    relay_issue_number=relay_issue_number,
                    issue_tracker=issue_tracker,
                )
        except Exception:
            from coding_agent.inputs.linked_issue import (
                LinkedIssuePin,
                unavailable_linked_issue_comments,
            )

            if linked_issue is None:
                linked_issue = LinkedIssuePin(
                    present=False, absent_reason="unreadable"
                )
            if linked_issue_comments is None:
                linked_issue_comments = unavailable_linked_issue_comments(
                    "unreadable",
                    issue_number=linked_issue.issue_number,
                )
    ledger.record_attempt_pin(attempt_pin_from_pin(pin, attempt))
    ledger.set_attempt_claim_pins(
        attempt, fingerprint=pin.fingerprint, base_revision=pin.base_revision
    )
    if priority_request_id is not None:
        ledger.confirm_priority_claim(
            attempt, priority_request_id, detail=NEXT_COMPLETED_DETAIL
        )
    else:
        ledger.set_attempt_state(attempt, "claim-confirmed")
    return ConfirmedClaim(
        attempt_id=attempt,
        workflow_id=workflow_id,
        input_number=candidate.number,
        n=n,
        pin=pin,
        pickup_offer=pickup_offer,
        pinned_comments=pinned_comments,
        linked_issue=linked_issue,
        linked_issue_comments=linked_issue_comments,
    )


def store_claim_content(ledger: ClaimLedger, attempt: str, config: ClaimConfig) -> list[str]:
    """Archive the Claim's content blobs before its ledger transaction.

    Digest-addressed blobs for every prompt the Workflow needs and every
    available activation's components and delivery bytes — including
    on-demand-only members — are written and flushed to the Attempt Archive
    before the ledger transaction the Claim depends on. ``not-delivered``
    bodies have no blob; their digests stay pinned in the content-reference
    index only. Returns the archived digests in order. A ledger without a
    resolvable archive directory (unit-test ledgers with no instance row)
    or a Claim carrying no startup bytes archives nothing.
    """
    from coding_agent.operator import archive as attempt_archives
    from coding_agent.workflow.effective import collect_claim_blobs

    if (
        not config.prompt_texts
        and not config.activation_deliveries
        and not config.activation_components
        and config.profile_text is None
    ):
        return []
    try:
        archive_dir = ledger.archive_dir_for(attempt)
    except Exception:
        return []
    if archive_dir is None:
        return []
    blobs = collect_claim_blobs(
        prompt_texts=config.prompt_texts,
        activation_deliveries=config.activation_deliveries,
        activation_components=config.activation_components,
        profile_text=config.profile_text,
    )
    if not blobs:
        return []
    attempt_archives.store_content_blobs(archive_dir, blobs)
    return sorted(blobs.keys())


def pin_claim_comments(
    inputs: InputPort,
    ledger: ClaimLedger,
    *,
    attempt: str,
    number: int,
    input_type: InputType,
    issue_author_id: int | None,
    agent_login: str,
    agent_id: int | None,
) -> tuple[PinnedComment, ...]:
    """Read back, select, archive and record the Trusted Comments (§7.4).

    Runs only for an issue Claim whose Workflow declares
    ``input.comments``: the live comments are read back, the Trusted
    Comments selected by numeric identity (ADR 0035), their full content
    flushed to the Attempt Archive digest-addressed, and the per-comment
    records plus the set digest recorded in the Run Ledger — before the
    ledger transaction the Claim depends on. A declared but empty set
    still records its set row, so finalisation tells "nothing pinned"
    from "nothing declared". Raises where the read-back fails, so the
    caller releases the Claim like any other read-back failure.
    """
    from coding_agent.inputs.comments import (
        comments_archive_blob,
        pin_trusted_comments,
        select_trusted_comments,
    )
    from coding_agent.operator import archive as attempt_archives

    comments = inputs.list_comments(number, input_type)
    # A GitLab tracker has no repository owner (§5.1): no comment is
    # trusted as the owner's, so ``owner_id`` stays ``None`` and the
    # owner lookup -- which the GitLab tracker always refuses -- is
    # never made. Only the issue author and the Agent Identity are
    # trusted there (§7.4).
    owner_id: int | None = (
        None if _is_gitlab_tracker(inputs) else inputs.fetch_repository_owner_id()
    )
    selected = select_trusted_comments(
        comments,
        issue_author_id=issue_author_id,
        owner_id=owner_id,
        agent_id=agent_id,
        agent_login=agent_login,
    )
    pinned = pin_trusted_comments(selected)
    try:
        archive_dir = ledger.archive_dir_for(attempt)
    except Exception:
        archive_dir = None
    if archive_dir is not None:
        attempt_archives.store_content_blobs(
            archive_dir, comments_archive_blob(pinned)
        )
    ledger.record_pinned_comments(
        attempt,
        pinned,
        issue_author_id=issue_author_id,
        owner_id=owner_id,
        agent_id=agent_id,
    )
    return tuple(pinned)


def pin_claim_linked_issue(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    *,
    attempt: str,
    readback: TrackedInput,
    agent_id: int | None,
    issue_workflow_ids: Collection[str],
    relay_issue_number: int | None,
    issue_tracker: IssueTrackerPort | None = None,
) -> LinkedIssuePin:
    """Resolve, archive and record the linked issue of a pull request (§7.2).

    Runs only for a pull-request Claim whose Workflow declares
    ``input.linked-issue``: the issue is resolved from the first
    applying source and read once through the Issue Tracker port
    (``issue_tracker`` where threaded, else the Claim's ``inputs`` —
    the one-object GitHub arrangement), while closing references come
    through the Code Host port (ADR 0038, ADR 0046). A present pin's
    full content is flushed to the Attempt Archive digest-addressed
    and the resolution recorded in the Run Ledger. Port-read failures
    resolve to an absent pin inside :func:`resolve_linked_issue`;
    this function itself raises only where archiving or recording
    fails, and the caller folds that into an absent pin too — the
    Claim never fails for the linked issue.
    """
    from coding_agent.inputs.linked_issue import (
        linked_issue_archive_blob,
        resolve_linked_issue,
    )
    from coding_agent.operator import archive as attempt_archives

    # The one-object arrangement passes the Claim's ``inputs`` port, which
    # also serves ``fetch_input``; the type narrows to the tracker port
    # the read goes through (ADR 0038).
    tracker: IssueTrackerPort = cast(
        IssueTrackerPort, issue_tracker if issue_tracker is not None else inputs
    )
    pin = resolve_linked_issue(
        tracker=tracker,
        code_host=code_host,
        pull_request_number=readback.number,
        pull_request_body=readback.body,
        pull_request_author_id=readback.author_id,
        agent_id=agent_id,
        issue_workflow_ids=issue_workflow_ids,
        relay_issue_number=relay_issue_number,
    )
    try:
        archive_dir = ledger.archive_dir_for(attempt)
    except Exception:
        archive_dir = None
    if archive_dir is not None:
        attempt_archives.store_content_blobs(
            archive_dir, linked_issue_archive_blob(pin)
        )
    ledger.record_pinned_linked_issue(attempt, pin)
    return pin


def pin_claim_linked_issue_comments(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    *,
    attempt: str,
    readback: TrackedInput,
    agent_id: int | None,
    agent_login: str = "",
    issue_workflow_ids: Collection[str],
    relay_issue_number: int | None,
    issue_tracker: IssueTrackerPort | None = None,
) -> tuple[LinkedIssuePin, LinkedIssueCommentsPin]:
    """Resolve the linked issue once and pin its Trusted Comments (§7.4).

    Runs only for a pull-request Claim whose Workflow declares
    ``input.linked-issue.comments`` (ADR 0052). The linked issue is
    resolved exactly as :func:`pin_claim_linked_issue` resolves it —
    once, from the first applying source — and only where a present
    issue was pinned are its comments read once through the Issue
    Tracker port (``issue_tracker`` where threaded, else ``inputs``)
    and selected exactly as ``input.comments`` selects them (ADR
    0035): by numeric id against the linked issue's author (retained
    from the same fetch), the repository owner through the tracker
    (``None`` on a GitLab tracker) and the tracker's Agent Identity.
    The available set is archived and recorded atomically as a whole;
    re-pinning the same Attempt returns the stored snapshot with no
    re-read. Every read failure folds into an unavailable pin with
    its reason — the Claim never fails for these reads.
    """
    from coding_agent.inputs.comments import (
        pin_trusted_comments,
        select_trusted_comments,
    )
    from coding_agent.inputs.linked_issue import (
        LinkedIssueCommentsAbsentReason,
        linked_issue_comments_archive_blob,
        pin_linked_issue_comments,
        unavailable_linked_issue_comments,
    )
    from coding_agent.operator import archive as attempt_archives

    stored_comments = ledger.get_pinned_linked_issue_comments(attempt)
    if stored_comments is not None:
        stored_issue = ledger.get_pinned_linked_issue(attempt)
        if stored_issue is not None:
            return stored_issue, stored_comments

    tracker: IssueTrackerPort = cast(
        IssueTrackerPort, issue_tracker if issue_tracker is not None else inputs
    )
    issue_author_id: int | None = None
    owner_id: int | None = None
    tracker_agent_id: int | None = agent_id
    tracker_agent_login = agent_login
    try:
        tracker_agent_id = tracker.agent_id
    except Exception:
        pass
    try:
        tracker_agent_login = tracker.agent_login
    except Exception:
        pass

    pin = pin_claim_linked_issue(
        inputs,
        code_host,
        ledger,
        attempt=attempt,
        readback=readback,
        agent_id=agent_id,
        issue_workflow_ids=issue_workflow_ids,
        relay_issue_number=relay_issue_number,
        issue_tracker=issue_tracker,
    )
    issue_author_id = pin.author_id
    if not pin.present or pin.issue_number is None:
        reason: LinkedIssueCommentsAbsentReason = pin.absent_reason or "none"
        comments_pin = unavailable_linked_issue_comments(
            reason,
            issue_author_id=issue_author_id,
            agent_id=tracker_agent_id,
        )
    elif _is_jira_tracker(tracker):
        # ADR 0035 forbids login trust and a Jira tracker has no
        # numeric identity (opaque ``accountId``): the comments cannot
        # be trusted, and must not read as a false empty list.
        comments_pin = unavailable_linked_issue_comments(
            "identity-unavailable",
            issue_number=pin.issue_number,
            issue_author_id=issue_author_id,
            agent_id=tracker_agent_id,
        )
    else:
        try:
            live_comments = tracker.list_comments(pin.issue_number, "issue")
            owner_id = (
                None
                if _is_gitlab_tracker(tracker)
                else tracker.fetch_repository_owner_id()
            )
            selected = select_trusted_comments(
                live_comments,
                issue_author_id=issue_author_id,
                owner_id=owner_id,
                agent_id=tracker_agent_id,
                agent_login=tracker_agent_login,
            )
            comments_pin = pin_linked_issue_comments(
                pin_trusted_comments(selected),
                issue_number=pin.issue_number,
                issue_author_id=issue_author_id,
                owner_id=owner_id,
                agent_id=tracker_agent_id,
            )
        except Exception:
            comments_pin = unavailable_linked_issue_comments(
                "comments-unreadable",
                issue_number=pin.issue_number,
                issue_author_id=issue_author_id,
                owner_id=owner_id,
                agent_id=tracker_agent_id,
            )
    if comments_pin.present:
        try:
            archive_dir = ledger.archive_dir_for(attempt)
        except Exception:
            archive_dir = None
        if archive_dir is not None:
            attempt_archives.store_content_blobs(
                archive_dir, linked_issue_comments_archive_blob(comments_pin)
            )
    comments_pin = ledger.record_pinned_linked_issue_comments(attempt, comments_pin)
    return pin, comments_pin


def attempt_claim(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    config: ClaimConfig,
    candidate: TrackedInput,
    *,
    identity_mode: IdentityMode,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    merge_base_resolver: Callable[[str, str], str] | None = None,
    priority_request_id: str | None = None,
    issue_tracker: IssueTrackerPort | None = None,
) -> ConfirmedClaim | ReleasedClaim | None:
    """Claim one candidate: intent, assign, comment, read back, pin (§6.2).

    The Attempt Archive holds the digest-addressed content blobs before the
    ledger transaction the Claim depends on, so a crash before or after
    archive durability never leaves a confirmed Claim referencing missing or
    unflushed content; orphaned unreferenced files are permitted. The Attempt
    row opens in the transaction of the Intake check, before the assignment
    is made, so recovery can always release it. A failed read-back — or a
    lost race, where another Claim Comment wins — deletes the Worker's own
    Claim Comment, removes the assignment only when no other Claim is in
    force, and records the Claim ``released``.

    Where ``priority_request_id`` carries a ``next issue N`` command, the
    Claim settles it at the boundary: a confirmed Claim completes the
    priority, a failed read-back releases it ``not_fulfilled``, both in
    the same write transaction as the lifecycle write. Intake closed
    (``None``) never resolves the priority — it stays ``accepted`` and is
    never used to reopen Intake.

    A thin Selection-lane wrapper around :func:`execute_claim`: the lane
    supplies the Selection Label authorisation evidence, the Selection
    read-back revalidation and the Selection pin finish (merge-base
    resolution for pull-request inputs); the core owns the ordered
    ledger-plus-tracker sequence.
    """

    def revalidate(
        readback: TrackedInput, attempt: str, own_comment_id: int
    ) -> tuple[str | None, LabeledEvent | None]:
        return _readback_failure(
            inputs,
            code_host,
            ledger,
            config,
            readback,
            attempt=attempt,
            own_comment_id=own_comment_id,
            identity_mode=identity_mode,
        )

    def finish_pin(
        readback: TrackedInput, event: LabeledEvent | None, base_tip: str
    ) -> PinnedInput:
        merge_base: str | None = None
        ci_result: str | None = None
        ci_sha: str | None = None
        if readback.input_type == "pull-request":
            if readback.head_sha is None:
                raise _ClaimPinFailure("head-missing")
            if merge_base_resolver is None:
                raise ValueError("a pull-request Claim needs a merge-base resolver")
            merge_base = merge_base_resolver(readback.head_sha, base_tip)
            if config.ci_status is not None:
                from coding_agent.runtime.ci_status import read_ci_result

                ci_sha = readback.head_sha
                try:
                    ci_result, _ = read_ci_result(
                        host=code_host,
                        head_sha=readback.head_sha,
                        exclude=tuple(config.ci_exclude),
                    )
                except Exception as exc:
                    raise _ClaimPinFailure("ci-status-unavailable") from exc
                if ci_result not in config.ci_status:
                    raise _ClaimPinFailure("ci-status")
        pin = pin_from_readback(
            readback,
            workflow_id=config.workflow_id,
            base_tip=base_tip,
            merge_base=merge_base,
            selection_actor=event.actor_login if event is not None else None,
            selection_actor_id=event.actor_id if event is not None else None,
            selection_actor_type=event.actor_type if event is not None else None,
            selection_actor_at=event.created_at if event is not None else None,
            identity_mode=identity_mode,
        )
        if ci_result is not None:
            from dataclasses import replace

            pin = replace(pin, ci_status_result=ci_result, ci_status_sha=ci_sha)
        return pin

    return execute_claim(
        inputs,
        code_host,
        ledger,
        candidate=candidate,
        content=config,
        workflow_id=config.workflow_id,
        agent_login=config.agent_login,
        agent_id=config.agent_id,
        effective_configuration=config.effective_configuration,
        base_branch=config.base_branch,
        known_branches=known_branches,
        known_markers=known_markers,
        priority_request_id=priority_request_id,
        revalidate=revalidate,
        finish_pin=finish_pin,
        issue_tracker=issue_tracker,
    )


def _readback_failure(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    config: ClaimConfig,
    readback: TrackedInput,
    *,
    attempt: str,
    own_comment_id: int,
    identity_mode: IdentityMode,
) -> tuple[str | None, LabeledEvent | None]:
    """The Claim read-back verdict and the checked label event (§6.2).

    Checks the accepted read-back: the input is open; the Selection Label
    is present and authorised; no other assignee; the Worker's own Claim
    Comment is winning; every guard and filter of §5. Returns the failure
    reason (``None`` where the Claim holds) together with the label event
    the authorisation test checked, so the pin records the same evidence
    the validation accepted.
    """
    if not readback.is_open:
        return ("closed", None)
    if readback.input_type == "pull-request" and readback.merged:
        return ("merged", None)
    if config.selection_label not in readback.labels:
        return ("selection-label", None)
    try:
        event = inputs.read_labeled_event(
            readback.number, readback.input_type, config.selection_label
        )
    except (CredentialFailure, PermissionRefusal):
        raise
    except HostFailure:
        return ("label-authorisation", None)
    if not _selection_authorised(inputs, event, config, identity_mode):
        return ("label-authorisation", event)
    jira_account = getattr(inputs, "account_id", None)
    if isinstance(jira_account, str):
        others = tuple(
            entry for entry in readback.assignees if entry != jira_account
        )
        if others:
            return ("assigned", event)
        if jira_account not in readback.assignees:
            return ("assignment-missing", event)
    else:
        others = tuple(
            login for login in readback.assignees if login != config.agent_login
        )
        if others:
            return ("assigned", event)
        if config.agent_login not in readback.assignees:
            return ("assignment-missing", event)
    readback_agent_id = (
        config.agent_id if config.agent_id is not None else inputs.agent_id
    )
    winner = winning_claim(
        inputs.list_comments(readback.number, readback.input_type),
        ledger,
        readback_agent_id,
        inputs.format_marker,
    )
    if winner is None or winner.comment_id != own_comment_id:
        return ("claim-lost", event)
    agent_pr_open = False
    if config.input_type == "issue" and config.skip_open_agent_pr:
        agent_pr_open = (
            open_agent_pr_for_issue(
                code_host.list_open_pull_requests(),
                readback.number,
                workflow_id=config.workflow_id,
                agent_login=config.agent_login,
                agent_id=config.agent_id,
                target_repo=code_host.target_repo,
            )
            is not None
        )
    guard_assignees: tuple[str, ...]
    if isinstance(jira_account, str):
        guard_assignees = tuple(
            entry for entry in readback.assignees if entry != jira_account
        )
    else:
        guard_assignees = tuple(
            login for login in readback.assignees if login != config.agent_login
        )
    guard = exclusion_reason(
        replace(
            readback,
            assignees=guard_assignees,
        ),
        selection_label=config.selection_label,
        label_authorised=True,
        blocker_open=inputs.has_open_blocker(
            readback.number,
            readback.input_type,
            description_blockers=config.description_blockers,
        ),
        claim_in_force=False,
        target_repo=inputs.target_repo,
        agent_pr_open=agent_pr_open,
        require_all=config.require_all,
        require_any=config.require_any,
        exclude=config.exclude,
        drafts=config.drafts,
    )
    if guard is not None:
        return (guard, event)
    if (
        config.input_type == "pull-request"
        and readback.input_type == "pull-request"
        and config.ci_status is not None
    ):
        from coding_agent.runtime.ci_status import read_ci_result

        head_sha = readback.head_sha
        if not head_sha:
            ci_result: str | None = "none"
        else:
            try:
                ci_result, _ = read_ci_result(
                    host=code_host,
                    head_sha=head_sha,
                    exclude=tuple(config.ci_exclude),
                )
            except Exception:
                return ("ci-status-unavailable", event)
        if ci_result not in config.ci_status:
            return ("ci-status", event)
    _ = attempt
    return (None, event)


def priority_issue_and_request(
    priority: CommandRecord | int | None,
) -> tuple[int | None, str | None]:
    """Split a sweep priority into its issue and settling request id.

    A bare int only reorders (no command settles); a ``CommandRecord``
    also settles at the Claim boundary. A malformed record reads as an
    invalid issue with its request id, so the sweep resolves it.
    """
    if priority is None:
        return (None, None)
    if isinstance(priority, bool):
        return (0, None)
    if isinstance(priority, int):
        return (priority, None)
    raw_issue = priority.arguments.get("issue")
    try:
        issue = int(str(raw_issue)) if not isinstance(raw_issue, bool) else 0
    except (TypeError, ValueError):
        issue = 0
    return (issue, priority.request_id)


def sweep_and_claim(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    config: ClaimConfig,
    *,
    priority: CommandRecord | int | None = None,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    merge_base_resolver: Callable[[str, str], str] | None = None,
    pickup: PickupConfig | None = None,
    relay: RelayConfig | None = None,
    relay_diagnose: RelayDiagnostic | None = None,
    resume: ResumeConfig | None = None,
    resume_diagnose: ResumeDiagnostic | None = None,
    issue_tracker: IssueTrackerPort | None = None,
) -> ConfirmedClaim | ReleasedClaim | None:
    """Run one Selection-and-Claim sweep: the first confirmed Claim wins (§5–§6).

    Candidates are tried in contract §5.4 order. A ``priority``
    (``next issue N``) is tried first under the same guards (§5.4); where
    the priority carries its command record the sweep also settles it at
    the Claim boundary — ``completed`` on a confirmed Claim,
    ``not_fulfilled`` where N is absent, guarded or released by its
    read-back — and the sweep continues in normal order. Intake closed
    opens no Claim and leaves the priority ``accepted``. ``None`` where
    no candidate is selectable. Selection writes nothing: an excluded
    candidate is left untouched.

    Where ``pickup`` carries the Workflow's Round Handoff pickup
    configuration, the Pickup Label is tried ahead of the Selection
    Label (§8): the first pickup-eligible offer is claimed and confirmed
    before any selection candidate is considered. The pickup import stays
    lazy so this module never cycles with the pickup lane.

    Where ``relay`` carries the Workflow's Relay Label, the Relay lane runs
    next (§22): lane order is Pickup Label, Relay Label, Selection Label. A
    valid Relay wins over a Selection Label on the same issue; an invalid
    signal is reported through ``relay_diagnose`` with no Claim and no write,
    and intake falls through to the Selection lane.

    Where ``resume`` carries the Workflow's CI Resume parameters, the
    Resume Label is tried ahead of the Selection Label (§23): the first
    resume-eligible offer is claimed and confirmed before any selection
    candidate is considered. The resume import stays lazy so this module
    never cycles with the resume lane.
    """
    identity_mode: IdentityMode
    if _is_gitlab_tracker(inputs) or _is_jira_tracker(inputs):
        # Dedicated-only trackers (§5.1): no repository-owner identity
        # exists to detect a mode against, and no YAML key selects one.
        identity_mode = "dedicated"
    else:
        try:
            owner_id = inputs.fetch_repository_owner_id()
            agent = inputs.fetch_agent_identity()
            identity_mode = detect_identity_mode(agent.account_id, owner_id)
        except NotImplementedError:
            identity_mode = "dedicated"
        except Exception:
            return None
    if pickup is not None:
        from coding_agent.inputs.pickup import sweep_pickup

        claimed = sweep_pickup(
            inputs,
            code_host,
            ledger,
            config,
            pickup,
            identity_mode=identity_mode,
            priority=priority,
            known_branches=known_branches,
            known_markers=known_markers,
        )
        if claimed is not None:
            return claimed
    if relay is not None:
        from coding_agent.inputs.relay import sweep_relay

        relayed = sweep_relay(
            inputs,
            code_host,
            ledger,
            config,
            relay,
            identity_mode=identity_mode,
            priority=priority,
            known_branches=known_branches,
            known_markers=known_markers,
            merge_base_resolver=merge_base_resolver,
            diagnose=relay_diagnose,
            issue_tracker=issue_tracker,
        )
        if relayed is not None:
            return relayed
    if resume is not None:
        from coding_agent.inputs.resume import sweep_resume

        resumed = sweep_resume(
            inputs,
            code_host,
            ledger,
            config,
            resume,
            identity_mode=identity_mode,
            priority=priority,
            known_branches=known_branches,
            known_markers=known_markers,
            merge_base_resolver=merge_base_resolver,
            diagnose=resume_diagnose,
            issue_tracker=issue_tracker,
        )
        if resumed is not None:
            return resumed
    if config.input_type == "issue":
        listed = inputs.list_issue_candidates(config.selection_label)
    else:
        listed = inputs.list_pull_request_candidates(config.selection_label)
    ordered = sort_inputs(listed)
    priority_issue, priority_request_id = priority_issue_and_request(priority)
    if priority_issue is not None:
        if priority_issue < 1:
            if priority_request_id is not None:
                ledger.resolve_next_command(
                    priority_request_id,
                    ACK_NOT_FULFILLED,
                    detail="priority not fulfilled: invalid issue",
                )
        else:
            by_number = {candidate.number: candidate for candidate in ordered}
            candidate = by_number.get(priority_issue)
            if candidate is None:
                if priority_request_id is not None:
                    ledger.resolve_next_command(
                        priority_request_id,
                        ACK_NOT_FULFILLED,
                        detail=(
                            f"priority for #{priority_issue} not fulfilled:"
                            " issue is not a candidate"
                        ),
                    )
            else:
                guard = _guard_reason(
                    inputs,
                    code_host,
                    ledger,
                    config,
                    candidate,
                    identity_mode=identity_mode,
                )
                if guard is not None:
                    if priority_request_id is not None:
                        ledger.resolve_next_command(
                            priority_request_id,
                            ACK_NOT_FULFILLED,
                            detail=(
                                f"priority for #{priority_issue} not fulfilled:"
                                f" {guard}"
                            ),
                        )
                    ordered = [
                        other
                        for other in ordered
                        if other.number != priority_issue
                    ]
                else:
                    claimed = attempt_claim(
                        inputs,
                        code_host,
                        ledger,
                        config,
                        candidate,
                        identity_mode=identity_mode,
                        known_branches=known_branches,
                        known_markers=known_markers,
                        merge_base_resolver=merge_base_resolver,
                        priority_request_id=priority_request_id,
                        issue_tracker=issue_tracker,
                    )
                    if isinstance(claimed, ConfirmedClaim):
                        return claimed
                    if claimed is None:
                        # Intake closed before the Attempt row could open:
                        # the priority stays pending and never reopens
                        # Intake, so the sweep opens nothing.
                        return None
                    ordered = [
                        other
                        for other in ordered
                        if other.number != priority_issue
                    ]
    from coding_agent.inputs.queue import iter_selection_eligible

    eligible = iter_selection_eligible(
        inputs,
        code_host,
        ledger,
        config,
        identity_mode=identity_mode,
    )
    for candidate in eligible:
        if priority_issue is not None and candidate.number == priority_issue:
            continue
        claimed = attempt_claim(
            inputs,
            code_host,
            ledger,
            config,
            candidate,
            identity_mode=identity_mode,
            known_branches=known_branches,
            known_markers=known_markers,
            merge_base_resolver=merge_base_resolver,
            issue_tracker=issue_tracker,
        )
        if isinstance(claimed, ConfirmedClaim):
            return claimed
    return None


def recover_unconfirmed_claim(
    inputs: InputPort,
    ledger: ClaimLedger,
    attempt: str,
    number: int,
    input_type: InputType,
) -> None:
    """Settle an unconfirmed Claim found at restart (REC-10) (§16.2).

    A Claim intent or assignment whose read-back never happened, or
    happened and lost, is not an Attempt: the recovery deletes the Worker's
    own Claim Comment by key, removes the assignment if no other Claim is
    in force, and marks the record ``released`` — the shared path with the
    live read-back failure above.

    The owned comment is the id the ledger's Claim receipt carries, so a
    restart never deletes another Worker's Claim Comment with the same
    Attempt id. Where the ledger carries no receipt, release proves
    ownership from the intent's per-Claim token instead (#966): the
    marker alone never identifies the note, and legacy or unreadable
    evidence fails closed for operator cleanup.
    """
    owned_id = _claim_comment_remote_id(ledger, attempt)
    release_claim(
        inputs,
        ledger,
        attempt,
        number,
        input_type,
        owned_id,
    )


def input_author_matches_comment(
    inputs: InputPort, comment: InputComment
) -> bool:
    """Whether a comment is authored by the Agent Identity (§14)."""
    if inputs.agent_id is not None:
        return comment.author_id == inputs.agent_id
    return comment.author_login == inputs.agent_login


def parsed_attempt_numbers(attempt_ids: Iterable[str]) -> list[tuple[str, int, int]]:
    """Parse ledger Attempt ids for numbering repair (REC-22) (§16.5)."""
    from coding_agent.attempt_id import AttemptId

    parsed: list[tuple[str, int, int]] = []
    for raw in attempt_ids:
        attempt = AttemptId.try_parse(raw)
        if attempt is not None and attempt.workflow is not None:
            parsed.append((attempt.workflow, attempt.input_number, attempt.sequence))
    return parsed
