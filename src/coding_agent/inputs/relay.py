"""Relay intake: claim a relayed target ahead of the Selection Label (§22).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §22 (one issue
Workflow passes a Target Issue — or its delivery pull request — to another
Workflow of the same Workflow Configuration through the receiver's Relay
Label), §5.2/§6 (the lane order and the Claim sequence: intent, assignment,
Claim Comment, read-back, pin).

The lane order is Pickup Label, then Relay Label, then CI Resume, then
Selection Label (Resume runs after Relay, so a pull-request Worker tries
Relay, then Resume, then Selection). An issue carrying the receiving
Workflow's Relay Label is claimed as a Relay only when the sender's Relay
record is trusted: authored by the Agent Identity's numeric id, carrying
the canonical terminal marker of its exact source Attempt, naming its
source Workflow, this receiving Workflow and this Target Issue, being the
**newest terminal comment of any Workflow** on the issue, and declared by
the receiver's own pinned Effective Configuration. A pull request carrying
the receiving Workflow's Relay Label is claimed only where the same trust
holds for the delivery pull request — the record names the source issue
and this pull request, and the receiver's ``input.ci-status`` (where
declared) admits the Input Head — with the same newest-terminal rule on
the pull request. A human cannot forge it: only the Agent Identity's
numeric author id verifies. The Relay Label alone never authorises anything.

Authorisation note: the §5.1 ``labeled``-event actor test does not apply to
this lane. The Relay Label is applied by the runtime's own terminal writes,
so its actor is the Agent Identity itself and would fail that test by
design; Relay therefore works the same under shared and dedicated identity.
The record's originating human authorisation is pinned unchanged as the
relayed Attempt's selection actor.

An invalid signal is diagnosed before model work with no Claim and no
write; the label stays on the issue for a human to remove. Where an issue
carries both the Relay Label and the Selection Label, a valid record wins;
otherwise intake falls through to the Selection lane and its actor test.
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
    execute_claim as execute_claim,  # noqa: PLC0414 -- re-exported; tests assert relay.execute_claim is claim.execute_claim
)
from coding_agent.inputs.claim import (
    priority_issue_and_request as priority_issue_and_request,  # noqa: PLC0414 -- re-exported; tests assert relay.priority_issue_and_request is claim.priority_issue_and_request
)
from coding_agent.inputs.lane import LaneConfig
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.numbering import parse_attempt_marker
from coding_agent.inputs.pinning import PinnedInput, pin_from_readback
from coding_agent.inputs.port import (
    CodeHostPort,
    InputComment,
    InputPort,
    IssueTrackerPort,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.selection import open_agent_pr_for_issue
from coding_agent.ledger.protocols import AttemptLookup, ClaimLedger
from coding_agent.operator.commands import CommandRecord
from coding_agent.runtime.relay import (
    RELAY_REASONS,
    RelayRecord,
    format_relay_rounds,
    parse_relay_block,
)
from coding_agent.workflow.effective import (
    effective_relay_bound,
    effective_relay_declared,
)

__all__ = [
    "RELAY_REASONS",
    "RelayConfig",
    "attempt_relay_claim",
    "newest_terminal_pr_relay",
    "newest_terminal_relay",
    "relay_exclusion_reason",
    "sweep_relay",
]

RelayDiagnostic = Callable[[int, str], None]
"""Receives ``(issue number, reason)`` for an invalid Relay signal (§22)."""

RelayExclusionReason = Literal[
    "relay-label",
    "relay-replaced",
    "relay-undeclared",
    "closed",
    "assigned",
    "blocker",
    "claim",
    "agent-pr",
    "require-all",
    "require-any",
    "exclude",
    "draft",
    "ci-status",
    "ci-status-unavailable",
]
"""Every reason ``relay_exclusion_reason`` can return (§22).

