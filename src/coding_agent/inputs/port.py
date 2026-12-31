"""The ``InputPort`` / ``IssueTrackerPort`` / ``CodeHostPort`` Protocols.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (Workflow
Inputs and selection: candidates are open inputs of the Workflow's type
carrying its Selection Label; selection writes nothing), §6 (the Claim is
an assignment plus a Claim Comment bearing an Attempt Marker with
``kind=claim``, read back before any Attempt exists), §7 (Gates re-read the
input; Drift and withdrawal end the Attempt), §14 (every external write is
an Effect Intent settled once: the key travels in the write's Attempt
Marker; lookups filter by the Agent Identity's numeric id; a write by
another account carrying our marker is not our receipt) and §18 (identity
mode detection from the Agent Identity's numeric id and the Target
Repository owner's id; the Worker never edits an input's title or body and
never applies a Selection Label — no port can express either).

Row ids: INP-1 … INP-20, OP-14 (with S7b), REC-22.

``InputPort`` is a claimable input, either an issue or a pull request;
``IssueTrackerPort`` extends it with the pull-request-to-issue link line;
``CodeHostPort`` extends the input surface with the Target Repository, its
pull requests and reviews, plus a ``pull_requests`` facet reusing
``InputPort`` for pull-request Workflows. Each port carries its own
identity operations through ``AgentIdentityPort``, because the agent has
a separate account in each system. In the v4 GitHub arrangement the single
``target:`` Workflow Configuration block wires both roles to GitHub: the
Worker holds two bindings — the Issue Tracker binding viewed as
``IssueTrackerPort`` and the Code Host binding viewed as ``CodeHostPort``
— over the same verified repository, credential and Agent Identity
(ADR 0038). The runtime threads the narrow port each call site needs:
issue selection, authorisation, Claim and tracker lifecycle writes use the
Issue Tracker port; pull-request input, repository reads, Git and delivery
use the Code Host surfaces.

The port is tracker-agnostic: `LabeledEvent` is the cross-tracker
authorisation surface of §5.1, whatever record the adapter sources it from
(a GitHub `labeled` timeline event; a Jira `labels` changelog entry).
`fetch_repository_owner_id` and the shared/dedicated identity-mode
detection built on it are GitHub-specific — a non-GitHub tracker has no
repository-owner identity, so only the dedicated rule applies
([ADR 0038](../../../docs/adr/0038-the-issue-tracker-and-the-code-host-are-reached-only-through-their-ports.md)).

There is deliberately no operation that applies the Selection Label and
none that edits an input's title or body — those two structural abstentions
(§18) hold because no port can express them, not because any caller
promises restraint.

The surface is partitioned so an issue tracker from a different vendor can
be swapped in without replacing pull-request and review handling:
``InputPort`` owns the claimable input (issue or pull request),
``IssueTrackerPort`` is the empty future seam over it, and ``CodeHostPort``
extends the input surface with the repository-host delivery operations. In
production one adapter implements all three; the runtime threads the narrow
port each call site needs.
"""

from __future__ import annotations

from typing import Literal, Protocol

from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.profile import CodeHostProfile

InputType = Literal["issue", "pull-request"]
"""The Workflow's one input type (§5.1)."""


from dataclasses import dataclass


@dataclass(frozen=True)
class TrackedInput:
    """One Workflow input as the tracker reports it (§5, §7).

    ``labels`` holds every label name; ``assignees`` holds every assignee
    login (any entry excludes at selection and at the Claim read-back).
    Pull-request-only facts are ``None`` for issues: ``draft``,
    ``merged``, ``head_sha`` (the Input Head once pinned), ``head_branch``
    and ``head_repo`` (the head repository's ``owner/name`` — a fork head
    is never eligible in the first release), and ``base_branch``.
    """

    number: int
    input_type: InputType
    title: str
    body: str
    is_open: bool
    labels: tuple[str, ...]
    assignees: tuple[str, ...]
    created_at: str
    author_login: str = ""
    author_id: int | None = None
    draft: bool = False
    merged: bool = False
    head_sha: str | None = None
    head_branch: str | None = None
    head_repo: str | None = None
    base_branch: str | None = None


@dataclass(frozen=True)
class LabeledEvent:
    """The latest ``labeled`` event for the Selection Label on one input (§5.1).

    The Claim read-back tests its actor under the detected identity mode;
    the actor, the time and the mode are recorded with the Attempt. ``None``
    where no such event exists: without an event there is no authorisation
    to test, so the Claim is refused. Jira authors carry the opaque
    ``actor_account_id`` and the verified ``actor_account_type``; GitHub
    authors leave both ``None``.
    """

    label: str
    actor_login: str
    actor_id: int | None
    actor_type: str
    created_at: str
    actor_account_id: str | None = None
    actor_account_type: str | None = None


