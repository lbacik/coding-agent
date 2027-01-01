"""Step-workflow finalisation: the terminal comment, end labels and write-once outcome.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §15 (the
Terminal Outcome set; the finalisation sequence: settle in-flight effects,
record the Terminal Outcome with the rendered terminal comment and the
terminal-write list once and immutably, then perform the terminal writes;
the terminal writes: exactly one terminal comment from the fixed template,
the Selection Label removed, the Workflow's end labels for that outcome
applied, the assignment removed when no other Claim is in force; then the
Attempt is marked ``finished``) and §18 (the Worker never writes its own
Workflow's Selection Label: static validation refuses it and a runtime guard
filters it).

Row ids: REC-13, REC-14, REC-15, REC-21, REC-26.

Reuses the ledger's write-once ``record_terminal_outcome`` (the second
record is refused: the first record wins) and the ``step_effects`` intent
sequence for the terminal writes. Reuses :mod:`coding_agent.runtime.shutdown`
for the SIGTERM flag the live path observes; this module never installs a
handler.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from coding_agent.inputs.comments import SelectedComment

from coding_agent.attempt_id import AttemptId
from coding_agent.inputs.claim import (
    in_force_claim_comments,
    terminal_marker_for,
)
from coding_agent.inputs.numbering import parse_attempt_marker
from coding_agent.inputs.port import (
    CodeHostPort,
    InputComment,
    InputPort,
    InputType,
)
from coding_agent.ledger.protocols import FinalisationLedger
from coding_agent.ledger.store import (
    STEP_EFFECT_STATUS_INTENT,
    STEP_TRANSITION_END,
    AttemptPin,
    StepEffectRecord,
    StepTransitionRecord,
)
from coding_agent.operator.step_projection import describe_limit_fact
from coding_agent.provider.observed_identity import (
    PIN_VIOLATION_DETAIL,
    PIN_VIOLATION_REASON,
)
from coding_agent.runtime.ci_resume import (
    CiResumeRecord,
    ResumeDiagnostic,
    parse_ci_resume_block,
    render_ci_resume_section,
    render_resume_diagnostic,
)
from coding_agent.runtime.effects.driver import (
    EffectIdentity,
    EffectPayload,
    EffectPorts,
    Failed,
    drive_effect,
)
from coding_agent.runtime.effects.modules import TerminalCommentTarget
from coding_agent.runtime.effects.registry import TERMINAL_COMMENT, module_for_intent
from coding_agent.runtime.relay import (
    RELAY_EXHAUSTED,
    RELAY_MISSING_AUTHORISATION,
    RELAY_MISSING_DELIVERY_PR,
    RELAY_MISSING_HEAD_SHA,
    OriginAuthorisation,
    RelayRecord,
    RelayRound,
    parse_relay_block,
    parse_relay_rounds,
    render_relay_diagnostic,
    render_relay_section,
)
from coding_agent.runtime.round_handoff import (
    ROUND_HANDOFF_RECORD_VERSION_V2,
    HandoffDiagnostic,
    RoundHandoffOffer,
    escape_handoff_fences,
    escape_reserved_fences_outside_v2_record,
    parse_handoff_block,
    render_diagnostic_section,
    render_handoff_section,
    truncate_note,
)
from coding_agent.runtime.step_publication import (
    DocumentResolutionError,
    resolve_document,
)
from coding_agent.workflow.effective import (
    effective_ci_resume,
    effective_end_labels_for_all,
    effective_relay_label,
    effective_relay_target_entry,
    effective_selection_label,
    effective_workflow_id,
    is_full_effective_configuration,
    round_handoff_policy,
    route_round_handoff_kind,
)

TERMINAL_COMMENT_KIND = "terminal"
"""The Attempt Marker kind of the terminal comment (§14.4, §15.3)."""

FINALISATION_STEP = ""
"""The reserved step position of terminal writes in Effect Intent keys (§14.1)."""

FINALISATION_EXECUTION = 0
"""The reserved Step Execution number of terminal writes (§14.1)."""

TERMINAL_COMMENT_ORDINAL = 0
REMOVE_SELECTION_LABEL_ORDINAL = 1
ADD_END_LABELS_ORDINAL = 2
RELEASE_ASSIGNMENT_ORDINAL = 3
"""Write ordinals of the terminal writes (§14.1)."""

TERMINAL_OUTCOMES: tuple[str, ...] = (
    "completed",
    "blocked",
    "unfinished",
    "failed",
    "withdrawn",
    "drift",
    "interrupted",
    "internal-failure",
)
"""The closed Terminal Outcome set (§15.1). There is no ``canceled``."""

RUNTIME_ONLY_OUTCOMES: tuple[str, ...] = (
    "withdrawn",
    "drift",
    "interrupted",
    "internal-failure",
)
"""Outcomes only the runtime selects; never a Route target (§15.1)."""

TERMINAL_WRITE_COMMENT = "terminal-comment"
TERMINAL_WRITE_REMOVE_LABEL = "remove-selection-label"
TERMINAL_WRITE_ADD_LABELS = "add-end-labels"
TERMINAL_WRITE_RELEASE = "release-assignment"
"""Terminal-write list entries (§15.2, §15.3)."""




def terminal_writes_for_outcome() -> tuple[str, ...]:
    """The terminal-write list, in perform order (§15.2, §15.3).

    Always the same four entries: the terminal comment, the Selection Label
    removal, the end labels, then the assignment release. An empty end-label
    set is a no-op entry, never a missing one, so the recorded list is
    stable and recovery finishes the same writes (REC-13).
    """
    return (
        TERMINAL_WRITE_COMMENT,
        TERMINAL_WRITE_REMOVE_LABEL,
        TERMINAL_WRITE_ADD_LABELS,
        TERMINAL_WRITE_RELEASE,
    )


def filter_end_labels(
    end_labels: Sequence[str], selection_label: str
) -> tuple[str, ...]:
    """Drop the Workflow's own Selection Label from end labels (REC-26) (§18).

    Static validation refuses such a configuration, but the runtime guard
    holds whatever the bypass wrote: the Worker never writes its own
    Workflow's Selection Label.
    """
    return tuple(label for label in end_labels if label != selection_label)


def render_comments_disclosure(late: Sequence[SelectedComment]) -> str:
    """Render the post-Claim Trusted Comments disclosure (§7.4, ADR 0035).

    Counts the Trusted Comments posted after the Claim read-back — the
    ones the Attempt never saw — with an ``#issuecomment-`` link each,
    the same way new base commits are disclosed. The caller renders this
    only where the Attempt pinned a comment set; an empty late list still
    renders, so the comment shows the Attempt saw everything.
    """
    if not late:
        return "Trusted comments after Claim: none"
    lines = [
        ("Trusted comments after Claim: "
        f"{len(late)} (posted after the Claim read-back; "
        "this Attempt never saw them)")
    ]
    for item in late:
        lines.append(f"- #issuecomment-{item.comment.comment_id}")
    return "\n".join(lines)


def late_trusted_comments(
    inputs: InputPort,
    ledger: FinalisationLedger,
    *,
    attempt_id: str,
    number: int,
    input_type: InputType,
) -> list[SelectedComment] | None:
    """The Trusted Comments posted after the Claim read-back (§7.4).

    Re-selects over the live list and keeps what the pin does not hold, so
    the terminal comment can disclose late comments the Attempt never saw.
    ``None`` where the Attempt pinned no comment set — an older Attempt or
    a Workflow with no ``input.comments`` step — so the terminal comment
    carries no disclosure section at all. Best-effort: a failed live read
    discloses nothing rather than failing finalisation.
    """
    from coding_agent.inputs.comments import new_trusted_comments

    stored = ledger.get_pinned_comment_set(attempt_id)
    if stored is None:
        return None
    pinned = ledger.get_pinned_comments(attempt_id) or []
    pinned_ids = {comment.comment_id for comment in pinned}
    try:
        live = inputs.list_comments(number, input_type)
    except Exception:
        return []
    return new_trusted_comments(
        live,
        pinned_ids,
        issue_author_id=stored.issue_author_id,
        owner_id=stored.owner_id,
        agent_id=stored.agent_id,
        agent_login=inputs.agent_login,
    )


def render_terminal_comment(
    *,
    attempt_id: str,
    outcome: str,
    marker_text: str,
    ending_step: str = "",
    step_result: str = "",
    workflow_end: str = "",
    limit_fact: str = "",
    landed: Sequence[str] = (),
    not_performed: Sequence[str] = (),
    uncommitted_count: int = 0,
    detail: str = "",
    handoff_section: str = "",
    comments_section: str = "",
) -> str:
    """Render the one terminal comment from the fixed template (§15.3).

    No model call: the runtime states the Attempt id and the Terminal
    Outcome; the ending step, Step Result and Workflow End; the limit fact;
    the landed effects with links; the ``not-performed`` effects; and the
    uncommitted-file count. The optional Round Handoff section (the
    operator-visible offer account with its machine-readable record block,
    or the no-pickup diagnostic) and the optional post-Claim Trusted
    Comments disclosure ride above the Attempt Marker, which stays
    the last line, so the Claim Comment stops being in force (§6.1).

    ``marker_text`` is the adapter's rendering of the terminal Attempt
    Marker; core never formats marker text itself.
    """
    marker = marker_text
    lines = [
        f"coding-agent {attempt_id}: {outcome}",
        "",
        f"Attempt: {attempt_id}",
        f"Outcome: {outcome}",
    ]
    if ending_step or step_result or workflow_end:
        lines.append(
            f"Ending: step {ending_step or '-'} "
            f"result {step_result or '-'} "
            f"end {workflow_end or '-'}"
        )
    if limit_fact:
        lines.append(f"Limit: {limit_fact}")
    if landed:
        lines.append("")
        lines.append("Landed effects:")
        for entry in landed:
            lines.append(f"- {entry}")
    if not_performed:
        lines.append("")
        lines.append("Not performed:")
        for entry in not_performed:
            lines.append(f"- {entry}")
    lines.append("")
    if uncommitted_count:
        lines.append(
            f"Uncommitted files: {uncommitted_count} "
            "(the dirty tree was never committed or pushed)"
        )
    else:
        lines.append("Uncommitted files: 0")
    if detail:
        lines.append("")
        lines.append(detail)
    if handoff_section:
        lines.append("")
        lines.append(handoff_section)
    if comments_section:
        lines.append("")
        lines.append(comments_section)
    lines.append("")
    lines.append(marker)
    return "\n".join(lines) + "\n"


def pinned_handoff_eligibility(
    ledger: FinalisationLedger, attempt_id: str, ending_step: str, step_result: str
) -> tuple[str, int] | None:
    """The pinned Pickup Label and series limit for an eligible end, if any (§8).

    Reads the Attempt's pinned Effective Configuration (``version: 4``) from
    the Run Ledger, never the currently loaded file: the ``round_handoff``
    enablement section (the resolved ``pickup_label`` and the positive
    ``max_automatic_pickups`` limit) plus the taken Route's own
    ``round_handoff`` annotation (``ai-assisted`` or ``hard``). ``None``
    where the Attempt pins no full-shape record, Round Handoff stays
    disabled, or the taken end carries no publishing annotation — such a
    round keeps its ordinary terminal path.
    """
    try:
        record = ledger.get_attempt(attempt_id).effective_configuration
    except Exception:
        return None
    try:
        if not is_full_effective_configuration(record):
            return None
        if not isinstance(record, Mapping):
            return None
        policy = round_handoff_policy(record)
        if policy is None:
            return None
        if not ending_step or not step_result:
            return None
        if route_round_handoff_kind(record, ending_step, step_result) not in (
            "ai-assisted",
            "hard",
        ):
            return None
        return policy
    except Exception:
        return None


def _replay_pickup_label(stored_comment: str) -> str | None:
    """The Pickup Label a stored terminal comment still offers, if any (§8).

    Parses the recorded comment's own machine-readable block: a valid
    non-exhausted record replays its exact Pickup Label, while an exhausted
    record, a diagnostic, or an ordinary comment replays the configured end
    labels. Forged or truncated blocks read as absent and never verify.
    """
    offer = parse_handoff_block(stored_comment)
    if offer is None or offer.exhausted:
        return None
    return offer.pickup_label


def _missing_handoff_diagnostic(
    attempt_id: str,
    ending_step: str,
    step_result: str,
    pickup_label: str,
) -> HandoffDiagnostic:
    """The diagnostic for an eligible end with no prepared offer (§8).

    The publishing push landed before preparation ran (a crash between the
    push and the terminal record, or a build that never prepared one), so
    the round keeps ordinary labels and offers no pickup after restart.
    """
    return HandoffDiagnostic(
        reason="missing-handoff",
        detail=(
            f"round-handoff: the {ending_step}/{step_result} end of "
            f"{attempt_id} is eligible for pickup under {pickup_label}, "
            "but no offer was prepared (the push landed before "
            "preparation); no pickup is offered"
        ),
    )


def _direct_origin_issue(pin: AttemptPin) -> int | None:
    """The source issue a pin's own Relay source names directly, if any (§22).

    The Relay source Attempt id carries its input number; where that
    input is not this Attempt's own pull request, the source was an
    `issue` Attempt and its number is the issue the chain started from.
    """
    source = pin.relay_source_attempt
    if not source:
        return None
    parsed = AttemptId.try_parse(source)
    if parsed is None or parsed.input_number == pin.input_number:
        return None
    return parsed.input_number


def _relay_origin_issue(
    ledger: FinalisationLedger, pin: AttemptPin
) -> int | None:
    """The source issue the chain behind this Attempt started from (§22).

    Walks the pin chain — Relay source, then CI Resume source, then
    that Attempt's pin from the ledger — until an Attempt whose input
    is not this pull request names the originating issue, or the chain
    reaches a freshly selected pull-request Attempt (no Relay or
    Resume source), which started from no issue. ``None`` where the
    chain is broken or unresolvable: the Relay record then simply
    omits the issue, never guesses one.

    A pin a Relay Claim took for a pull request also carries the issue
    its record named (``relay_source_issue``, #917); the first such pin
    on the walk — starting with this Attempt's own — answers at once,
    so the issue survives a chain whose Workflows hold separate
    ledgers and the walk cannot reach an earlier hop's pin. A CI
    Resume Attempt pins none, so it is answered by the pin of the
    Attempt it resumes. Pins written before the column existed carry
    ``None`` and the walk proceeds exactly as it did.
    """
    seen: set[str] = set()
    current: AttemptPin | None = pin
    while current is not None:
        if current.relay_source_issue is not None:
            return current.relay_source_issue
        source = current.relay_source_attempt or current.resume_source_attempt
        if not source or source in seen:
            return None
        seen.add(source)
        parsed = AttemptId.try_parse(source)
        if parsed is None:
            return None
        if parsed.input_number != pin.input_number:
            return parsed.input_number
        try:
            current = ledger.get_attempt_pin(source)
        except Exception:
            return None
    return None


def _series_rounds(
    ledger: FinalisationLedger, pin: AttemptPin
) -> tuple[RelayRound, ...]:
    """The bounded-edge counters this Attempt's series carries into its end (§22).

    Walks the pin chain — this pin, then its Relay, CI Resume or pickup
    source — to the nearest pin a confirmed Relay Claim captured its
    counters on, so a CI Resume or pickup inside the series leaves the
    round counters unchanged. ``()`` where no pin in the chain carries
    counters: a fresh Selection starts the series at zero.
    """
    seen: set[str] = set()
    current: AttemptPin | None = pin
    while current is not None:
        if current.relay_rounds:
            parsed = parse_relay_rounds(current.relay_rounds)
            return parsed if parsed is not None else ()
        source = (
            current.relay_source_attempt
            or current.resume_source_attempt
            or current.pickup_source_attempt
        )
        if not source or source in seen:
            return ()
        seen.add(source)
        try:
            current = ledger.get_attempt_pin(source)
        except Exception:
            return ()
    return ()


def _ended_head_sha(ledger: FinalisationLedger, pin: AttemptPin) -> str | None:
    """The head SHA this Attempt ended on (§22).

    The latest landed `commit-and-push` receipt for the pin's head
    branch (its revision, or the receipt's remote id), else the head
    the Claim pinned (a CI Resume Attempt that pushed nothing ends on
    the head it claimed). ``None`` where neither is known.
    """
    list_effects = getattr(ledger, "list_step_effects", None)
    if callable(list_effects):
        latest: str | None = None
        try:
            effects = list_effects(pin.attempt_id)
        except Exception:
            effects = []
        for effect in effects:
            if getattr(effect, "status", None) != "receipt":
                continue
            target = getattr(effect, "expected_target", None)
            if not isinstance(target, dict) or target.get("operation") != "commit-and-push":
                continue
            branch = target.get("branch")
            if (
                pin.head_branch
                and isinstance(branch, str)
                and branch != pin.head_branch
            ):
                continue
            revision = target.get("revision")
            remote = getattr(effect, "remote_id", None)
            landed = (
                revision
                if isinstance(revision, str) and revision
                else remote
                if isinstance(remote, str) and remote
                else None
            )
            if landed is None:
                continue
            # Effects arrive in intent-insertion order (see
            # ``ledger.queries.list_step_effects``), so the last matching
            # receipt is the latest push; a per-step execution number
            # cannot rank pushes across different steps.
            latest = landed
        if latest is not None:
            return latest
    return pin.input_head


def _resolve_relay_note(
    ledger: FinalisationLedger, attempt_id: str, note_ref: str
) -> str | None:
    """Resolve a Relay's declared note from the ledger, bounded (§22).

    The document is read from the latest matching Step Execution — the
    same resolution an operation body uses — already redacted at rest,
    then bounded exactly like a Round Handoff note. ``None`` where the
    reference resolves to no document: the Relay records without a note
    rather than failing finalisation (static validation proves the
    document on every path to the End, so this is defence, not a path).
    """
    try:
        text, _pointer = resolve_document(ledger, attempt_id, note_ref)
    except DocumentResolutionError:
        return None
    bounded, _cut = truncate_note(text)
    return bounded or None


def _prepare_relay(
    record: Mapping[str, Any] | None,
    pin: AttemptPin | None,
    *,
    attempt_id: str,
    outcome: str,
    delivery_pull: int | None = None,
    origin_issue: int | None = None,
    ended_head_sha: str | None = None,
    incoming_rounds: tuple[RelayRound, ...] = (),
    ledger: FinalisationLedger | None = None,
) -> tuple[str, str | None, RelayRecord | None]:
    """The Relay section, the issue Relay Label and the pull-request Relay (§22).

    Reads the Attempt's pinned Effective Configuration passed down from the
    path's single ledger load, never the loaded file: the outcome's declared
    Relay target with its Relay Label and the receiver's input type. The
    record carries the originating human authorisation pinned at the chain's
    first Claim; an Attempt that pinned none records no Relay, only the
    ``missing-authorisation`` diagnostic, because a Relay never creates an
    authorisation. ``("", None, None)`` where the outcome declares no Relay
    or the Attempt pins no full-shape record. A ``None`` pin reads the same
    as a pin without authorisation.

    For an ``issue`` receiver the Relay Label rides the existing
    add-end-labels write (the third return is ``None``). For a
    ``pull-request`` receiver from an ``issue`` sender the Relay Label
    belongs on the delivery pull request, never on the issue: the issue
    section still carries the record for audit, the issue label is
    ``None`` and the third return is the pull-request record the caller
    hands to the delivery pull request. An Attempt with a pull-request
    Relay target but no delivery pull request records no Relay, only a
    ``missing-delivery-pr`` diagnostic.

    A ``pull-request`` sender hands over its own input pull request:
    this Attempt's terminal comment — already on that pull request —
    carries the record, and the receiver's Relay Label rides the same
    add-end-labels write as an ``issue`` receiver's (the third return
    is ``None``, so no second comment is posted). The record names the
    source issue only where ``origin_issue`` (resolved by the caller
    from the pin chain) says the chain started from one, and the head
    the Attempt ended on; without a determinable head it records no
    Relay, only a ``missing-head-sha`` diagnostic. A ``pull-request``
    sender to an ``issue`` receiver is refused by static validation
    (§3) and records nothing here.
    """
    if record is None:
        return "", None, None
    try:
        entry = effective_relay_target_entry(record, outcome)
        source_workflow = effective_workflow_id(record)
    except Exception:
        return "", None, None
    if entry is None:
        return "", None, None
    target_workflow, relay_label = entry.workflow, entry.label
    target_is_pr = entry.input_type == "pull-request"
    if (
        pin is None
        or not pin.selection_actor
        or not pin.selection_actor_id
    ):
        return (
            render_relay_diagnostic(
                RELAY_MISSING_AUTHORISATION,
                f"{attempt_id} pinned no human authorisation to carry to "
                f"workflow {target_workflow}; no Relay Label is applied",
            ),
            None,
            None,
        )
    sender_is_pr = pin.input_type == "pull-request"
    if sender_is_pr and not target_is_pr:
        return "", None, None
    # The round bound (§22): taking this edge increments its counter --
    # the limit fixed by the series' first take where the counters carry
    # one, else this Attempt's pinned deployed bound -- and every other
    # counter rides unchanged. An exhausted edge records no Relay: the
    # configured end labels apply and the comment says why.
    outgoing_rounds = incoming_rounds
    if entry.max_rounds is not None:
        carried = {
            f"{entry_round.source_workflow}.{entry_round.outcome}": entry_round
            for entry_round in incoming_rounds
        }
        edge_key = f"{source_workflow}.{outcome}"
        existing = carried.get(edge_key)
        limit = existing.limit if existing is not None else entry.max_rounds
        used = existing.used if existing is not None else 0
        if used >= limit:
            return (
                render_relay_diagnostic(
                    RELAY_EXHAUSTED,
                    f"{attempt_id} exhausted the Relay bound {used}/{limit} "
                    f"to workflow {target_workflow}; no Relay Label is "
                    "applied and the configured end labels apply",
                ),
                None,
                None,
            )
        carried[edge_key] = RelayRound(source_workflow, outcome, used + 1, limit)
        outgoing_rounds = tuple(carried[key] for key in sorted(carried))
    if sender_is_pr:
        ended_head = ended_head_sha or pin.input_head
        if not ended_head:
            return (
                render_relay_diagnostic(
                    RELAY_MISSING_HEAD_SHA,
                    f"{attempt_id} ended on no determinable head to hand "
                    f"to workflow {target_workflow}; no Relay Label is "
                    "applied",
                ),
                None,
                None,
            )
        relay = RelayRecord(
            source_attempt=attempt_id,
            source_workflow=source_workflow,
            target_workflow=target_workflow,
            issue=(
                origin_issue
                if origin_issue is not None
                else _direct_origin_issue(pin)
            ),
            outcome=outcome,
            relay_label=relay_label,
            origin=OriginAuthorisation(
                actor=pin.selection_actor,
                actor_id=pin.selection_actor_id,
                actor_type=pin.selection_actor_type or "",
                actor_at=pin.selection_actor_at or "",
            ),
            identity_mode=pin.identity_mode or "",
            pull_request=pin.input_number,
            head_sha=ended_head,
            rounds=outgoing_rounds,
            note=(
                _resolve_relay_note(ledger, attempt_id, entry.note)
                if ledger is not None and entry.note
                else None
            ),
            version=2,
        )
        return render_relay_section(relay), relay_label, None
    if target_is_pr and delivery_pull is None:
        return (
            render_relay_diagnostic(
                RELAY_MISSING_DELIVERY_PR,
                f"{attempt_id} opened no delivery pull request to hand to "
                f"workflow {target_workflow}; no Relay Label is applied",
            ),
            None,
            None,
        )
    relay = RelayRecord(
        source_attempt=attempt_id,
        source_workflow=source_workflow,
        target_workflow=target_workflow,
        issue=pin.input_number,
        outcome=outcome,
        relay_label=relay_label,
        origin=OriginAuthorisation(
            actor=pin.selection_actor,
            actor_id=pin.selection_actor_id,
            actor_type=pin.selection_actor_type or "",
            actor_at=pin.selection_actor_at or "",
        ),
        identity_mode=pin.identity_mode or "",
        pull_request=delivery_pull if target_is_pr else None,
        rounds=outgoing_rounds,
        version=1,
    )
    if target_is_pr:
        return render_relay_section(relay), None, relay
    return render_relay_section(relay), relay_label, None


def _relay_from_pull_request_sender(record: RelayRecord) -> bool:
    """Whether a stored record was sent by a `pull-request` Attempt (§22).

    The sender shape is the record's fence version (#997): v2 is a
    `pull-request` sender, v1 an `issue` sender. It is never inferred
    from the marker's input number equalling the record's pull
    request, because GitLab issue and merge-request numbers are
    separate sequences — issue ``#N`` with delivery merge request
    ``!N`` would otherwise read as a pull-request sender.
    """
    if record.pull_request is None:
        return False
    return record.version == 2


def _replay_relay_label(stored_comment: str) -> str | None:
    """The Relay Label a stored terminal comment still carries, if any (§22).

    Recovery re-applies the label of the record the comment already holds,
    so a Relay finishes unchanged after a crash between the comment and the
    label write. A forged or truncated block reads as absent. An
    ``issue`` sender's pull-request Relay never replays onto the issue:
    its label belongs on the delivery pull request and is replayed by
    the pull-request write. A ``pull-request`` sender's Relay replays
    onto its own input pull request through the same add-end-labels
    write, from the recorded comment alone.
    """
    record = parse_relay_block(stored_comment)
    if record is None:
        return None
    if record.pull_request is not None and not _relay_from_pull_request_sender(
        record
    ):
        return None
    return record.relay_label


def _stored_pr_relay(stored_comment: str) -> RelayRecord | None:
    """The pull-request Relay a stored terminal comment carries, if any (§22).

    The audit copy of an ``issue`` -> ``pull-request`` Relay lives on the
    issue comment; recovery replays its pull-request writes from this
    record. A ``pull-request`` sender's Relay already lives on its own
    input pull request — the recorded terminal comment and its label
    replay through the ordinary terminal writes — so it never replays
    a second pull-request comment. ``None`` where the comment carries
    no valid ``issue`` sender's pull-request Relay.
    """
    record = parse_relay_block(stored_comment)
    if record is None or record.pull_request is None:
        return None
    if _relay_from_pull_request_sender(record):
        return None
    return record


def _delivery_pull_number_from_ledger(ledger: object, attempt_id: str) -> int | None:
    """The delivery pull-request number the Attempt opened, if any (§10.5).

    Read from the latest ``open-pull-request`` receipt, like the
    publication executor's own lookup. ``None`` where no pull request was
    ever opened or the ledger surface has no history to read.
    """
    list_effects = getattr(ledger, "list_step_effects", None)
    if not callable(list_effects):
        return None
    try:
        effects = list_effects(attempt_id)
    except Exception:
        return None
    latest: tuple[int, str | None] | None = None
    for effect in effects:
        target = getattr(effect, "expected_target", None)
        if not isinstance(target, dict) or target.get("operation") != "open-pull-request":
            continue
        status = getattr(effect, "status", None)
        if status != "receipt":
            continue
        execution = getattr(effect, "execution_number", 0)
        remote = getattr(effect, "remote_id", None)
        if latest is None or execution >= latest[0]:
            latest = (execution if isinstance(execution, int) else 0, remote if isinstance(remote, str) else None)
    if latest is None:
        return None
    try:
        return int(latest[1]) if latest[1] is not None else None
    except (TypeError, ValueError):
        return None


def _pr_relay_comment_body(record: RelayRecord, marker_text: str) -> str:
    """The body of the Relay comment posted on the delivery pull request (§22).

    The operator-visible Relay section plus the canonical terminal marker
    of the source Attempt, so the receiver's trust check
    (``newest_terminal_pr_relay``) finds both the record and its marker.
    """
    return render_relay_section(record) + "\n\n" + marker_text + "\n"


def ensure_pr_relay_writes(
    *,
    inputs: InputPort,
    attempt_id: str,
    record: RelayRecord,
    strict: bool = False,
) -> None:
    """Apply a pull-request Relay to its delivery pull request, once (§22).

    Settlement order (#997): the existing comments are read first. An
    equal trusted record already there returns with no writes at all —
    even where the Relay Label was since consumed by a Claim — so
    recovery repeats no external write. A newest trusted terminal
    carrying a different or no record supersedes this Relay, and
    nothing is written. Otherwise the Relay Label is added only where
    absent (a delta, so other labels survive) and then the Relay
    comment is posted, exactly once. Recovery replays through the same
    entry point, so a crash between the issue writes and the
    pull-request writes still hands over exactly once. ``strict``
    (the GitLab host, #997) lets a failed settlement read propagate
    instead of reading as empty/absent: a blind settlement could
    duplicate the record, resurrect a superseded Relay or lose the
    label, so the Attempt stays unfinished for recovery. Otherwise
    the historical swallow is unchanged.
    """
    from coding_agent.inputs.claim import terminal_marker_for
    from coding_agent.inputs.relay import newest_terminal_pr_relay

    pull = record.pull_request
    if pull is None:
        return
    try:
        agent_id = inputs.agent_id
    except Exception:
        if strict:
            raise
        agent_id = None
    try:
        comments = inputs.list_comments(pull, "pull-request")
    except Exception:
        if strict:
            raise
        comments = []
    try:
        marker_text = inputs.format_marker(terminal_marker_for(attempt_id))
    except Exception:
        if strict:
            raise
        from coding_agent.inputs.marker import format_attempt_marker as _fmt

        marker_text = _fmt(terminal_marker_for(attempt_id))
    found = newest_terminal_pr_relay(
        comments,
        agent_id=agent_id,
        workflow_id=record.target_workflow,
        relay_label=record.relay_label,
        pull_number=pull,
        format_marker=inputs.format_marker,
    )
    if found is not None and found[0] == record:
        return
    if found is not None or _has_trusted_terminal(
        comments, agent_id, inputs, strict=strict
    ):
        # Superseded: the newest trusted terminal on this pull request
        # is a different record, or a terminal carrying no valid record
        # for this receiver. Writing would resurrect a spent Relay.
        return
    try:
        readback = inputs.fetch_input(pull, "pull-request")
    except Exception:
        if strict:
            raise
        readback = None
    if readback is not None and record.relay_label not in readback.labels:
        inputs.add_labels(pull, "pull-request", (record.relay_label,))
    try:
        marker = terminal_marker_for(attempt_id)
    except Exception:
        if strict:
            raise
        return
    inputs.post_comment(pull, "pull-request", _pr_relay_comment_body(record, marker_text), marker)


def _has_trusted_terminal(
    comments: Sequence[Any],
    agent_id: int | None,
    inputs: InputPort,
    *,
    strict: bool = False,
) -> bool:
    """Whether any comment is a trusted terminal comment (§22).

    Authored by the Agent Identity's numeric id and carrying the
    canonical terminal marker for its exact Attempt — the same trust
    the receiver's newest-terminal scan applies, without requiring the
    comment to name this receiver.
    """
    if agent_id is None:
        return False
    from coding_agent.inputs.claim import terminal_marker_for

    for comment in comments:
        if comment.author_id != agent_id:
            continue
        parsed = parse_attempt_marker(comment.body)
        if parsed is None:
            continue
        try:
            marker_text = inputs.format_marker(
                terminal_marker_for(str(parsed))
            )
        except Exception:
            if strict:
                raise
            from coding_agent.inputs.marker import (
                format_attempt_marker as _fmt,
            )

            marker_text = _fmt(terminal_marker_for(str(parsed)))
        if marker_text in comment.body:
            return True
    return False


def _ensure_pr_relay_writes_guarded(
    *, code_host: CodeHostPort, attempt_id: str, record: RelayRecord
) -> None:
    """Run the pull-request Relay writes against the Code Host facet (§22).

    The writes always go to ``code_host.pull_requests``, never the
    tracker port: on the GitLab-only pairing the tracker is issue-only,
    so writing through it would land the record and label on the
    like-numbered issue instead of the merge request (#997). On a
    GitLab host an exception propagates and leaves the Attempt
    unfinished, so restart recovery replays the recorded terminal row;
    elsewhere the historical swallow at the call site is unchanged.
    """
    is_gitlab = (
        getattr(getattr(code_host, "profile", None), "host_label", None)
        == "GitLab"
    )
    try:
        ensure_pr_relay_writes(
            inputs=code_host.pull_requests,
            attempt_id=attempt_id,
            record=record,
            strict=is_gitlab,
        )
    except Exception:
        if is_gitlab:
            raise


def _replay_resume_label(stored_comment: str) -> str | None:
    """The Resume Label a stored terminal comment still offers, if any (§23).

    Parses the recorded comment's own machine-readable block: a valid
    non-exhausted record replays its exact Resume Label, while an exhausted
    record, a diagnostic, or an ordinary comment replays the configured end
    labels. Forged or truncated blocks read as absent and never verify.
    """
    offer = parse_ci_resume_block(stored_comment)
    if offer is None or offer.used >= offer.limit:
        return None
    return offer.resume_label


def _resume_consumed(record: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The Resume Label this Attempt's own Workflow consumes, as a tuple (§23).

    The Workflow's own pinned Resume Label, removed when its Attempt ends.
    ``()`` where the Attempt pins no full-shape record or declares no
    ``ci-resume``. The record arrives from the path's single ledger load; a
    fetch failure propagates at the load, never as a silently skipped
    removal.
    """
    if record is None:
        return ()
    try:
        policy = effective_ci_resume(record)
    except Exception:
        return ()
    return (policy.label,) if policy is not None else ()


def _relay_consumed(record: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The Relay Label this Attempt's own Workflow consumes, as a tuple (§22).

    The Workflow's own pinned Relay Label, removed when its Attempt ends.
    ``()`` where the Attempt pins no full-shape record or declares no Relay
    Label. The record arrives from the path's single ledger load; a fetch
    failure propagates at the load, never as a silently skipped removal.
    """
    if record is None:
        return ()
    label = effective_relay_label(record)
    return (label,) if label else ()


def count_uncommitted_files(workspace: Path) -> int:
    """Count uncommitted files without committing or pushing (REC-21) (§16.1).

    The dirty tree is never committed or pushed; the terminal comment
    reports the count and the workspace stays local. An unreadable tree
    reports ``0`` rather than failing finalisation.
    """
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=workspace,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return 0
    if completed.returncode != 0:
        return 0
    count = 0
    for line in completed.stdout.splitlines():
        if line.strip():
            count += 1
    return count


def _tracker_comments(
    inputs: InputPort, number: int, input_type: InputType
) -> list[object]:
    try:
        result = inputs.list_comments(number, input_type)
    except Exception:
        return []
    return list(result)


def other_claim_in_force(
    inputs: InputPort,
    ledger: FinalisationLedger,
    attempt_id: str,
    number: int,
    input_type: InputType,
) -> bool:
    """Whether another Claim Comment is still in force (§15.3, §6.1).

    The assignment is removed only when no other Claim is in force, judged
    by :func:`in_force_claim_comments` (the Agent Identity's rendered Claim
    Comments whose Attempt is not over; where ``agent_id`` is ``None``, as
    on Jira, the author condition is skipped) with this Attempt's own Claim
    Comments left out.
    """
    comments = _tracker_comments(inputs, number, input_type)
    narrowed: list[InputComment] = [
        comment for comment in comments if isinstance(comment, InputComment)
    ]
    for comment in in_force_claim_comments(
        narrowed, ledger, inputs.agent_id, inputs.format_marker
    ):
        parsed = parse_attempt_marker(comment.body)
        if parsed is None or str(parsed) == attempt_id:
            continue
        return True
    return False


def _record_terminal_intent(
    ledger: FinalisationLedger,
    attempt_id: str,
    ordinal: int,
    payload: str,
    expected_target: Mapping[str, object] | None = None,
) -> None:
    ledger.record_step_effect_intent(
        attempt_id,
        FINALISATION_STEP,
        FINALISATION_EXECUTION,
        ordinal,
        rendered_payload=payload,
        expected_target=dict(expected_target)
        if expected_target is not None
        else {"terminal-write": TERMINAL_COMMENT_KIND},
    )


def _record_terminal_receipt(
    ledger: FinalisationLedger, attempt_id: str, ordinal: int, remote_id: str | None
) -> None:
    ledger.record_step_effect_receipt(
        attempt_id,
        FINALISATION_STEP,
        FINALISATION_EXECUTION,
        ordinal,
        remote_id=remote_id,
    )


def _terminal_effect(
    ledger: FinalisationLedger, attempt_id: str, ordinal: int
) -> StepEffectRecord | None:
    """The terminal intent row for one ordinal, if it is a terminal row.

    Claim rows share the reserved ``("", 0)`` key space (claim ordinals 0,1
    vs terminal ordinals 0-3): only a row whose ``expected_target`` carries
    ``terminal-write`` belongs to the terminal path. Anything else (a Claim
    row, a step row) reads as absent so the terminal write still performs.
    """
    effect = ledger.get_step_effect(
        attempt_id, FINALISATION_STEP, FINALISATION_EXECUTION, ordinal
    )
    if effect is None:
        return None
    try:
        target = effect.expected_target or {}
    except Exception:
        return None
    if not isinstance(target, dict) or "terminal-write" not in target:
        return None
    return effect


def _has_terminal_receipt(
    ledger: FinalisationLedger, attempt_id: str, ordinal: int
) -> bool:
    """Whether a terminal write already holds its Effect Receipt (§15.2).

    A receipted write is never written again: recovery skips it without a
    tracker call, so an interrupted finalisation resumes instead of
    duplicating. Claim rows sharing the key never count: only a terminal
    row's receipt skips its write.
    """
    effect = _terminal_effect(ledger, attempt_id, ordinal)
    return effect is not None and effect.status == "receipt"


def _has_terminal_intent(
    ledger: FinalisationLedger, attempt_id: str, ordinal: int
) -> bool:
    """Whether a terminal write already holds an Effect Intent without receipt.

    An ambiguous retry (intent recorded, write may have landed, receipt
    missing) reads the remote back before writing again; a first run with no
    intent performs directly, preserving the long-standing call shape.
    """
    effect = _terminal_effect(ledger, attempt_id, ordinal)
    return effect is not None and effect.status == "intent"


def _remote_labels_and_assignees(
    inputs: InputPort, number: int, input_type: InputType
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None]:
    """Best-effort read-back of the input's labels and assignees (§14.2).

    ``None`` where the read fails: the caller performs the write instead of
    blocking finalisation on a read. :class:`CredentialFailure` propagates so
    the Worker halts and recovery retries after the credential is fixed.
    """
    from coding_agent.inputs.errors import CredentialFailure as _CredentialFailure

    try:
        current = inputs.fetch_input(number, input_type)
    except _CredentialFailure:
        raise
    except Exception:
        return None, None
    try:
        labels = tuple(current.labels)
    except Exception:
        labels = None
    try:
        assignees = tuple(current.assignees)
    except Exception:
        assignees = None
    return labels, assignees


def _pinned_full_record(
    ledger: FinalisationLedger, attempt_id: str
) -> Mapping[str, Any] | None:
    """The Attempt's pinned full-shape Effective Configuration, if any (§2.10).

    Reads the pinned record from the Run Ledger once per finalisation path,
    never the currently loaded file. ``None`` where the Attempt pins no
    full-shape record, so minimal test rows and legacy opens still finalise
    on the caller's values. A ledger fetch failure propagates: finalisation
    must not silently complete without a required Relay or label removal.
    """
    attempt = ledger.get_attempt(attempt_id)
    record = attempt.effective_configuration
    if not isinstance(record, Mapping):
        return None
    try:
        if not is_full_effective_configuration(record):
            return None
    except Exception:
        return None
    return record


def _pinned_terminal_identity(
    record: Mapping[str, Any] | None,
) -> tuple[str | None, dict[str, tuple[str, ...]] | None]:
    """The pinned Selection Label and end-labels map, where pinned (§2.10).

    ``(None, None)`` where the Attempt holds no full-shape record: the caller
    falls back to its own values so minimal test rows and legacy opens still
    finalise.
    """
    if record is None:
        return None, None
    try:
        return effective_selection_label(record), effective_end_labels_for_all(
            record
        )
    except Exception:
        return None, None


def _resolve_terminal_plan(
    record: Mapping[str, Any] | None,
    outcome: str,
    selection_label: str,
    end_labels_for: Mapping[str, Sequence[str]],
) -> tuple[str, tuple[str, ...]]:
    """Resolve the terminal write plan for ``outcome`` from pinned data (§16.1).

    The pinned Selection Label wins where the Attempt pins a full Effective
    Configuration; the pinned end labels win where they name ``outcome``.
    Otherwise the caller's values stand, so legacy minimal rows still
    finalise. Recovery therefore replays the exact label the Attempt
    consumed and the exact labels it applies even when the current Workflow
    Configuration differs.
    """
    pinned_selection, pinned_map = _pinned_terminal_identity(record)
    resolved_selection = pinned_selection or selection_label
    if pinned_map is not None and outcome in pinned_map:
        return resolved_selection, tuple(pinned_map[outcome])
    return resolved_selection, tuple(end_labels_for.get(outcome, ()))


def _resolve_terminal_labels(
    record: Mapping[str, Any] | None,
    outcome: str,
    stored_comment: str,
    fallback_selection: str,
    fallback_end_labels: Mapping[str, Sequence[str]],
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Resolve the terminal labels from the recorded outcome row (§15, §16.1).

    The single resolver for the live-finish path (after the write-once
    record call) and the restart/replay path (from the loaded row): its
    only inputs are recorded facts — the authoritative outcome, the stored
    terminal comment body and the Attempt's pinned full Effective
    Configuration — plus the caller's labels as the legacy fallback for
    rows without pins. Step 1 is the pinned-identity resolution
    (:func:`_resolve_terminal_plan`); step 2 replaces the step-1 end
    labels with the stored comment's own valid non-exhausted Pickup Label
    or Resume Label for a recorded ``unfinished`` outcome; step 3 appends
    the stored comment's own Relay Label. The consumed labels to remove are
    the Workflow's own pinned Relay Label and Resume Label, unchanged. The
    comment parsing reuses the existing block semantics: exhausted,
    diagnostic, malformed, forged, truncated or absent blocks keep the
    step-1 labels.
    """
    selection, end_labels = _resolve_terminal_plan(
        record, outcome, fallback_selection, fallback_end_labels
    )
    if outcome == "unfinished":
        pickup = _replay_pickup_label(stored_comment)
        if pickup is not None:
            end_labels = (pickup,)
        else:
            resume = _replay_resume_label(stored_comment)
            if resume is not None:
                end_labels = (resume,)
    relay = _replay_relay_label(stored_comment)
    if relay is not None:
        # A live bounded edge's Relay Label replaces the configured end
        # labels (§22); an unbounded edge keeps both, and an exhausted
        # edge recorded no Relay at all, so the configured labels stand.
        stored_record = parse_relay_block(stored_comment)
        entry = None
        if record is not None:
            try:
                entry = effective_relay_target_entry(record, outcome)
            except Exception:
                entry = None
        if (
            entry is not None
            and entry.max_rounds is not None
            and stored_record is not None
            and any(
                counter.source_workflow == stored_record.source_workflow
                and counter.outcome == stored_record.outcome
                for counter in stored_record.rounds
            )
        ):
            end_labels = (relay,)
        else:
            end_labels = (*end_labels, relay)
    return selection, end_labels, (*_relay_consumed(record), *_resume_consumed(record))


def perform_terminal_writes(
    *,
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: FinalisationLedger,
    attempt_id: str,
    number: int,
    input_type: InputType,
    selection_label: str,
    end_labels: Sequence[str] = (),
    comment_body: str = "",
    writes: Sequence[str] | None = None,
    also_remove_labels: Sequence[str] = (),
) -> None:
    """Perform the recorded terminal writes, each once (§15.2, §15.3).

    The terminal comment is posted even on a closed or merged input. The
    Selection Label is removed; the Workflow's end labels for the outcome
    are applied after the runtime guard drops the Selection Label
    (REC-26); the assignment is removed when no other Claim is in force.
    Landed effects are never reverted here (REC-15): no close, no draft
    conversion, no branch deletion, no removal of reviews or comments.
    Each write records its Effect Intent before the write and its Receipt
    after it, so a retried recovery never writes twice.

    ``also_remove_labels`` are further consumed intake labels (the
    Workflow's own Relay Label, §22) removed in the same write as the
    Selection Label, so the write list keeps its four stable entries.
    """
    ordered = tuple(writes) if writes is not None else terminal_writes_for_outcome()
    safe_end_labels = filter_end_labels(end_labels, selection_label)
    for write_kind in ordered:
        if write_kind == TERMINAL_WRITE_COMMENT:
            if not comment_body:
                continue
            if _has_terminal_receipt(ledger, attempt_id, TERMINAL_COMMENT_ORDINAL):
                continue
            outcome = drive_effect(
                identity=EffectIdentity(
                    attempt_id=attempt_id,
                    step_id=FINALISATION_STEP,
                    seq=FINALISATION_EXECUTION,
                    ordinal=TERMINAL_COMMENT_ORDINAL,
                    number=number,
                    input_type=input_type,
                ),
                ports=EffectPorts(inputs=inputs, code_host=code_host, ledger=ledger),
                payload=EffectPayload(
                    module=TERMINAL_COMMENT,
                    target=TerminalCommentTarget(),
                    body=comment_body,
                    intent_payload=comment_body,
                    record_intent=True,
                ),
            )
            if isinstance(outcome, Failed):
                raise outcome.error
            continue
        elif write_kind == TERMINAL_WRITE_REMOVE_LABEL:
            if _has_terminal_receipt(
                ledger, attempt_id, REMOVE_SELECTION_LABEL_ORDINAL
            ):
                continue
            retrying = _has_terminal_intent(
                ledger, attempt_id, REMOVE_SELECTION_LABEL_ORDINAL
            )
            consumed = (selection_label, *(
                label
                for label in also_remove_labels
                if label and label != selection_label
            ))
            _record_terminal_intent(
                ledger,
                attempt_id,
                REMOVE_SELECTION_LABEL_ORDINAL,
                f"remove label {selection_label}"
                + (
                    f" and {', '.join(consumed[1:])}" if len(consumed) > 1 else ""
                ),
                {"terminal-write": "remove-selection-label", "label": selection_label}
                | ({"also": list(consumed[1:])} if len(consumed) > 1 else {}),
            )
            if retrying:
                labels, _ = _remote_labels_and_assignees(inputs, number, input_type)
                if labels is not None and not any(
                    label in labels for label in consumed
                ):
                    _record_terminal_receipt(
                        ledger, attempt_id, REMOVE_SELECTION_LABEL_ORDINAL, selection_label
                    )
                    continue
            for label in consumed:
                inputs.remove_label(number, input_type, label)
            _record_terminal_receipt(
                ledger, attempt_id, REMOVE_SELECTION_LABEL_ORDINAL, selection_label
            )
        elif write_kind == TERMINAL_WRITE_ADD_LABELS:
            if _has_terminal_receipt(ledger, attempt_id, ADD_END_LABELS_ORDINAL):
                continue
            retrying = _has_terminal_intent(ledger, attempt_id, ADD_END_LABELS_ORDINAL)
            _record_terminal_intent(
                ledger,
                attempt_id,
                ADD_END_LABELS_ORDINAL,
                f"add labels {','.join(safe_end_labels)}",
                {
                    "terminal-write": "add-end-labels",
                    "labels": list(safe_end_labels),
                },
            )
            if not safe_end_labels:
                _record_terminal_receipt(
                    ledger, attempt_id, ADD_END_LABELS_ORDINAL, ""
                )
                continue
            if retrying:
                labels, _ = _remote_labels_and_assignees(inputs, number, input_type)
                if labels is not None and all(
                    label in labels for label in safe_end_labels
                ):
                    _record_terminal_receipt(
                        ledger,
                        attempt_id,
                        ADD_END_LABELS_ORDINAL,
                        ",".join(safe_end_labels),
                    )
                    continue
            inputs.add_labels(number, input_type, safe_end_labels)
            _record_terminal_receipt(
                ledger, attempt_id, ADD_END_LABELS_ORDINAL, ",".join(safe_end_labels)
            )
        elif write_kind == TERMINAL_WRITE_RELEASE:
            if _has_terminal_receipt(ledger, attempt_id, RELEASE_ASSIGNMENT_ORDINAL):
                continue
            retrying = _has_terminal_intent(
                ledger, attempt_id, RELEASE_ASSIGNMENT_ORDINAL
            )
            _record_terminal_intent(
                ledger,
                attempt_id,
                RELEASE_ASSIGNMENT_ORDINAL,
                "release assignment",
                {"terminal-write": "release-assignment"},
            )
            if other_claim_in_force(inputs, ledger, attempt_id, number, input_type):
                _record_terminal_receipt(
                    ledger, attempt_id, RELEASE_ASSIGNMENT_ORDINAL, inputs.agent_login
                )
                continue
            if retrying:
                _, assignees = _remote_labels_and_assignees(
                    inputs, number, input_type
                )
                if assignees is not None and inputs.agent_login not in assignees:
                    _record_terminal_receipt(
                        ledger, attempt_id, RELEASE_ASSIGNMENT_ORDINAL, inputs.agent_login
                    )
                    continue
            inputs.unassign_input(number, input_type)
            _record_terminal_receipt(
                ledger, attempt_id, RELEASE_ASSIGNMENT_ORDINAL, inputs.agent_login
            )
        else:
            raise AssertionError(f"unknown terminal write kind: {write_kind!r}")


# --- Attempt finalisation: one entry point ---------------------------------------

CREDENTIAL_FAILURE_REASON = "credential-failure"
"""The ``interrupted`` reason for a Credential Failure (REC-17) (§16.3)."""

CREDENTIAL_FAILURE_DETAIL = (
    "credential-failure: the Worker halts; recovery finishes "
    "the terminal writes after the credential is fixed"
)
"""The terminal comment detail for a Credential Failure (REC-17) (§15.3)."""


class UnsettledEffectsError(Exception):
    """An Effect Intent is still unsettled: settle first, then finish (§14.2)."""


@dataclass(frozen=True)
class FinalisationTarget:
    """What the ledger cannot know: the tracker input and its Selection Label."""

    number: int
    input_type: InputType
    selection_label: str


@dataclass(frozen=True)
class WorkflowEnded:
    """The Workflow reached an end: the outcome is the end category (§8.2)."""

    category: str
    reason: str
    ending_step: str = ""
    step_result: str = ""
    workflow_end: str = ""
    detail: str = ""


@dataclass(frozen=True)
class GateStopped:
    """A Gate before a write found Drift or withdrawal (§7.3, §16.1)."""

    outcome: str
    """``drift`` or ``withdrawn``."""
    reason: str
    """The full outcome reason, kind prefix included."""


@dataclass(frozen=True)
class PinViolated:
    """An asserted pin violation: ``interrupted`` / ``pin-violation`` (§9.1)."""

    step: str = ""
    """The step whose response carried the wrong model, where known."""


@dataclass(frozen=True)
class InternalFailure:
    """The Workflow graph failed without reaching an end (§8.4)."""

    reason: str


@dataclass(frozen=True)
class Interrupted:
    """A runtime-only ending with no Workflow End (§12, §16.1)."""

    reason: str
    """``process-loss`` for a crash, ``shutdown`` for SIGTERM."""
    ending_step: str = ""
    step_result: str = ""
    workflow_end: str = ""


@dataclass(frozen=True)
class CredentialFailed:
    """A Credential Failure: record, halt, and let recovery finish (REC-17)."""


AttemptDecision = (
    WorkflowEnded
    | GateStopped
    | PinViolated
    | InternalFailure
    | Interrupted
    | CredentialFailed
)
"""Why the Attempt ended, never who is calling (§15.2)."""


@dataclass(frozen=True)
class FinalisedAttempt:
    """What one finalisation pass did with an Attempt (§15.2)."""

    attempt_id: str
    outcome: str
    reason: str
    finished: bool


@dataclass(frozen=True)
class _ResolvedDecision:
    """One decision flattened to the finalisation sequence's fields."""

    outcome: str
    reason: str
    close_reason: str
    ending_step: str
    step_result: str
    workflow_end: str
    detail: str
    limit_fact: str


def _effect_operation(intent: StepEffectRecord) -> str:
    target = intent.expected_target
    operation = target.get("operation")
    return str(operation) if isinstance(operation, str) else ""


def _is_claim_row(intent: StepEffectRecord) -> bool:
    return (
        intent.step_id == ""
        and intent.execution_number == 0
        and intent.ordinal in (0, 1)
    )


def _needs_settlement(intent: StepEffectRecord) -> bool:
    """Whether an intent must be settled before finalisation may start."""
    if intent.status != STEP_EFFECT_STATUS_INTENT:
        return False
    if intent.step_id == FINALISATION_STEP:
        return False
    if _is_claim_row(intent):
        return False
    return module_for_intent(intent) is not None


def _refuse_unsettled(ledger: FinalisationLedger, attempt_id: str) -> None:
    """Refuse to finish while a settleable Effect Intent has no receipt (§14.2).

    Settling stays the caller's job: a restarted Worker settles before it
    finishes, and the live path settles every write synchronously. Terminal
    and Claim rows belong to the finalisation path itself and never trip
    this; anything else unsettled is a programming error, never retried.
    """
    unsettled = [
        f"{effect.step_id}#{effect.execution_number}/{effect.ordinal}"
        for effect in ledger.list_step_effects(attempt_id)
        if _needs_settlement(effect)
    ]
    if unsettled:
        raise UnsettledEffectsError(
            f"{attempt_id} still has unsettled Effect Intents "
            f"({', '.join(unsettled)}): settle first, then finish"
        )


def recorded_workflow_end(
    ledger: FinalisationLedger, attempt_id: str
) -> StepTransitionRecord | None:
    """The last recorded Workflow End fact for one Attempt, if any (§8.2)."""
    last: StepTransitionRecord | None = None
    for transition in ledger.list_step_transitions(attempt_id):
        if transition.kind == STEP_TRANSITION_END:
            last = transition
    return last


def limit_fact_text(ledger: FinalisationLedger, attempt_id: str) -> str:
    """The ledger's limit-fact description for the terminal comment (§15.3)."""
    try:
        for record in ledger.list_step_executions(attempt_id):
            if record.limit_fact:
                return describe_limit_fact(record.limit_fact)
    except Exception:
        return ""
    return ""


def workflow_end_reason(
    *, from_step: str, result: str, end: str, limit_fact: str = ""
) -> str:
    """The Workflow End reason: the limit fact where one was recorded (§8.5)."""
    if limit_fact:
        return limit_fact
    return f"ended at end {end} after result {result} of step {from_step}"


def _resolve_decision(
    decision: AttemptDecision, limit_fact: str
) -> _ResolvedDecision:
    """Flatten one outcome decision to the finalisation sequence's fields."""
    if isinstance(decision, WorkflowEnded):
        return _ResolvedDecision(
            outcome=decision.category,
            reason=decision.reason,
            close_reason="workflow-end",
            ending_step=decision.ending_step,
            step_result=decision.step_result,
            workflow_end=decision.workflow_end,
            detail=decision.detail,
            limit_fact=limit_fact,
        )
    if isinstance(decision, GateStopped):
        return _ResolvedDecision(
            outcome=decision.outcome,
            reason=decision.reason,
            close_reason=decision.outcome,
            ending_step="gate",
            step_result=decision.outcome,
            workflow_end="-",
            detail="",
            limit_fact=limit_fact or decision.reason,
        )
    if isinstance(decision, PinViolated):
        return _ResolvedDecision(
            outcome="interrupted",
            reason=PIN_VIOLATION_REASON,
            close_reason=PIN_VIOLATION_REASON,
            ending_step=decision.step,
            step_result="",
            workflow_end="",
            detail=PIN_VIOLATION_DETAIL,
            limit_fact=limit_fact or PIN_VIOLATION_REASON,
        )
    if isinstance(decision, InternalFailure):
        return _ResolvedDecision(
            outcome="internal-failure",
            reason=decision.reason,
            close_reason="internal-failure",
            ending_step="",
            step_result="",
            workflow_end="",
            detail="",
            limit_fact=limit_fact or decision.reason,
        )
    if isinstance(decision, Interrupted):
        return _ResolvedDecision(
            outcome="interrupted",
            reason=decision.reason,
            close_reason=decision.reason,
            ending_step=decision.ending_step,
            step_result=decision.step_result,
            workflow_end=decision.workflow_end,
            detail="",
            limit_fact=limit_fact or decision.reason,
        )
    assert isinstance(decision, CredentialFailed)
    return _ResolvedDecision(
        outcome="interrupted",
        reason=CREDENTIAL_FAILURE_REASON,
        close_reason=CREDENTIAL_FAILURE_REASON,
        ending_step="",
        step_result="",
        workflow_end="",
        detail=CREDENTIAL_FAILURE_DETAIL,
        limit_fact=limit_fact or CREDENTIAL_FAILURE_REASON,
    )


def _landed_summaries(ledger: FinalisationLedger, attempt_id: str) -> list[str]:
    summaries: list[str] = []
    for effect in ledger.list_step_effects(attempt_id):
        if effect.status != "receipt":
            continue
        if effect.step_id == FINALISATION_STEP:
            continue
        operation = _effect_operation(effect)
        remote = effect.remote_id or "-"
        summaries.append(f"{operation or 'effect'} {remote}")
    return summaries


def _not_performed_summaries(ledger: FinalisationLedger, attempt_id: str) -> list[str]:
    summaries: list[str] = []
    for effect in ledger.list_step_effects(attempt_id):
        if effect.status != "not-performed":
            continue
        if effect.step_id == FINALISATION_STEP:
            continue
        operation = _effect_operation(effect)
        summaries.append(f"{operation or 'effect'}: {effect.rendered_payload}")
    return summaries


def finish_attempt(
    *,
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: FinalisationLedger,
    attempt_id: str,
    target: FinalisationTarget,
    decision: AttemptDecision,
    end_labels_for: Mapping[str, Sequence[str]],
    uncommitted_count: int = 0,
    handoff: RoundHandoffOffer | HandoffDiagnostic | None = None,
    resume: CiResumeRecord | ResumeDiagnostic | None = None,
) -> FinalisedAttempt:
    """End one Attempt through its outcome decision: the single entry point.

    Contract: ``docs/contract/step-workflow-runtime-contract.md`` §15 (the
    Terminal Outcome set; the finalisation sequence: settle in-flight
    effects, record the Terminal Outcome with the rendered terminal comment
    and the terminal-write list once and immutably, then perform the
    terminal writes; then the Attempt is marked ``finished``), §14.2
    (settlement on restart), §16 (recovery finishes a recorded outcome
    and never re-decides it) and §8 (a prepared Round Handoff offer settles
    its terminal comment, the consumed intake label and the Pickup Label
    before releasing assignment; the Pickup Label replaces the configured
    ``unfinished`` labels for an eligible round) and §23 (a prepared CI
    Resume offer settles its terminal comment, the consumed intake label
    and the Resume Label before releasing assignment; the Resume Label
    replaces the configured ``unfinished`` labels for an eligible read).

    The sequence, enforced here and tested here: refuse where a settleable
    Effect Intent is still unsettled (settling stays the caller's job);
    close open Step Executions with the decision's close reason; where an
    outcome is already recorded, ignore the decision — and the passed
    handoff and resume — and replay the recorded row's comment and writes (ADR 0017:
    finish a recorded outcome, never re-decide it), with the stored
    comment's own valid non-exhausted record replaying its Pickup Label or
    Resume Label;
    otherwise render the terminal comment (carrying the offer's record
    block or the no-pickup diagnostic above the terminal marker) and record
    the full Terminal Outcome row once — outcome, reason, comment, writes —
    before the first tracker write (ADR 0017: recorded before published);
    perform the terminal writes with the end labels of the outcome actually
    recorded or replayed; mark the Attempt ``finished``.

    Both the live-finish path and the replay path resolve the terminal
    labels from the recorded row with :func:`_resolve_terminal_labels`:
    a valid non-exhausted offer in the stored comment replaces the
    configured end labels with its exact Pickup Label or Resume Label for a recorded
    ``unfinished`` outcome; an exhausted offer or a diagnostic keeps the
    configured labels, as does any non-``unfinished`` outcome; a recorded
    Relay appends its receiver Relay Label. A live ``unfinished`` end that
    is eligible from the pinned configuration but carries no prepared
    offer records the ``missing-handoff`` diagnostic (the push landed
    before preparation) and keeps ordinary labels with no pickup after
    restart. The live path resolves from the returned record — never the
    locally rendered comment — so redaction or a pre-existing row still
    finalises exactly what recovery replays.

    :class:`CredentialFailed` records ``interrupted`` /
    ``credential-failure`` but performs no terminal writes and leaves the
    Attempt unfinished, so recovery finishes it after the credential is
    fixed (REC-17).
    """
    if not isinstance(decision, CredentialFailed):
        _refuse_unsettled(ledger, attempt_id)
    resolved = _resolve_decision(decision, limit_fact_text(ledger, attempt_id))
    ledger.close_interrupted_step_executions(
        attempt_id, reason=resolved.close_reason
    )
    stored = ledger.get_outcome(attempt_id)
    if stored is not None:
        if isinstance(decision, CredentialFailed):
            return FinalisedAttempt(
                attempt_id=attempt_id,
                outcome=stored.outcome,
                reason=stored.reason,
                finished=False,
            )
        replay_record = _pinned_full_record(ledger, attempt_id)
        replay_selection, replay_end_labels, replay_consumed = (
            _resolve_terminal_labels(
                replay_record,
                stored.outcome,
                stored.terminal_comment_body,
                target.selection_label,
                end_labels_for,
            )
        )
        perform_terminal_writes(
            inputs=inputs,
            code_host=code_host,
            ledger=ledger,
            attempt_id=attempt_id,
            number=target.number,
            input_type=target.input_type,
            selection_label=replay_selection,
            end_labels=replay_end_labels,
            comment_body=stored.terminal_comment_body,
            writes=stored.writes,
            also_remove_labels=replay_consumed,
        )
        pr_relay = _stored_pr_relay(stored.terminal_comment_body)
        if pr_relay is not None:
            _ensure_pr_relay_writes_guarded(
                code_host=code_host, attempt_id=attempt_id, record=pr_relay
            )
        ledger.set_attempt_state(attempt_id, "finished")
        return FinalisedAttempt(
            attempt_id=attempt_id,
            outcome=stored.outcome,
            reason=stored.reason,
            finished=True,
        )
    handoff_section = ""
    # The tracker's record format (§8, #995): rendered here, before the
    # terminal outcome is recorded, so restart replays the stored body.
    handoff_version = inputs.handoff_record_version
    if resolved.outcome == "unfinished":
        if isinstance(handoff, RoundHandoffOffer):
            handoff_section = render_handoff_section(handoff, handoff_version)
        elif isinstance(handoff, HandoffDiagnostic):
            handoff_section = render_diagnostic_section(handoff)
        elif handoff is None:
            eligibility = pinned_handoff_eligibility(
                ledger, attempt_id, resolved.ending_step, resolved.step_result
            )
            if eligibility is not None:
                handoff_section = render_diagnostic_section(
                    _missing_handoff_diagnostic(
                        attempt_id,
                        resolved.ending_step,
                        resolved.step_result,
                        eligibility[0],
                    )
                )
    live_record = _pinned_full_record(ledger, attempt_id)
    live_pin = ledger.get_attempt_pin(attempt_id) if live_record is not None else None
    live_delivery_pull: int | None = None
    try:
        live_delivery_pull = _delivery_pull_number_from_ledger(ledger, attempt_id)
    except Exception:
        live_delivery_pull = None
    live_origin_issue: int | None = None
    live_ended_head: str | None = None
    live_rounds: tuple[RelayRound, ...] = ()
    if live_pin is not None and live_pin.input_type == "pull-request":
        try:
            live_origin_issue = _relay_origin_issue(ledger, live_pin)
        except Exception:
            live_origin_issue = None
        try:
            live_ended_head = _ended_head_sha(ledger, live_pin)
        except Exception:
            live_ended_head = None
    if live_pin is not None:
        try:
            live_rounds = _series_rounds(ledger, live_pin)
        except Exception:
            live_rounds = ()
    relay_section, _, live_pr_relay = _prepare_relay(
        live_record,
        live_pin,
        attempt_id=attempt_id,
        outcome=resolved.outcome,
        delivery_pull=live_delivery_pull,
        origin_issue=live_origin_issue,
        ended_head_sha=live_ended_head,
        incoming_rounds=live_rounds,
        ledger=ledger,
    )
    resume_section = ""
    if resolved.outcome == "unfinished":
        if isinstance(resume, CiResumeRecord):
            resume_section = render_ci_resume_section(resume)
        elif isinstance(resume, ResumeDiagnostic):
            resume_section = render_resume_diagnostic(resume.reason, resume.detail)
    section_parts = [part for part in (handoff_section, relay_section, resume_section) if part]
    handoff_section = "\n\n".join(section_parts)
    if handoff_version == ROUND_HANDOFF_RECORD_VERSION_V2 and handoff_section:
        # The diagnostic, relay and resume parts carry no record block of
        # their own, and the offer's visible lines sit outside its block:
        # escape reserved fences throughout the joined section while
        # preserving the one parseable v2 record (#995).
        handoff_section = escape_reserved_fences_outside_v2_record(handoff_section)
    comments_section = ""
    try:
        late = late_trusted_comments(
            inputs,
            ledger,
            attempt_id=attempt_id,
            number=target.number,
            input_type=target.input_type,
        )
    except Exception:
        late = None
    if late is not None:
        comments_section = render_comments_disclosure(late)
    if handoff_version == ROUND_HANDOFF_RECORD_VERSION_V2:
        # No non-record terminal text may carry a reserved fence string
        # on the v2 path, or an embedded fake could shadow the record:
        # escape every other component (the handoff section was escaped
        # as a whole above, preserving its record) before the comment
        # is assembled and recorded.
        ending_step_text = escape_handoff_fences(resolved.ending_step)
        step_result_text = escape_handoff_fences(resolved.step_result)
        workflow_end_text = escape_handoff_fences(resolved.workflow_end)
        limit_fact_line = escape_handoff_fences(resolved.limit_fact)
        detail_text = escape_handoff_fences(resolved.detail)
        comments_text = escape_handoff_fences(comments_section)
        landed_texts = [
            escape_handoff_fences(text) for text in _landed_summaries(ledger, attempt_id)
        ]
        not_performed_texts = [
            escape_handoff_fences(text)
            for text in _not_performed_summaries(ledger, attempt_id)
        ]
    else:
        ending_step_text = resolved.ending_step
        step_result_text = resolved.step_result
        workflow_end_text = resolved.workflow_end
        limit_fact_line = resolved.limit_fact
        detail_text = resolved.detail
        comments_text = comments_section
        landed_texts = _landed_summaries(ledger, attempt_id)
        not_performed_texts = _not_performed_summaries(ledger, attempt_id)
    comment = render_terminal_comment(
        attempt_id=attempt_id,
        outcome=resolved.outcome,
        marker_text=inputs.format_marker(terminal_marker_for(attempt_id)),
        ending_step=ending_step_text,
        step_result=step_result_text,
        workflow_end=workflow_end_text,
        limit_fact=limit_fact_line,
        landed=landed_texts,
        not_performed=not_performed_texts,
        uncommitted_count=uncommitted_count,
        detail=detail_text,
        handoff_section=handoff_section,
        comments_section=comments_text,
    )
    writes = terminal_writes_for_outcome()
    recorded = ledger.record_terminal_outcome(
        attempt_id,
        outcome=resolved.outcome,
        reason=resolved.reason,
        terminal_comment_body=comment,
        writes=list(writes),
    )
    if isinstance(decision, CredentialFailed):
        return FinalisedAttempt(
            attempt_id=attempt_id,
            outcome=recorded.outcome,
            reason=recorded.reason,
            finished=False,
        )
    live_selection, live_end_labels, live_consumed = _resolve_terminal_labels(
        live_record,
        recorded.outcome,
        recorded.terminal_comment_body,
        target.selection_label,
        end_labels_for,
    )
    perform_terminal_writes(
        inputs=inputs,
        code_host=code_host,
        ledger=ledger,
        attempt_id=attempt_id,
        number=target.number,
        input_type=target.input_type,
        selection_label=live_selection,
        end_labels=live_end_labels,
        comment_body=recorded.terminal_comment_body,
        writes=recorded.writes,
        also_remove_labels=live_consumed,
    )
    if live_pr_relay is not None:
        _ensure_pr_relay_writes_guarded(
            code_host=code_host, attempt_id=attempt_id, record=live_pr_relay
        )
    ledger.set_attempt_state(attempt_id, "finished")
    return FinalisedAttempt(
        attempt_id=attempt_id,
        outcome=recorded.outcome,
        reason=recorded.reason,
        finished=True,
    )
