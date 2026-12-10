"""Read-only Queue Count enumeration across the four intake lanes (#799).

Contract: agent-operator-contract major 1 ``v1.3.0`` §7.7 (the Queue
Count and the tracker items behind it). ``queue list`` on a running
Worker returns every Eligible Input — the items on which the Worker
would now open a new Claim under its own eligibility rules — across the
Pickup, Relay, CI Resume and Selection lanes, in the order the Worker
would open Claims, plus the Queue Count (every Eligible Input), whether
the read saw the whole tracker, and when the tracker was read.

One enumeration feeds both paths, so listing and claiming cannot drift
apart: the per-lane iterators below evaluate the Worker's own guards in
Claim order, and each ``sweep_*`` claims the first item from the same
iterator ``queue list`` reads. The count looks only at each item's own
eligibility: it ignores Intake, an unfinished or retained Attempt, the
infrastructure-error guard, a Halt and a pending ``next issue``. Items
held by the active Attempt or by a retained Attempt stay excluded
through the ``claim`` guard (Claim in force). The ``next issue``
priority path is not consulted, so nothing is settled or written. The
Pickup lane's remote verification is skipped: the read writes nothing
to the volume, and a Round Handoff counts as if its branch were
available.

A Queue Read has no side effects: no engine lock, no ledger write, no
Claim. It never serializes with the Claim boundary — a Claim may open
or close while it reads — and it performs no writes through either
port. Within one read the open pull request list is fetched once where
the ``skip-open-agent-pr`` scan needs it, rather than once per
candidate.

``complete`` is false only when the tracker's pagination was cut or the
20 s producer budget ran out; ``count`` is then a lower bound counting
what was seen. A tracker that cannot be read raises
:class:`TrackerUnavailable` with its reason — ``tracker_unreachable``,
``credentials_missing`` or ``rate_limited`` (an engine may add
``native.<name>``) — never a zero count.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from coding_agent.inputs.authorisation import IdentityMode, detect_identity_mode
from coding_agent.inputs.claim import ClaimConfig, _guard_reason
from coding_agent.inputs.errors import CredentialFailure, RateLimitExhausted
from coding_agent.inputs.pickup import (
    PickupConfig,
    _pickup_guard_reason,
    _valid_pickup_config,
    newest_pickup_offer,
)
from coding_agent.inputs.port import (
    CodeHostPort,
    InputComment,
    InputPort,
    TrackedInput,
)
from coding_agent.inputs.relay import (
    RelayConfig,
    _relay_guard_reason,
    _valid_relay_config,
    newest_terminal_pr_relay,
    newest_terminal_relay,
)
from coding_agent.inputs.resume import (
    ResumeConfig,
    _resume_guard_reason,
    _valid_resume_config,
    newest_terminal_resume,
)
from coding_agent.inputs.selection import sort_inputs
from coding_agent.ledger.protocols import AttemptLookup
from coding_agent.runtime.ci_resume import CiResumeRecord
from coding_agent.runtime.relay import RelayRecord
from coding_agent.runtime.round_handoff import RoundHandoffOffer

QUEUE_PRODUCER_BUDGET_SECONDS = 20.0
"""The §3.3 producer budget for one ``queue list`` read (since 1.3)."""

QUEUE_ITEM_LIMIT_MAX = 100
"""The largest ``queue list --limit`` and so the most ``items`` (§6.1)."""

PICKUP_LANE = "pickup"
RELAY_LANE = "relay"
RESUME_LANE = "resume"
SELECTION_LANE = "selection"

QUEUE_LANES: tuple[str, str, str, str] = (
    PICKUP_LANE,
    RELAY_LANE,
    RESUME_LANE,
    SELECTION_LANE,
)
"""The lanes in the order the Worker opens Claims (pickup first)."""

QueueKind = Literal["issue", "pull_request"]
"""The ``QueueItem.kind`` values (``pull-request`` reads ``pull_request``)."""

UNAVAILABLE_REASONS: tuple[str, str, str] = (
    "tracker_unreachable",
    "credentials_missing",
    "rate_limited",
)
"""The ``unavailable`` reasons this producer answers (§4, since 1.3)."""


def tracker_error_reason(exc: BaseException) -> str:
    """The ``unavailable`` reason for a tracker failure (§4, since 1.3)."""
    if isinstance(exc, CredentialFailure):
        return "credentials_missing"
    if isinstance(exc, RateLimitExhausted):
        return "rate_limited"
    return "tracker_unreachable"


class TrackerUnavailable(Exception):
    """The tracker could not be read: ``queue list`` answers ``unavailable``.

    Carries the ``details.reason`` (§4): ``tracker_unreachable`` (the
    tracker did not answer), ``credentials_missing`` (no credentials to
    read it) or ``rate_limited`` (the tracker refused the read for its
    rate limit). Never a zero count.
    """

    def __init__(self, reason: str) -> None:
        """Remember the ``details.reason`` the envelope carries."""
        super().__init__(f"tracker unavailable ({reason})")
        self.reason = reason


@dataclass(frozen=True)
class EligibleInput:
    """One Eligible Input, in the order the Worker would open Claims."""

    number: int
    kind: QueueKind
    lane: str


@dataclass(frozen=True)
class QueueEnumeration:
    """Every Eligible Input across the four lanes, in Claim order."""

    entries: tuple[EligibleInput, ...]
    count: int
    complete: bool


class QueueProgress:
    """The incrementally published Queue Read, shared across threads.

    The enumeration publishes each Eligible Input as it is found, so a
    read that runs out of its producer budget still answers with what
    was seen (``complete: false``) instead of nothing. Snapshots copy
    under a lock: a Claim may open or close while the read runs.
    """

    def __init__(self) -> None:
        """Start empty and whole; nothing is published yet."""
        self._lock = threading.Lock()
        self._entries: list[EligibleInput] = []
        self._complete = True
        self._reason: str | None = None

    def publish(self, entry: EligibleInput) -> None:
        """Record one Eligible Input, in Claim order."""
        with self._lock:
            self._entries.append(entry)

    def note_incomplete(self, reason: str | None = None) -> None:
        """Mark the read partial: pagination cut or budget ran out.

        The first reason wins: a read cut short twice still reports why
        it first stopped seeing the whole tracker.
        """
        with self._lock:
            self._complete = False
            if self._reason is None:
                self._reason = reason

    def snapshot(self) -> tuple[list[EligibleInput], bool, str | None]:
        """The entries, whether the read is whole, and why not."""
        with self._lock:
            return (list(self._entries), self._complete, self._reason)


def _kind_of(candidate: TrackedInput) -> QueueKind:
    """The ``QueueItem.kind`` for a candidate's input type."""
    if candidate.input_type == "pull-request":
        return "pull_request"
    return "issue"