@dataclass(frozen=True)
class AgentFacts:
    """The Agent Identity as the tracker reports it (§18)."""

    login: str
    account_id: int


@dataclass(frozen=True)
class InputComment:
    """One issue or pull-request comment as the tracker reports it (§6, §14).

    ``marker_present`` records whether the body carries the Attempt Marker
    the caller looked for. The lookup rule reads in one direction only: a
    comment by another account that carries our marker is not our receipt.
    ``created_at`` and ``updated_at`` carry the tracker's timestamps, so the
    Trusted Comment selector (§7.4, ADR 0035) can frame each comment's age
    and edits.
    """

    comment_id: int
    body: str
    author_login: str
    author_id: int | None = None
    marker_present: bool = False
    created_at: str = ""
    updated_at: str | None = None


@dataclass(frozen=True)
class InputReview:
    """One pull-request review as the tracker reports it (§14, OP-14).

    Published through the review API as a COMMENT event against an Input
    Head. ``marker_present`` records whether the body carries the Attempt
    Marker the caller looked for; authorship decides the same way as for
    comments.
    """

    review_id: int
    body: str
    author_login: str
    author_id: int | None = None
    commit_id: str | None = None
    marker_present: bool = False


@dataclass(frozen=True)
class InputPullRequest:
    """One pull request as the step-workflow tracker reports it (§10.5, §10.9, §14).

    ``marker_present`` records whether the body carries the Attempt Marker
    the caller looked for; the lookup rule reads in one direction only and
    filters by the Agent Identity, the same as comments and reviews.
    ``head_sha`` is the pull request head commit where the adapter reports
    it; ``merged`` records whether the pull request is merged.
    """

    number: int
    url: str
    title: str
    head_branch: str
    base_branch: str
    body: str
    state: str
    author_login: str
    author_id: int | None = None
    marker_present: bool = False
    draft: bool = False
    head_sha: str | None = None
    merged: bool = False
    node_id: str | None = None


@dataclass(frozen=True)
class AutoMergeState:
    """Whether GitHub native auto-merge is enabled on one pull request (§10.9).

    ``enabled`` is true where the pull request carries an auto-merge
    request; ``merge_method`` is the pending method (`merge` / `squash` /
    `rebase`) where enabled; ``merged`` records whether the pull request
    is already merged (auto-merge fulfilled).
    """

    enabled: bool
    merge_method: str | None = None
    merged: bool = False
    already_enabled: bool = False
    """Set only by an enable call that found the request already landed
    (enabled or merged) and wrote nothing (§10.9, GitLab)."""


@dataclass(frozen=True)
class CiActionsJob:
    """One GitHub Actions job as the code host reports it (ADR 0040, §10.10).

    ``workflow_name`` and ``job_name`` identify the check as
    ``(workflow name, job name)``; ``status`` is the job status
    (``queued``/``in_progress``/``completed`` …) and ``conclusion`` its
    conclusion where completed (``success``/``failure``/… or ``None``
    while in flight).
    """

    job_id: int
    run_id: int
    workflow_name: str
    job_name: str
    status: str
    conclusion: str | None
    head_sha: str
    details_url: str
    raw_status: str | None = None
    """The provider's verbatim status (GitLab pipeline job states, ADR 0050)."""

    allow_failure: bool | None = None
    """Whether the provider marks the check optional (GitLab jobs, ADR 0050)."""


@dataclass(frozen=True)
class CiCommitStatus:
    """One commit status as the code host reports it (ADR 0040, §10.10)."""

    context: str
    state: str
    description: str | None
    target_url: str
    head_sha: str
    status_id: int | None = None
    raw_status: str | None = None
    """The provider's verbatim status (GitLab commit statuses, ADR 0050)."""

    allow_failure: bool | None = None
    """Whether the provider marks the check optional (GitLab statuses, ADR 0050)."""


@dataclass(frozen=True)
class BaseConflictState:
    """One pull request mergeability as the code host reports it (ADR 0043)."""

    mergeable: bool | None
    mergeable_state: str
    head_sha: str | None = None
    base_sha: str | None = None


@dataclass(frozen=True)
class ClosingIssueReference:
    """One issue the Code Host itself says a pull request will close (ADR 0046).

    ``repository`` is the issue's repository as ``owner/name`` where the
    host reports one (GitHub cross-repository closing references named in
    the pull-request body). Where the issue is in another
    repository/project the adapter reports a value distinct from the
    target repository (an adapter-specific sentinel where the host
    reports no repository name), so the caller resolves the reference
    to ``another-repository`` rather than pinning a local issue.
    """

    number: int
    repository: str = ""