The first three name the Relay signal itself; the shared guard reasons read
the same as the Selection lane. The emitted values are unchanged — only the
type is named so callers and tests can pin it.
"""


@dataclass(frozen=True)
class RelayConfig(LaneConfig):
    """What one Relay sweep runs under (§22).

    ``workflow_id`` is the receiving Workflow; ``relay_label`` its resolved
    Relay Label. The shared lane fields (Agent Identity, base branch, pinned
    Effective Configuration — which also vouches for the Relays the
    Workflow receives — and startup blobs) ride the
    :class:`~coding_agent.inputs.lane.LaneConfig` base.
    """

    relay_label: str

    def __init__(
        self,
        workflow_id: str,
        relay_label: str,
        agent_login: str = "",
        agent_id: int | None = None,
        base_branch: str = "main",
        effective_configuration: Mapping[str, object] | None = None,
        prompt_texts: Mapping[str, str] | None = None,
        activation_deliveries: Mapping[str, str] | None = None,
        activation_components: Mapping[str, Mapping[str, bytes]] | None = None,
        profile_text: str | None = None,
    ) -> None:
        """The pre-tidy positional order, shared fields included (§22).

        The ``LaneConfig`` base keeps the shared fields keyword-only so the
        lane label stays positional; this constructor restores the original
        positional-or-keyword convention on top, so existing construction
        (positional, keyword, ``dataclasses.replace``) keeps working
        unchanged.
        """
        object.__setattr__(self, "workflow_id", workflow_id)
        object.__setattr__(self, "relay_label", relay_label)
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


def _valid_relay_config(config: RelayConfig) -> bool:
    return (
        isinstance(config.workflow_id, str)
        and bool(config.workflow_id)
        and isinstance(config.relay_label, str)
        and bool(config.relay_label)
    )


def newest_terminal_relay(
    comments: Sequence[InputComment],
    *,
    agent_id: int | None,
    workflow_id: str,
    relay_label: str,
    issue_number: int,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> tuple[RelayRecord, InputComment] | None:
    """The newest trusted terminal comment's Relay record for this receiver (§22).

    Scans trusted terminal comments of **any** Workflow on the issue —
    authored by the Agent Identity's numeric id and carrying the canonical
    terminal marker for their exact Attempt id. The newest such comment
    wins, so any later terminal supersedes an earlier Relay. ``None`` where
    no trusted terminal exists, the numeric identity is unknown, or the
    newest one carries no valid record naming its own source Attempt and
    Workflow, this receiving Workflow, this Relay Label and this Target
    Issue. A forged author, a malformed marker, a mismatched record or a
    newer writer's version all read as absent.
    """
    if format_marker is None:
        format_marker = format_attempt_marker
    if agent_id is None:
        return None
    best_id: int | None = None
    best: tuple[RelayRecord | None, InputComment] | None = None
    for comment in comments:
        if comment.author_id != agent_id:
            continue
        parsed = parse_attempt_marker(comment.body)
        if parsed is None:
            continue
        raw_attempt = str(parsed)
        if format_marker(terminal_marker_for(raw_attempt)) not in comment.body:
            continue
        if parsed.input_number != issue_number:
            continue
        record = parse_relay_block(comment.body)
        if record is not None and (
            record.source_attempt != raw_attempt
            or record.source_workflow != parsed.workflow
            or record.target_workflow != workflow_id
            or record.relay_label != relay_label
            or record.issue != issue_number
        ):
            record = None
        if best_id is None or comment.comment_id > best_id:
            best_id = comment.comment_id
            best = (record, comment)
    if best is None or best[0] is None:
        return None
    # An issue Relay never carries a delivery pull request.
    if best[0].pull_request is not None:
        return None
    return (best[0], best[1])


def newest_terminal_pr_relay(
    comments: Sequence[InputComment],
    *,
    agent_id: int | None,
    workflow_id: str,
    relay_label: str,
    pull_number: int,
    source_issue: int | None = None,
    format_marker: Callable[[AttemptMarker], str] | None = None,
) -> tuple[RelayRecord, InputComment] | None:
    """The newest trusted terminal comment's pull-request Relay record (§22).

    Scans trusted terminal comments of **any** Workflow on the pull
    request — authored by the Agent Identity's numeric id and carrying the
    canonical terminal marker for their exact source Attempt id. The
    newest such comment wins, so any later terminal supersedes an earlier
    Relay. ``None`` where no trusted terminal exists, the numeric
    identity is unknown, or the newest one carries no valid pull-request
    record naming its own source Attempt and Workflow, this receiving
    Workflow, this Relay Label and this pull request. The marker must
    name the sender's own input: the source issue for an `issue` sender
    (the record's `issue`), or this pull request for a `pull-request`
    sender (whose record's `issue`, where present, is the issue the
    chain started from). Where ``source_issue`` is given, the record's
    `issue` must equal it. A forged author, a malformed marker, a
    mismatched record or a newer writer's version all read as absent.
    """
    if format_marker is None:
        format_marker = format_attempt_marker
    if agent_id is None:
        return None
    best_id: int | None = None
    best: tuple[RelayRecord | None, InputComment] | None = None
    for comment in comments:
        if comment.author_id != agent_id:
            continue
        parsed = parse_attempt_marker(comment.body)
        if parsed is None:
            continue
        raw_attempt = str(parsed)
        if format_marker(terminal_marker_for(raw_attempt)) not in comment.body:
            continue
        record = parse_relay_block(comment.body)
        if record is not None and (
            record.source_attempt != raw_attempt
            or record.source_workflow != parsed.workflow
            or record.target_workflow != workflow_id
            or record.relay_label != relay_label
            or record.pull_request != pull_number
            or record.pull_request is None
            # The sender shape, by record version (#997): a v1
            # `issue` sender's marker names the source issue the record
            # carries; a v2 `pull-request` sender's marker names the
            # handed-over pull request itself (its record's `issue`,
            # where present, is the issue the chain started from, not
            # the sender's input). Never inferred from number equality:
            # GitLab issue and merge-request numbers are separate
            # sequences, so ``#N`` and ``!N`` must not be confused.
            or (
                parsed.input_number != record.issue
                if record.version == 1
                else parsed.input_number != record.pull_request
            )
            or (source_issue is not None and record.issue != source_issue)
        ):
            record = None
        if best_id is None or comment.comment_id > best_id:
            best_id = comment.comment_id
            best = (record, comment)
    if best is None or best[0] is None:
        return None
    return (best[0], best[1])


def relay_exclusion_reason(
    candidate: TrackedInput,
    *,
    record: RelayRecord | None,
    declared: bool,
    relay_label: str,
    blocker_open: bool,
    claim_in_force: bool,
    agent_pr_open: bool = False,
    require_all: Sequence[str] = (),
    require_any: Sequence[str] = (),
    exclude: Sequence[str] = (),
    ci_result: str | None = None,
    ci_unavailable: bool = False,
    ci_allowed: Sequence[str] | None = None,
    drafts: str = "exclude",
    head_sha: str | None = None,
    counter_valid: bool = True,
) -> RelayExclusionReason | None:
    """The reason ``candidate`` is ineligible for a Relay, or ``None`` (§22).

    Pure: the caller reads every guard input fresh. The Relay Label signal
    comes first (a missing label is ``relay-label``), then the record's
    currency (absent, invalid, mismatched or superseded is
    ``relay-replaced``), then the receiver's own declaration
    (``relay-undeclared``), then the shared guards. For a pull-request
    receiver the caller also passes the CI Status read with the receiver's
    ``input.ci-status`` allow-list: an unreadable CI is
    ``ci-status-unavailable`` and an unlisted result is ``ci-status``, so a
    relayed delivery pull request waits until its head settles on a listed
    result. Issue receivers pass no CI read and are never gated here.
    """
    if not candidate.is_open:
        return "closed"
    if relay_label not in candidate.labels:
        return "relay-label"
    if record is None:
        return "relay-replaced"
    if not declared:
        return "relay-undeclared"
    if not counter_valid:
        return "relay-replaced"
    # A pull-request sender's record names the head its Attempt ended
    # on; a different live head means someone else pushed after the
    # Relay, so it reads as replaced (§22, as a Resume Offer).
    if head_sha is not None and candidate.head_sha != head_sha:
        return "relay-replaced"
    if candidate.assignees:
        return "assigned"
    if blocker_open:
        return "blocker"
    if claim_in_force:
        return "claim"
    if (
        candidate.input_type == "pull-request"
        and drafts == "exclude"
        and candidate.draft
    ):
        return "draft"
    if agent_pr_open:
        return "agent-pr"
    if ci_allowed is not None:
        if ci_unavailable:
            return "ci-status-unavailable"
        if ci_result is None or ci_result not in tuple(ci_allowed):
            return "ci-status"
    labels = set(candidate.labels)
    if any(required not in labels for required in require_all):
        return "require-all"
    if require_any and not any(required in labels for required in require_any):
        return "require-any"
    if any(excluded in labels for excluded in exclude):
        return "exclude"
    return None


def _declared(relay: RelayConfig, record: RelayRecord | None) -> bool:
    if record is None:
        return False
    return effective_relay_declared(
        relay.effective_configuration, record.source_workflow, record.outcome
    )


def _counter_valid(relay: RelayConfig, record: RelayRecord | None) -> bool:
    """Whether the record carries the counter its bounded edge requires (§22).

    The counter is required only in the record that takes a declared
    bounded edge; in any other record its absence means the edge has not
    been taken in this series. A present counter was already validated
    (``1 <= used <= limit``) by the record parser, and its limit is the
    series-fixed one, so it is not compared with the deployed bound.
    """
    if record is None:
        return False
    bound = effective_relay_bound(
        relay.effective_configuration, record.source_workflow, record.outcome
    )
    if bound is None:
        return True
    return any(
        entry.source_workflow == record.source_workflow
        and entry.outcome == record.outcome
        for entry in record.rounds
    )


def _relay_ci_read(
    code_host: CodeHostPort,
    claim_config: ClaimConfig,
    readback: TrackedInput,
) -> tuple[str | None, bool, Sequence[str] | None]:
    """The CI read for a pull-request Relay guard (§22, ADR 0040).

    Returns ``(result, unavailable, allowed)``: ``allowed`` is the
    receiver's ``input.ci-status`` allow-list, ``None`` where the lane is
    not CI-gated (an issue receiver, or a pull-request receiver without the
    filter). ``unavailable`` where the CI read failed; the caller turns it
    into ``ci-status-unavailable``.
    """
    if claim_config.input_type != "pull-request" or claim_config.ci_status is None:
        return None, False, None
    allowed = claim_config.ci_status
    head_sha = readback.head_sha
    if not head_sha:
        return "none", False, allowed
    try:
        from coding_agent.runtime.ci_status import read_ci_result

        result, _ = read_ci_result(
            host=code_host, head_sha=head_sha, exclude=tuple(claim_config.ci_exclude)
        )
    except Exception:
        return None, True, allowed
    return result, False, allowed


def _relay_guard_reason(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    claim_config: ClaimConfig,
    relay: RelayConfig,
    readback: TrackedInput,
    record: RelayRecord | None,
    *,
    agent_id: int | None,
    exclude_comment_id: int | None = None,
    open_pull_requests: Sequence[TrackedInput] | None = None,
) -> str | None:
    """The Relay-lane guard reason for ``readback``, read fresh (§22).

    The intake sweep passes the listed candidate; the Claim read-back
    passes the accepted read-back, so the receiving Workflow's filters
    never describe a different observation from the pin. A pull-request
    receiver additionally gates on its ``input.ci-status`` allow-list, so
    a freshly relayed delivery pull request waits until CI settles on a
    listed result.

    ``exclude_comment_id`` is not ``None`` only at the Claim read-back
    (``lane_readback_failure`` passes the Worker's own comment id there):
    the winner check has already disposed of the Claim race, so any other
    in-force comment is a higher-id loser and must not trip ``claim``
    here. At intake (``exclude_comment_id is None``) an in-force comment
    still excludes.
    """
    comments = inputs.list_comments(readback.number, readback.input_type)
    in_force = [
        comment
        for comment in in_force_claim_comments(
            comments, ledger, agent_id, inputs.format_marker
        )
        if comment.comment_id != exclude_comment_id
    ]
    agent_pr_open = False
    if claim_config.input_type == "issue" and claim_config.skip_open_agent_pr:
        agent_pr_open = (
            open_agent_pr_for_issue(
                open_pull_requests
                if open_pull_requests is not None
                else code_host.list_open_pull_requests(),
                readback.number,
                workflow_id=claim_config.workflow_id,
                agent_login=claim_config.agent_login,
                agent_id=claim_config.agent_id,
                target_repo=code_host.target_repo,
            )
            is not None
        )
    ci_result, ci_unavailable, ci_allowed = _relay_ci_read(
        code_host, claim_config, readback
    )
    effective = replace(
        readback,
        assignees=tuple(
            login for login in readback.assignees if login != relay.agent_login
        ),
    )
    return relay_exclusion_reason(
        effective,
        record=record,
        declared=_declared(relay, record),
        relay_label=relay.relay_label,
        blocker_open=inputs.has_open_blocker(
            readback.number,
            readback.input_type,
            description_blockers=claim_config.description_blockers,
        ),
        claim_in_force=bool(in_force) and exclude_comment_id is None,
        agent_pr_open=agent_pr_open,
        require_all=claim_config.require_all,
        require_any=claim_config.require_any,
        exclude=claim_config.exclude,
        ci_result=ci_result,
        ci_unavailable=ci_unavailable,
        ci_allowed=ci_allowed,
        drafts=claim_config.drafts,
        head_sha=record.head_sha if record is not None else None,
        counter_valid=_counter_valid(relay, record),
    )


def _relay_readback_failure(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    claim_config: ClaimConfig,
    relay: RelayConfig,
    readback: TrackedInput,
    *,
    record: RelayRecord,
    source_comment_id: int,
    own_comment_id: int,
    agent_id: int | None,
) -> tuple[str | None, None]:
    """The Relay Claim read-back verdict (§22, §6.2).

    Checks the accepted read-back and revalidates the same source: the
    newest trusted terminal comment of any Workflow must still be the
    relayed source comment. A superseded source, a removed Relay Label or
    a lost race releases the Claim — never model work on a stale signal.
    """

    def validate_source(
        comments: Sequence[InputComment], source_agent_id: int | None
    ) -> str | None:
        if readback.input_type == "pull-request":
            current = newest_terminal_pr_relay(
                comments,
                agent_id=source_agent_id,
                workflow_id=relay.workflow_id,
                relay_label=relay.relay_label,
                pull_number=readback.number,
                format_marker=inputs.format_marker,
            )
        else:
            current = newest_terminal_relay(
                comments,
                agent_id=source_agent_id,
                workflow_id=relay.workflow_id,
                relay_label=relay.relay_label,
                issue_number=readback.number,
                format_marker=inputs.format_marker,
            )
        if (
            current is None
            or current[0] != record
            or current[1].comment_id != source_comment_id
        ):
            return "relay-replaced"
        return None

    def guard_reason(exclude_comment_id: int | None) -> str | None:
        return _relay_guard_reason(
            inputs,
            code_host,
            ledger,
            claim_config,
            relay,
            readback,
            record,
            agent_id=agent_id,
            exclude_comment_id=exclude_comment_id,
        )

    failure = lane_readback_failure(
        inputs,
        ledger,
        readback,
        lane_label=relay.relay_label,
        lane_reason="relay-label",
        agent_login=relay.agent_login,
        agent_id=agent_id,
        own_comment_id=own_comment_id,
        validate_source=validate_source,
        guard_reason=guard_reason,
        allowed_guard_reasons=(
            "blocker",
            "agent-pr",
            "require-all",
            "require-any",
            "exclude",
            "draft",
            "ci-status",
            "ci-status-unavailable",
        ),
    )
    return (failure, None)


def attempt_relay_claim(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    claim_config: ClaimConfig,
    relay: RelayConfig,
    candidate: TrackedInput,
    *,
    identity_mode: IdentityMode,
    record: RelayRecord,
    source_comment: InputComment,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    merge_base_resolver: Callable[[str, str], str] | None = None,
    priority_request_id: str | None = None,
    issue_tracker: IssueTrackerPort | None = None,
) -> ConfirmedClaim | ReleasedClaim | None:
    """Claim one relayed candidate: intent, assign, comment, revalidate, pin (§22, §6.2).

    A thin Relay-lane wrapper around :func:`coding_agent.inputs.claim.execute_claim`:
    the lane supplies the source-comment revalidation and the pin finish
    (the record's originating human authorisation as the selection actor,
    the source Attempt id as the relay source); the core owns the ordered
    ledger-plus-tracker sequence. A pull-request Relay resolves the merge
    base and pins the CI Status like Selection, so the relayed Attempt
    records the head it claimed.
    """
    claim_agent_id = (
        relay.agent_id if relay.agent_id is not None else inputs.agent_id
    )

    def revalidate(
        readback: TrackedInput, attempt: str, own_comment_id: int
    ) -> tuple[str | None, None]:
        return _relay_readback_failure(
            inputs,
            code_host,
            ledger,
            claim_config,
            relay,
            readback,
            record=record,
            source_comment_id=source_comment.comment_id,
            own_comment_id=own_comment_id,
            agent_id=claim_agent_id,
        )

    def finish_pin(
        readback: TrackedInput, _event: LabeledEvent | None, base_tip: str
    ) -> PinnedInput:
        from coding_agent.inputs.claim import _ClaimPinFailure as _PinFailure

        merge_base: str | None = None
        ci_result: str | None = None
        ci_sha: str | None = None
        if readback.input_type == "pull-request":
            if readback.head_sha is None:
                raise _PinFailure("head-missing")
            if merge_base_resolver is None:
                raise ValueError("a pull-request Claim needs a merge-base resolver")
            merge_base = merge_base_resolver(readback.head_sha, base_tip)
            if claim_config.ci_status is not None:
                from coding_agent.runtime.ci_status import read_ci_result

                ci_sha = readback.head_sha
                try:
                    ci_result, _ = read_ci_result(
                        host=code_host,
                        head_sha=readback.head_sha,
                        exclude=tuple(claim_config.ci_exclude),
                    )
                except Exception as exc:
                    raise _PinFailure("ci-status-unavailable") from exc
                if ci_result not in claim_config.ci_status:
                    raise _PinFailure("ci-status")
        pin = pin_from_readback(
            readback,
            workflow_id=relay.workflow_id,
            base_tip=base_tip,
            merge_base=merge_base,
            selection_actor=record.origin.actor,
            selection_actor_id=record.origin.actor_id,
            selection_actor_type=record.origin.actor_type or None,
            selection_actor_at=record.origin.actor_at or None,
            identity_mode=identity_mode,
        )
        if ci_result is not None:
            pin = replace(pin, ci_status_result=ci_result, ci_status_sha=ci_sha)
        rounds = format_relay_rounds(record.rounds) if record.rounds else None
        return replace(
            pin,
            relay_source_attempt=record.source_attempt,
            relay_rounds=rounds,
            relay_note=record.note,
            # A pull-request receiver pins the issue the record names
            # (#917): it is the only carrier that reaches a later hop
            # whose Worker holds a different ledger. A record without an
            # issue — a chain that started from a human-selected pull
            # request — pins nothing.
            relay_source_issue=(
                record.issue if readback.input_type == "pull-request" else None
            ),
        )

    return execute_claim(
        inputs,
        code_host,
        ledger,
        candidate=candidate,
        content=claim_config,
        workflow_id=relay.workflow_id,
        agent_login=relay.agent_login,
        agent_id=relay.agent_id,
        effective_configuration=relay.effective_configuration,
        base_branch=relay.base_branch,
        known_branches=known_branches,
        known_markers=known_markers,
        priority_request_id=priority_request_id,
        revalidate=revalidate,
        finish_pin=finish_pin,
        issue_tracker=issue_tracker,
        # The validated Relay record names the source issue (ADR 0046,
        # §7.4 source 1); an issue-less v2 record names none and the
        # marker/closing-reference sources still apply.
        relay_issue_number=record.issue,
    )


def sweep_relay(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: ClaimLedger,
    claim_config: ClaimConfig,
    relay: RelayConfig,
    *,
    identity_mode: IdentityMode,
    priority: CommandRecord | int | None = None,
    known_branches: Iterable[str] = (),
    known_markers: Iterable[str] = (),
    merge_base_resolver: Callable[[str, str], str] | None = None,
    diagnose: RelayDiagnostic | None = None,
    issue_tracker: IssueTrackerPort | None = None,
) -> ConfirmedClaim | None:
    """Run one Relay sweep: the first eligible Relay wins (§22).

    Issue candidates (for an ``issue`` receiver) or pull-request candidates
    (for a ``pull-request`` receiver) carrying the Relay Label are tried in
    contract §5.4 order under the Relay-lane guards; the first eligible
    Relay is claimed and confirmed. ``None`` where nothing is
    Relay-eligible — the caller falls through to the next lane. A released
    Claim (a source superseded between sweep and read-back) is retried on
    the next candidate like the issue lane, so one stale handover never
    blocks another. An invalid
    signal (``relay-replaced``, ``relay-undeclared``) is reported through
    ``diagnose`` before any model work, with no Claim and no write; the
    label stays untouched. A pull-request candidate whose CI has not
    settled on the receiver's ``input.ci-status`` list is skipped silently,
    like Selection.
    """
    if not _valid_relay_config(relay):
        return None
    if claim_config.input_type not in ("issue", "pull-request"):
        return None
    from coding_agent.inputs.queue import iter_relay_eligible

    priority_issue, priority_request_id = priority_issue_and_request(priority)
    try:
        eligible = iter_relay_eligible(
            inputs,
            code_host,
            ledger,
            claim_config,
            relay,
            identity_mode=identity_mode,
            on_ineligible=diagnose,
        )
    except Exception:
        # A pull-request receiver skips a listing failure with no Claim and
        # no write; an issue receiver lets it propagate. Preserve both by
        # swallowing only for the receiver that swallowed before.
        if claim_config.input_type == "pull-request":
            return None
        raise
    for candidate, record, source_comment in eligible:
        claimed = attempt_relay_claim(
            inputs,
            code_host,
            ledger,
            claim_config,
            relay,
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
        if isinstance(claimed, ConfirmedClaim):
            return claimed
        if claimed is None:
            return None
    return None