def _pagination_cut(inputs: InputPort) -> bool:
    """Whether the tracker reports its pagination was cut.

    Production ports read every page, so this stays false there: only a
    cut pagination or an exceeded budget marks a read partial. Test and
    harness doubles may define a ``queue_pagination_truncated`` boolean
    attribute or zero-argument method to simulate a tracker that stops
    pagination early; the read then still holds what was seen with
    ``complete: false``.
    """
    signal: object = getattr(inputs, "queue_pagination_truncated", False)
    if callable(signal):
        try:
            return bool(signal())
        except Exception:
            return False
    return bool(signal)


def _expired(deadline: float | None) -> bool:
    """Whether the Queue Read ran out of its producer budget."""
    return deadline is not None and time.monotonic() >= deadline


def _claim_agent_id(
    config_agent_id: int | None, inputs: InputPort
) -> int | None:
    """The numeric Agent Identity the trusted-source scans use."""
    if config_agent_id is not None:
        return config_agent_id
    return inputs.agent_id


def _resolve_identity_mode(
    inputs: InputPort, identity_mode: IdentityMode | None
) -> IdentityMode:
    """The identity mode for this read, detected where not supplied.

    Reads only: the Agent Identity and the repository owner id, the same
    detection the sweep runs. A tracker that does not answer fails the
    whole read as ``unavailable``.
    """
    if identity_mode is not None:
        return identity_mode
    if isinstance(getattr(inputs, "account_id", None), str):
        return "dedicated"
    try:
        owner_id = inputs.fetch_repository_owner_id()
        agent = inputs.fetch_agent_identity()
        return detect_identity_mode(agent.account_id, owner_id)
    except CredentialFailure as exc:
        raise TrackerUnavailable(tracker_error_reason(exc)) from exc
    except RateLimitExhausted as exc:
        raise TrackerUnavailable(tracker_error_reason(exc)) from exc
    except Exception as exc:
        raise TrackerUnavailable("tracker_unreachable") from exc