class AutoMergeUnavailable(Exception):
    """Enabling auto-merge is refused without an operational failure (§10.9).

    The repository has "Allow auto-merge" off, or the pull request is not
    eligible (a draft, closed, or merged pull request): the step ends
    `unavailable`, never `error`. Anything else (a refused permission, a
    timeout, a transport failure) stays an operational `error`.
    """


class AgentIdentityPort(Protocol):
    """The Agent Identity and Target Repository every port can use (§2.1, §14, §18)."""

    @property
    def target_repo(self) -> str:
        """The Target Repository, ``owner/name`` (§2.1)."""
        ...

    @property
    def agent_login(self) -> str:
        """The Agent Identity's login: the only login assigned or removed."""
        ...

    @property
    def agent_id(self) -> int | None:
        """The Agent Identity's numeric id; lookups filter by it where known."""
        ...

    def fetch_agent_identity(self) -> AgentFacts:
        """Resolve the Agent Identity: login and numeric id (§18)."""
        ...

    def fetch_repository_owner_id(self) -> int:
        """Resolve the Target Repository owner's numeric id (§18).

        Compared with the Agent Identity's id, this decides the identity
        mode — no YAML key selects it. GitHub-specific: only the GitHub
        adapter implements it; other trackers apply the dedicated-only
        rule without detection.
        """
        ...


class InputPort(AgentIdentityPort, Protocol):
    """The claimable input, issue or pull request (§5, §6, §7, §14, §15.3)."""

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        """Read one input with every guard and Gate fact (§5, §7)."""
        ...

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        """List the open issues carrying ``selection_label`` (§5.2).

        Read-only: selection writes nothing, including for an input
        carrying both the Selection Label and an end label.
        """
        ...

    def list_pull_request_candidates(
        self, selection_label: str
    ) -> list[TrackedInput]:
        """List the open pull requests carrying ``selection_label`` (§5.2).

        Read-only: selection writes nothing. Fork pull requests are
        reported with their foreign ``head_repo`` so the guard excludes
        them; they are never claimed.
        """
        ...

    def read_labeled_event(
        self, number: int, input_type: InputType, label: str
    ) -> LabeledEvent | None:
        """Read the latest ``labeled`` event for ``label`` on one input (§5.1).

        The GitHub adapter reads the ``labeled`` timeline event; another
        tracker's adapter sources the same shape from its own record (a
        Jira ``labels`` changelog entry with direct addition evidence
        only and no status-transition fallback).
        ``None`` where no such event exists: the Claim is refused, because
        there is no authorisation to test.
        """
        ...

    def has_open_blocker(
        self, number: int, input_type: InputType, *, description_blockers: bool = False
    ) -> bool:
        """Whether the input has an open native blocker (§5.2).

        ``description_blockers`` is the Workflow's
        ``input.description-blockers`` setting (§5.3): where a tracker
        honours blockers declared in the description (the GitLab
        tracker), a declared blocker counts exactly like a native one;
        every other tracker has a native surface and ignores the flag.
        """
        ...

    def assign_input(self, number: int, input_type: InputType) -> None:
        """Assign the Agent Identity: the Claim's first write (§6, P-CLM-1).

        Adds no label and writes no comment.
        """
        ...

    def unassign_input(self, number: int, input_type: InputType) -> None:
        """Remove the Agent Identity's assignment, only the Worker's own (§6)."""
        ...

    def format_marker(self, marker: AttemptMarker) -> str:
        """Render an Attempt Marker to its embedded text form (§14.1).

        The GitHub adapter returns today's HTML comment line; another
        vendor renders its own embedding. Core renders bodies through this
        method and never formats marker text itself.
        """
        ...

    @property
    def handoff_record_version(self) -> int:
        """The Round Handoff terminal-record version this tracker writes (§8).

        1 is the line-based v1 record (GitHub and Jira trackers, and test
        fakes); 2 is the GitLab v2 record — padded base64url of strict
        UTF-8 JSON — whose lines GitLab's Quick-Action escaping cannot
        alter (#995). Intake accepts both versions strictly; core renders
        the handoff section through this capability and never branches on
        the provider itself (ADR 0038).
        """
        ...

    def post_claim_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        """Post the Claim Comment bearing the Attempt Marker (§6.1)."""
        ...

    def list_comments(
        self, number: int, input_type: InputType
    ) -> list[InputComment]:
        """List the input's comments, oldest first (§6.1, §14)."""
        ...

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        """Find our comment by Attempt Marker (§14).

        Scans the full list and returns the one carrying ``marker`` and
        whose author is the Agent Identity — filtered by the numeric id
        where it is known, otherwise by login. ``None`` where no such
        comment exists.
        """
        ...

    def find_comments_by_body_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> list[InputComment]:
        """Find every Agent-authored comment whose body carries ``marker``.

        The plural, body-text form of :meth:`find_comment_by_marker`
        (#966): scans the complete paginated list and returns *all*
        comments whose body contains the rendered marker and whose
        author is the Agent Identity by this provider's own rule
        (numeric id or login; Jira's opaque ``accountId``). Claim
        recovery filters this authoritative set by the per-Claim token
        recorded in its intent, so two Workers sharing one identity
        and Attempt id never settle on the first marker match.
        """
        ...

    def delete_comment(
        self, number: int, input_type: InputType, comment_id: int
    ) -> None:
        """Delete one of the Worker's own comments (§6.2, §16.2).

        The parent input is named explicitly so the delete is addressed
        to that input's own collection after a restart, with no
        process-local parent map. Naturally idempotent: a comment
        already absent is the successful no-op, not a failure.
        """
        ...

    def post_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        """Post one comment on the input, body already rendered (§10.7)."""
        ...

    def remove_label(self, number: int, input_type: InputType, label: str) -> None:
        """Remove one label from the input (§15.3).

        Idempotent: a label already absent is the successful no-op, not a
        failure. The Worker never applies a Selection Label (§18): the port
        cannot express that write, and finalisation filters it at runtime.
        """
        ...

    def add_labels(
        self, number: int, input_type: InputType, labels: tuple[str, ...]
    ) -> None:
        """Apply end labels declared for the Terminal Outcome (§15.3).

        Empty is a no-op. The runtime guard in finalisation drops the
        Workflow's own Selection Label before this is called (REC-26).
        """
        ...