def iter_pickup_eligible(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    claim_config: ClaimConfig,
    pickup: PickupConfig,
    *,
    identity_mode: IdentityMode,
    open_pull_requests: Sequence[TrackedInput] | None = None,
    deadline: float | None = None,
    progress: QueueProgress | None = None,
) -> list[tuple[TrackedInput, RoundHandoffOffer, InputComment]]:
    """Every pickup-eligible offer, in the order the sweep would claim.

    Evaluates the pickup-lane guards — the same predicate the Claim
    read-back revalidates — over the Pickup Label candidates. The remote
    verification stays with the claiming sweep: this enumeration never
    fetches the target mirror, so a Round Handoff counts as if its branch
    were available. The claiming sweep applies the verifier afterwards.
    """
    if not _valid_pickup_config(pickup) or claim_config.input_type != "issue":
        return []
    agent_id = _claim_agent_id(pickup.agent_id, inputs)
    if _expired(deadline):
        if progress is not None:
            progress.note_incomplete("the producer budget ran out")
        return []
    listed = inputs.list_issue_candidates(pickup.pickup_label)
    if _pagination_cut(inputs) and progress is not None:
        progress.note_incomplete("tracker pagination was cut")
    found_items: list[tuple[TrackedInput, RoundHandoffOffer, InputComment]] = []
    for candidate in sort_inputs(listed):
        if _expired(deadline):
            if progress is not None:
                progress.note_incomplete("the producer budget ran out")
            break
        comments = inputs.list_comments(candidate.number, candidate.input_type)
        found = newest_pickup_offer(
            comments,
            agent_id=agent_id,
            workflow_id=pickup.workflow_id,
            issue_number=candidate.number,
            format_marker=inputs.format_marker,
        )
        offer = found[0] if found is not None else None
        guard = _pickup_guard_reason(
            inputs,
            code_host,
            ledger,
            claim_config,
            pickup,
            candidate,
            offer,
            agent_id=agent_id,
            open_pull_requests=open_pull_requests,
        )
        if guard is not None or found is None or offer is None:
            continue
        found_items.append((candidate, offer, found[1]))
        if progress is not None:
            progress.publish(
                EligibleInput(
                    number=candidate.number,
                    kind=_kind_of(candidate),
                    lane=PICKUP_LANE,
                )
            )
    return found_items


def iter_relay_eligible(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    claim_config: ClaimConfig,
    relay: RelayConfig,
    *,
    identity_mode: IdentityMode,
    open_pull_requests: Sequence[TrackedInput] | None = None,
    on_ineligible: Callable[[int, str], None] | None = None,
    deadline: float | None = None,
    progress: QueueProgress | None = None,
) -> list[tuple[TrackedInput, RelayRecord, InputComment]]:
    """Every relay-eligible Relay, in the order the sweep would claim.

    Covers both receivers: pull-request candidates for a
    ``pull-request`` Workflow, issue candidates otherwise, each under the
    Relay-lane guards. ``on_ineligible`` reports the diagnosed signals
    (``relay-replaced``, ``relay-undeclared``) the claiming sweep would
    diagnose, with no Claim and no write.
    """
    if not _valid_relay_config(relay):
        return []
    if claim_config.input_type not in ("issue", "pull-request"):
        return []
    agent_id = _claim_agent_id(relay.agent_id, inputs)
    if _expired(deadline):
        if progress is not None:
            progress.note_incomplete("the producer budget ran out")
        return []
    if claim_config.input_type == "pull-request":
        listed = inputs.list_pull_request_candidates(relay.relay_label)
    else:
        listed = inputs.list_issue_candidates(relay.relay_label)
    if _pagination_cut(inputs) and progress is not None:
        progress.note_incomplete("tracker pagination was cut")
    found_items: list[tuple[TrackedInput, RelayRecord, InputComment]] = []
    for candidate in sort_inputs(listed):
        if _expired(deadline):
            if progress is not None:
                progress.note_incomplete("the producer budget ran out")
            break
        comments = inputs.list_comments(candidate.number, candidate.input_type)
        if claim_config.input_type == "pull-request":
            found = newest_terminal_pr_relay(
                comments,
                agent_id=agent_id,
                workflow_id=relay.workflow_id,
                relay_label=relay.relay_label,
                pull_number=candidate.number,
                format_marker=inputs.format_marker,
            )
        else:
            found = newest_terminal_relay(
                comments,
                agent_id=agent_id,
                workflow_id=relay.workflow_id,
                relay_label=relay.relay_label,
                issue_number=candidate.number,
                format_marker=inputs.format_marker,
            )
        record = found[0] if found is not None else None
        guard = _relay_guard_reason(
            inputs,
            code_host,
            ledger,
            claim_config,
            relay,
            candidate,
            record,
            agent_id=agent_id,
            open_pull_requests=open_pull_requests,
        )
        if guard is not None:
            if (
                on_ineligible is not None
                and guard in ("relay-replaced", "relay-undeclared")
            ):
                on_ineligible(candidate.number, guard)
            continue
        if found is None:
            continue
        found_items.append((candidate, found[0], found[1]))
        if progress is not None:
            progress.publish(
                EligibleInput(
                    number=candidate.number,
                    kind=_kind_of(candidate),
                    lane=RELAY_LANE,
                )
            )
    return found_items


def iter_resume_eligible(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    claim_config: ClaimConfig,
    resume: ResumeConfig,
    *,
    identity_mode: IdentityMode,
    open_pull_requests: Sequence[TrackedInput] | None = None,
    on_ineligible: Callable[[int, str], None] | None = None,
    deadline: float | None = None,
    progress: QueueProgress | None = None,
) -> list[tuple[TrackedInput, CiResumeRecord, InputComment]]:
    """Every resume-eligible CI Resume, in the order the sweep would claim.

    Pull-request candidates carrying the Resume Label under the
    Resume-lane guards (§23, ADR 0043): a settled CI or a Base Conflict on
    the recorded head. ``on_ineligible`` reports the diagnosed signals
    (``resume-replaced``, ``resume-undeclared``, ``resume-exhausted``).
    """
    if not _valid_resume_config(resume) or claim_config.input_type != "pull-request":
        return []
    agent_id = _claim_agent_id(resume.agent_id, inputs)
    if _expired(deadline):
        if progress is not None:
            progress.note_incomplete("the producer budget ran out")
        return []
    listed = inputs.list_pull_request_candidates(resume.resume_label)
    if _pagination_cut(inputs) and progress is not None:
        progress.note_incomplete("tracker pagination was cut")
    found_items: list[tuple[TrackedInput, CiResumeRecord, InputComment]] = []
    for candidate in sorted(listed, key=lambda held: (held.created_at, held.number)):
        if _expired(deadline):
            if progress is not None:
                progress.note_incomplete("the producer budget ran out")
            break
        comments = inputs.list_comments(candidate.number, candidate.input_type)
        found = newest_terminal_resume(
            comments,
            agent_id=agent_id,
            workflow_id=resume.workflow_id,
            resume_label=resume.resume_label,
            pull_number=candidate.number,
            format_marker=inputs.format_marker,
        )
        record = found[0] if found is not None else None
        guard = _resume_guard_reason(
            inputs,
            code_host,
            ledger,
            claim_config,
            resume,
            candidate,
            record,
            agent_id=agent_id,
            open_pull_requests=open_pull_requests,
        )
        if guard is not None:
            if on_ineligible is not None and guard in (
                "resume-replaced",
                "resume-undeclared",
                "resume-exhausted",
            ):
                on_ineligible(candidate.number, guard)
            continue
        if found is None:
            continue
        found_items.append((candidate, found[0], found[1]))
        if progress is not None:
            progress.publish(
                EligibleInput(
                    number=candidate.number,
                    kind=_kind_of(candidate),
                    lane=RESUME_LANE,
                )
            )
    return found_items