class IssueTrackerPort(InputPort, Protocol):
    """The Issue Tracker: where the issues a Workflow works live.

    Row ids: INP-14 (the link line), with INP-1 … INP-13, INP-19, INP-20
    inherited from :class:`InputPort`.
    """

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        """The pull-request-to-issue link line for issue ``ref`` (§10.5).

        ``ref`` is the issue reference without vendor syntax; the adapter
        composes the vendor link line through its :class:`CodeHostProfile`
        (today's closing keyword). A draft carries the non-closing line.
        Core passes semantic fields and never formats vendor text itself.
        """
        ...


class CodeHostPort(IssueTrackerPort, Protocol):
    """The Code Host: the Target Repository, its pull requests and reviews.

    Row ids: INP-15 … INP-18, OP-14 (with S7b), REC-22 (§5.3, §7, §10.5,
    §10.6, §14, §18), with the issue-tracker surface inherited. Extends
    :class:`IssueTrackerPort` so one GitHub object can serve every port in
    the v4 arrangement; the runtime still threads the narrow port each call
    site needs, and the Worker holds two bindings (tracker and code host)
    even where both are GitHub-backed.
    """

    @property
    def profile(self) -> CodeHostProfile:
        """This host's facts: body limit, workflows paths, link rendering."""
        ...

    @property
    def pull_requests(self) -> InputPort:
        """The pull-request facet: pull-request Workflows claim through it."""
        ...

    def fetch_base_tip(self, base_branch: str) -> str:
        """Resolve the base-branch tip at Claim (§7.1, §7.2)."""
        ...

    def list_closing_issue_references(
        self, number: int
    ) -> tuple[ClosingIssueReference, ...]:
        """List the issues this pull request will close, per the host (§7.4).

        Read-only: the host's own closing references (GitHub's
        ``closingIssuesReferences``), never a search of free text for
        numbers. A failed read raises; the caller treats the linked
        issue as absent with reason ``unreadable`` (ADR 0046).
        """
        ...

    def list_open_pull_requests(self) -> list[TrackedInput]:
        """List every open pull request with its body (§5.3).

        Read-only: the ``skip-open-agent-pr`` scan looks for the Agent
        Identity's open pull request bearing an issue's Attempt Marker.
        """
        ...

    def publish_review(
        self, number: int, *, commit_id: str, body: str, marker: AttemptMarker
    ) -> InputReview:
        """Publish a COMMENT-event review against ``commit_id`` (§10.6).

        The review API, never the pull-request body. Approve and
        request-changes are not in the catalog.
        """
        ...

    def list_reviews(self, number: int) -> list[InputReview]:
        """List the pull request's reviews, oldest first (§14)."""
        ...

    def find_review_by_marker(
        self, number: int, marker: AttemptMarker
    ) -> InputReview | None:
        """Find our review by Attempt Marker (§14).

        The same authorship rule as comments: a review by another account
        carrying our marker is not our receipt.
        """
        ...

    def open_pull_request(
        self,
        *,
        title: str,
        head_branch: str,
        base_branch: str,
        body: str,
        draft: bool = False,
        marker: AttemptMarker,
    ) -> InputPullRequest:
        """Open one pull request from ``head_branch`` (§10.5, §14).

        The title is the fixed runtime template over the Target Issue title
        and the body is the rendered publication body. ``draft`` opens a
        draft; the ready/draft delivery reference is already in the body.
        """
        ...

    def find_pull_request(
        self, head_branch: str, marker: AttemptMarker
    ) -> InputPullRequest | None:
        """Find our pull request by head branch and Attempt Marker (§14).

        Open preferred where both states match; a pull request by another
        account carrying our marker is not our receipt.
        """
        ...

    def fetch_pull_request(self, number: int) -> InputPullRequest | None:
        """Fetch one pull request by number, or ``None`` where absent (§10.9)."""
        ...

    def find_delivery_pull_request(
        self, head_branch: str
    ) -> InputPullRequest | None:
        """Find our delivery pull request for ``head_branch`` (§10.9).

        The Attempt branch names exactly one pull request; the lookup
        filters by the Agent Identity like every other receipt lookup, but
        needs no Attempt Marker — the auto-merge write carries none.
        Open is preferred; a closed or merged pull request is still
        returned so the caller can report `unavailable` or
        `already-enabled` with its number instead of `None`.
        """
        ...

    def fetch_auto_merge(self, number: int) -> AutoMergeState | None:
        """Read the pull request's native auto-merge state (§10.9, §14.2).

        ``None`` where the pull request has no auto-merge request and is
        not merged; a merged pull request reports ``merged=True``.
        """
        ...

    def enable_auto_merge(
        self, number: int, merge_method: str, *, sha: str | None = None
    ) -> AutoMergeState:
        """Turn on native auto-merge for the pull request (§10.9).

        ``merge_method`` is `merge` / `squash` / `rebase`. ``sha`` is the
        validated, pushed head revision: GitLab requires it so a head that
        moved since the last check is never merged; GitHub ignores it.
        Raises :class:`AutoMergeUnavailable` where the repository/host has
        auto-merge off or the pull request is not eligible; any other
        failure is an operational error.
        """
        ...

    def auto_merge_disabled_by_other(self, number: int) -> bool:
        """Whether a non-Agent actor disabled auto-merge on the pull request (§10.9).

        Reads the pull request timeline for ``AUTO_MERGE_DISABLED_EVENT``
        entries whose actor is not the Agent Identity. ``True`` means a
        human disabled auto-merge: a reversal that is never re-created —
        the caller ends ``already-enabled`` without a write. A disable by
        the Agent Identity itself, or by GitHub with no human actor, is
        not a reversal. ``False`` where the timeline holds no such event.
        """
        ...

    def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
        """List Actions jobs for the Input Head (ADR 0040, §10.10).

        Read-only: every Actions job whose run is for ``head_sha``,
        latest per ``(workflow name, job name)``. A failed read excludes
        the candidate at selection (fail-closed) and ends the operation
        ``error``.
        """
        ...

    def list_ci_commit_statuses(self, head_sha: str) -> list[CiCommitStatus]:
        """List commit statuses for the Input Head (ADR 0040, §10.10).

        Read-only: the combined status entries for ``head_sha``.
        """
        ...

    def fetch_base_conflict(self, number: int) -> BaseConflictState:
        """Read one pull request mergeability at this moment (ADR 0043)."""
        ...

    def fetch_ci_job_log(self, job_id: int) -> str:
        """Fetch one Actions job log as text (ADR 0040, §10.10).

        Read-only: the full log for a failed job; the operation caps the
        model-visible tail and stores the full text in the Attempt Archive.
        """
        ...
__all__ = [
    "AgentFacts",
    "AgentIdentityPort",
    "AttemptMarker",
    "AutoMergeState",
    "AutoMergeUnavailable",
    "BaseConflictState",
    "CiActionsJob",
    "CiCommitStatus",
    "ClosingIssueReference",
    "CodeHostPort",
    "InputComment",
    "InputPort",
    "InputPullRequest",
    "InputReview",
    "InputType",
    "IssueTrackerPort",
    "LabeledEvent",
    "TrackedInput",
]