def iter_selection_eligible(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    config: ClaimConfig,
    *,
    identity_mode: IdentityMode,
    open_pull_requests: Sequence[TrackedInput] | None = None,
    deadline: float | None = None,
    progress: QueueProgress | None = None,
) -> list[TrackedInput]:
    """Every selection-eligible candidate, in §5.4 claim order.

    The same guards the Claim read-back re-runs, read fresh through the
    caller's own tracker instance. Selection writes nothing: an excluded
    candidate is left untouched.
    """
    if _expired(deadline):
        if progress is not None:
            progress.note_incomplete("the producer budget ran out")
        return []
    if config.input_type == "issue":
        listed = inputs.list_issue_candidates(config.selection_label)
    else:
        listed = inputs.list_pull_request_candidates(config.selection_label)
    if _pagination_cut(inputs) and progress is not None:
        progress.note_incomplete("tracker pagination was cut")
    eligible: list[TrackedInput] = []
    for candidate in sort_inputs(listed):
        if _expired(deadline):
            if progress is not None:
                progress.note_incomplete("the producer budget ran out")
            break
        guard = _guard_reason(
            inputs,
            code_host,
            ledger,
            config,
            candidate,
            identity_mode=identity_mode,
            open_pull_requests=open_pull_requests,
        )
        if guard is not None:
            continue
        eligible.append(candidate)
        if progress is not None:
            progress.publish(
                EligibleInput(
                    number=candidate.number,
                    kind=_kind_of(candidate),
                    lane=SELECTION_LANE,
                )
            )
    return eligible


def dedupe_queue_entries(
    entries: Sequence[EligibleInput],
) -> tuple[EligibleInput, ...]:
    """Every Eligible Input once, first lane wins, in Claim order.

    An input eligible in more than one lane lists once, under the lane
    the sweep would claim first; the sweep and ``queue list`` agree on
    which lane that is because both enumerate lane by lane in Claim
    order.
    """
    deduped: list[EligibleInput] = []
    seen: set[tuple[str, int]] = set()
    for entry in entries:
        key = (entry.kind, entry.number)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    return tuple(deduped)


def list_eligible_inputs(
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: AttemptLookup,
    config: ClaimConfig,
    *,
    pickup: PickupConfig | None = None,
    relay: RelayConfig | None = None,
    resume: ResumeConfig | None = None,
    identity_mode: IdentityMode | None = None,
    deadline: float | None = None,
    budget_seconds: float | None = QUEUE_PRODUCER_BUDGET_SECONDS,
    progress: QueueProgress | None = None,
) -> QueueEnumeration:
    """Every Eligible Input across the four lanes, in Claim order.

    Lane by lane — Pickup, Relay, CI Resume, then Selection. An input
    eligible in more than one lane lists once, under the lane the sweep
    would claim first. ``deadline`` is an absolute monotonic timestamp;
    where omitted, ``budget_seconds`` bounds the read instead (``None``
    reads unbounded). A tracker that cannot be read raises
    :class:`TrackerUnavailable`, never a zero count.
    """
    if deadline is None and budget_seconds is not None:
        deadline = time.monotonic() + budget_seconds
    own_progress = progress if progress is not None else QueueProgress()
    try:
        resolved_mode = _resolve_identity_mode(inputs, identity_mode)
        prefetched: Sequence[TrackedInput] | None = None
        if config.input_type == "issue" and config.skip_open_agent_pr:
            prefetched = code_host.list_open_pull_requests()
        if pickup is not None:
            iter_pickup_eligible(
                inputs,
                code_host,
                ledger,
                config,
                pickup,
                identity_mode=resolved_mode,
                open_pull_requests=prefetched,
                deadline=deadline,
                progress=own_progress,
            )
        if relay is not None:
            iter_relay_eligible(
                inputs,
                code_host,
                ledger,
                config,
                relay,
                identity_mode=resolved_mode,
                open_pull_requests=prefetched,
                deadline=deadline,
                progress=own_progress,
            )
        if resume is not None:
            iter_resume_eligible(
                inputs,
                code_host,
                ledger,
                config,
                resume,
                identity_mode=resolved_mode,
                open_pull_requests=prefetched,
                deadline=deadline,
                progress=own_progress,
            )
        iter_selection_eligible(
            inputs,
            code_host,
            ledger,
            config,
            identity_mode=resolved_mode,
            open_pull_requests=prefetched,
            deadline=deadline,
            progress=own_progress,
        )
    except TrackerUnavailable:
        raise
    except sqlite3.Error:
        raise
    except CredentialFailure as exc:
        raise TrackerUnavailable(tracker_error_reason(exc)) from exc
    except RateLimitExhausted as exc:
        raise TrackerUnavailable(tracker_error_reason(exc)) from exc
    except Exception as exc:
        raise TrackerUnavailable("tracker_unreachable") from exc
    published, whole, _ = own_progress.snapshot()
    deduped = dedupe_queue_entries(published)
    return QueueEnumeration(entries=deduped, count=len(deduped), complete=whole)
