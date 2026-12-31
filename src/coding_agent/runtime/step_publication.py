"""Publishing Runtime Operations for the step-workflow runtime: ``open-pull-request``,
``publish-review``, ``post-comment`` and ``enable-auto-merge`` (plus the
publication-body template).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.1 (the
closed catalog and its preconditions: ``requires`` for the revision being
published, the Gate before a write), §10.5 (``open-pull-request``: the fixed
runtime title template over the Target Issue title, the ``document`` body,
``draft`` per ``with.draft``, the ready/draft closing keyword,
``already-open``), §10.6 (``publish-review`` through the GitHub review API
as a COMMENT event against the current Input Head, ``stale-head`` on a moved
head), §10.7 (``post-comment``: one comment on the input), §10.9
(``enable-auto-merge``: GitHub native auto-merge on the delivery pull
request, ``enabled`` / ``already-enabled`` / ``unavailable``), §14.1 (every
write has an Effect Intent keyed ``(Attempt, step, n, ordinal)`` with the
rendered payload and expected target state, written after the Gate
immediately before the write, and an Effect Receipt) and §14.4 (the
publication-body template: the ``document`` verbatim, the provenance
footer, the Attempt Marker; only the ``document`` is truncated; the
rendered body is recorded with its Effect Intent).

Slice S7b of ``docs/plan/step-workflow-implementation-plan.md``. Reuses the
renderers and the Attempt Marker in ``runtime/publication.py``, the
``ValidationRegistry``/``Gate``/``AttemptWorkspaceGit`` seams in
``runtime/step_operations.py`` and ``runtime/workspace_git.py``,
and the tracker port in ``inputs/port.py``.
Additive: until the S10 cutover the released Worker keeps running the MVP
runtime and nothing here is reachable from ``agent run``; the compiled
Workflow graph calls these executors only when a run injects a
:class:`PublishingOperationRunner`.

Matrix row ids: OP-7 … OP-12, OP-14 (with S6), OP-17 … OP-20, REC-4 (with S2).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from coding_agent.inputs.errors import CredentialFailure
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    AutoMergeUnavailable,
    CodeHostPort,
    InputComment,
    InputPort,
    InputPullRequest,
    InputReview,
    InputType,
)
from coding_agent.inputs.profile import GITHUB_PROFILE
from coding_agent.ledger.protocols import PublicationLedger, PublishingOperationLedger
from coding_agent.runtime.effects.driver import (
    EffectGuards,
    EffectIdentity,
    EffectPayload,
    EffectPorts,
    Failed,
    Landed,
    NotPerformed,
    Performed,
    drive_effect,
)
from coding_agent.runtime.effects.modules import (
    AutoMergeTarget,
    CommentTarget,
    PullRequestTarget,
    ReviewTarget,
)
from coding_agent.runtime.effects.registry import (
    ENABLE_AUTO_MERGE,
    OPEN_PULL_REQUEST,
    POST_COMMENT,
    PUBLISH_REVIEW,
    STEP_EFFECT_OPERATIONS,
)
from coding_agent.runtime.step_operations import (
    GateChecker,
    GateFailed,
    LocalOperationRunner,
    OperationExecution,
    ValidationRegistry,
    tree_identity,
    verify_claimed_handoff,
)
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit
from coding_agent.workflow.schema import (
    DEFAULT_AUTO_MERGE_METHOD,
    DEFAULT_TRUSTED_COMMENT_MAX_CHARS,
    WorkflowStep,
)


@dataclass(frozen=True)
class PublicationContext:
    """The inputs shared by the three publication operations (§10.5-§10.7)."""

    attempt_id: str
    workflow_id: str
    input_number: int
    config_digest: str
    inputs: InputPort
    code_host: CodeHostPort
    with_body: str | None = None
    with_requires: tuple[tuple[str, str], ...] = ()
    validation_registry: ValidationRegistry | None = None
    tree_id: str | None = None
    gate: GateChecker | None = None
    claim_active: bool = True
    ledger: PublicationLedger | None = None
    step_id: str = "publication"
    seq: int = 1
    input_type: InputType | None = None
    workflow_steps: Mapping[str, WorkflowStep] = field(default_factory=dict)
    """The Workflow's steps, to resolve a ``with.body`` field's type.

    A ``trusted-document`` body is rechecked against
    ``trusted_comment_max_chars`` before any Effect Intent (ADR 0051);
    empty (the default) leaves every body a plain ``document``.
    """
    trusted_comment_max_chars: int = DEFAULT_TRUSTED_COMMENT_MAX_CHARS
    """The effective per-comment Trusted Comment limit (ADR 0051)."""


@dataclass(frozen=True)
class PullRequestBranches:
    """The branches and Base Revision a pull request is opened from."""

    attempt_branch: str
    base_branch: str
    base_revision: str


@dataclass(frozen=True)
class ClaimedRevision:
    """The Claim-pinned handoff coordinates for an inherited pull request."""

    claimed_work_commit: str | None = None
    claimed_ref: str | None = None
    claimed_base_revision: str | None = None


PUBLISHING_OPERATIONS = STEP_EFFECT_OPERATIONS
"""The S7b publishing operations this slice executes for real (§10.5–§10.9)."""

GITHUB_BODY_CHAR_LIMIT = GITHUB_PROFILE.max_body_chars
"""The host body limit for pull requests, reviews and comments (§14.4, OP-19).

An alias for today's host profile value: a rendered publication body never
exceeds the host limit — only the ``document`` is truncated, with an
explicit marker and a pointer to the Step Artifact, while the delivery
reference, the provenance footer and the Attempt Marker stay intact.
Executors read the live limit from the tracker's own
:class:`CodeHostProfile` instead of this alias.
"""

OPEN_PULL_REQUEST_KIND = "open-pull-request"
PUBLISH_REVIEW_KIND = "publish-review"
POST_COMMENT_KIND = "post-comment"
ENABLE_AUTO_MERGE_KIND = "enable-auto-merge"

OpenPullRequestResultName = Literal[
    "opened", "already-open", "unavailable-revision", "requirement-unmet", "error"
]
PublishReviewResultName = Literal["published", "stale-head", "requirement-unmet", "error"]
PostCommentResultName = Literal["posted", "requirement-unmet", "error"]
EnableAutoMergeResultName = Literal[
    "enabled", "already-enabled", "unavailable", "requirement-unmet", "error"
]


class DocumentResolutionError(Exception):
    """A ``with.body`` reference resolved to no ``document`` text (§10.1).

    The operation ends ``error`` without attempting a write: a missing
    document is a malformed publication, never an empty one.
    """


def resolve_document(
    ledger: PublicationLedger, attempt_id: str, with_body: str | None
) -> tuple[str, str]:
    """Resolve a ``with.body`` reference to its ``document`` text (§10.1).

    ``with.body`` names ``<step>.<result>.<field>``; the text is the latest
    Step Execution of ``<step>`` whose Step Result is ``<result>``, read from
    its payload's ``<field>``, which must be a string. Returns the text and
    the Step Artifact reference (``<step>.<seq>.<field>``) the truncation
    pointer names (OP-19). Raises :class:`DocumentResolutionError` where the
    reference is malformed or names no string ``document``.
    """
    if with_body is None:
        raise DocumentResolutionError("no with.body names the publication document")
    parts = with_body.split(".")
    if len(parts) != 3 or not all(parts):
        raise DocumentResolutionError(
            f"with.body {with_body!r} is not a <step>.<result>.<field> reference"
        )
    step_id, result_name, field_name = parts
    latest_seq = -1
    latest_text: str | None = None
    for record in ledger.list_step_executions(attempt_id):
        if record.step_id != step_id or record.result != result_name:
            continue
        payload = record.payload or {}
        candidate = payload.get(field_name)
        if not isinstance(candidate, str):
            continue
        if record.seq >= latest_seq:
            latest_seq = record.seq
            latest_text = candidate
    if latest_text is None:
        raise DocumentResolutionError(
            f"with.body {with_body!r} names no string document in the Run Ledger"
        )
    return latest_text, f"{step_id}.{latest_seq}.{field_name}"


def pull_request_title_for_issue(issue_title: str) -> str:
    """The fixed runtime pull-request title template over the issue title (§10.5).

    Neither YAML nor the model sets the title (``with.title`` is refused at
    validation, CFG-35): the title is the Target Issue title verbatim.
    """
    return issue_title


def provenance_footer(
    *,
    attempt_id: str,
    workflow_id: str,
    step_id: str,
    config_digest: str,
    revision_label: str | None,
    revision: str | None,
) -> str:
    """The provenance footer appended after every publication ``document`` (§14.4).

    It carries the Attempt id, the Workflow id, the publishing step id, the
    Effective Configuration digest and the revision: the Base Revision for a
    pull request, the reviewed Input Head for a review, none for a comment.
    Validation evidence is never added: it belongs to the Workflow's
    ``document`` (OP-18).
    """
    lines = [
        "---",
        f"Attempt: {attempt_id}",
        f"Workflow: {workflow_id}",
        f"Step: {step_id}",
        f"Configuration: {config_digest}",
    ]
    if revision_label is not None and revision is not None:
        lines.append(f"{revision_label}: `{revision}`")
    return "\n".join(lines)


def _is_gitlab_code_host(code_host: object) -> bool:
    """Whether the Code Host is GitLab — the delivery-safeguard key (§10.5).

    GitLab delivery safeguards (the Quick Action refusal, the
    pre-create Claim/Gate/source-revision recheck, the pinned
    project/description in the create Intent and the stored-body
    read-back) follow the Code Host alone. They are never inferred
    from a tracker attribute — in particular not from the Jira-only
    ``project`` key — so a GitLab tracker paired with the GitLab host
    gets every safeguard the Jira pairing gets. The explicit adapter
    marker wins, then the host profile label, then the numeric
    project id only a GitLab host carries.
    """
    if getattr(code_host, "is_gitlab_code_host", False) is True:
        return True
    profile = getattr(code_host, "profile", None)
    if getattr(profile, "host_label", None) == "GitLab":
        return True
    project_id = getattr(code_host, "project_id", None)
    return isinstance(project_id, int) and not isinstance(project_id, bool)


def _is_jira_tracker(inputs: object) -> bool:
    """Whether the Issue Tracker is Jira — the key-link duty (§10.5).

    The adapter marker wins; a tracker rendering its own issue
    Markdown link, or exposing the pinned site and project together,
    is Jira by its own surface. This decides only the Jira duties
    (key link, closing-directive refusal); it never gates a GitLab
    delivery safeguard.
    """
    if getattr(inputs, "is_jira_tracker", False) is True:
        return True
    if callable(getattr(inputs, "issue_markdown_link", None)):
        return True
    site = getattr(inputs, "site_url", None)
    project = getattr(inputs, "project", None)
    return (
        isinstance(site, str)
        and bool(site)
        and isinstance(project, str)
        and bool(project)
    )


def _jira_issue_key(inputs: object, input_number: int) -> str:
    """The Jira issue key for ``input_number`` via the tracker port."""
    delivery = getattr(inputs, "delivery_reference", None)
    if callable(delivery):
        try:
            rendered = delivery(str(input_number))
        except Exception:
            rendered = None
        if isinstance(rendered, str) and rendered:
            return rendered
    project = getattr(inputs, "project", "")
    if isinstance(project, str) and project:
        return f"{project}-{input_number}"
    return str(input_number)


def _jira_site_url(inputs: object) -> str | None:
    """The pinned Jira site root, where the tracker exposes it."""
    site = getattr(inputs, "site_url", None)
    if isinstance(site, str) and site:
        return site.rstrip("/")
    client = getattr(inputs, "client", None)
    base = getattr(client, "base_url", None)
    if isinstance(base, str) and base:
        return base.rstrip("/")
    return None


def _jira_markdown_link(inputs: object, input_number: int) -> tuple[str, str]:
    """The issue key and its explicit pinned-site Markdown link."""
    key = _jira_issue_key(inputs, input_number)
    link = getattr(inputs, "issue_markdown_link", None)
    if callable(link):
        try:
            rendered = link(key)
        except Exception:
            rendered = None
        if isinstance(rendered, str) and rendered:
            return key, rendered
    site = _jira_site_url(inputs)
    if site:
        return key, f"[{key}]({site}/browse/{key})"
    return key, key


def _tracker_delivery_reference(
    inputs: object, code_host: object, input_number: int, *, draft: bool
) -> str:
    """The closing reference from the Issue Tracker (§10.5).

    The reference follows the tracker: a GitLab tracker renders
    the closing-keyword line ready and the non-closing line draft, through its profile.
    A tracker answering with only the bare number (a Code Host
    serving its own issue facet before the profile rendering above)
    falls back to the Code Host profile's rendering of that number.
    Neither path formats a Jira key: the Jira link is built by
    :func:`_jira_markdown_link` before this is reached.
    """
    delivery = getattr(inputs, "delivery_reference", None)
    if callable(delivery):
        rendered: object = None
        try:
            rendered = delivery(str(input_number), draft=draft)
        except TypeError:
            try:
                rendered = delivery(str(input_number))
            except Exception:
                rendered = None
        except Exception:
            rendered = None
        if isinstance(rendered, str) and rendered and rendered != str(input_number):
            return rendered
    profile = getattr(code_host, "profile", None)
    render = getattr(profile, "delivery_reference", None)
    if callable(render):
        rendered = render(str(input_number), draft=draft)
        if isinstance(rendered, str) and rendered:
            return rendered
    host_delivery = getattr(code_host, "delivery_reference", None)
    if callable(host_delivery):
        rendered = host_delivery(str(input_number), draft=draft)
        if isinstance(rendered, str) and rendered:
            return rendered
    return str(input_number)


def _reject_gitlab_quick_actions(document: str) -> str | None:
    """Refuse a document carrying an active GitLab Quick Action (§10.5).

    The one shape-based detector (#881, as #876 decides) lives in
    ``coding_agent.inputs.gitlab_tracker`` — the same detector the GitLab
    tracker escapes composed notes with. A slash-command line outside a
    fenced code block is active whatever the command word; no fixed list
    is kept here. Publication runs this over the final rendered
    description, after truncation, before any create intent is recorded.
    """
    from coding_agent.inputs.gitlab_tracker import find_gitlab_quick_action

    found = find_gitlab_quick_action(document)
    if found is not None:
        return f"error: the document carries an active GitLab Quick Action ({found!r})"
    return None


def _reject_jira_closing_directives(document: str, issue_key: str) -> str | None:
    """Refuse a document carrying a Jira closing directive.

    Fenced lines are not directives GitLab executes or a reader
    acts on, so — like the Quick Action detector — only lines
    outside a fence are scanned.
    """
    import re as _re

    from coding_agent.inputs.gitlab_tracker import (
        fenced_line_indices,
        split_markdown_lines,
    )

    lines = split_markdown_lines(document)
    fenced = fenced_line_indices(lines)
    document = "\n".join(
        line for index, line in enumerate(lines) if index not in fenced
    )

    project_prefix = issue_key.split("-")[0] if "-" in issue_key else ""
    patterns = [
        r"(?i)\b(?:closes?|fixes?|resolves?|implements?)\s+[A-Z][A-Z0-9_]+-\d+",
        r"(?i)\b(?:closes?|fixes?|resolves?)\s+#\d+",
        r"(?i)\b[A-Z][A-Z0-9_]+-\d+\s+#(?:close|done|resolve|closed|resolved)\b",
    ]
    for pattern in patterns:
        match = _re.search(pattern, document)
        if match:
            # Only refuse where the directive names this project or a generic close.
            if project_prefix and project_prefix in match.group(0):
                return (
                    "error: the document carries a Jira closing directive "
                    f"({match.group(0)!r})"
                )
            if "#" in match.group(0):
                return (
                    "error: the document carries a Jira closing directive "
                    f"({match.group(0)!r})"
                )
    # A bare GitHub-style closing keyword is also a closing directive here.
    generic = _re.search(r"(?i)\bcloses\s+#\d+", document)
    if generic:
        return (
            "error: the document carries a Jira closing directive "
            f"({generic.group(0)!r})"
        )
    return None


def truncate_document(
    document: str, *, artifact_ref: str, budget: int
) -> str:
    """Truncate only the ``document`` to fit ``budget`` characters (§14.4, OP-19).

    A document within budget is returned verbatim. Beyond it, the head is
    kept with an explicit truncation marker naming the full size and a
    pointer to the Step Artifact in the Attempt Archive — the closing
    keyword, footer and marker are never truncated because they live outside
    the ``document``.
    """
    if len(document) <= budget:
        return document
    if budget <= 0:
        marker = (
            f"... [truncated: {len(document)} characters total, "
            f"{len(document)} omitted; full document is Step Artifact "
            f"{artifact_ref} in the Attempt Archive]"
        )
        return marker
    omitted = len(document) - budget
    return (
        f"{document[:budget]}\n"
        f"... [truncated: {len(document)} characters total, {omitted} omitted; "
        f"full document is Step Artifact {artifact_ref} in the Attempt Archive]"
    )


def _fit_document(
    document: str,
    *,
    artifact_ref: str,
    assemble: Callable[[str], str],
    fixed: str,
    max_body_chars: int = GITHUB_BODY_CHAR_LIMIT,
) -> str:
    """Render the ``document`` part so ``fixed`` + it fits the limit (§14.4).

    The truncation marker itself takes space, so one pass can still exceed
    the host limit; the budget shrinks by the overflow until the assembled
    body fits. The budget only ever shrinks, so the loop terminates.
    Executors pass the tracker's own profile limit; the default is today's
    host value.
    """
    budget = max_body_chars - len(fixed)
    rendered = truncate_document(document, artifact_ref=artifact_ref, budget=budget)
    body = assemble(rendered)
    while len(body) > max_body_chars and budget > 0:
        budget = max(0, budget - (len(body) - max_body_chars))
        rendered = truncate_document(
            document, artifact_ref=artifact_ref, budget=budget
        )
        body = assemble(rendered)
    return rendered


def render_open_pull_request_body(
    *,
    document: str,
    artifact_ref: str,
    attempt_id: str,
    workflow_id: str,
    step_id: str,
    config_digest: str,
    delivery_reference: str,
    base_revision: str,
    effect_marker: str,
    max_body_chars: int = GITHUB_BODY_CHAR_LIMIT,
) -> str:
    """Render a pull-request body from the fixed template (§10.5, §14.4, OP-18).

    The delivery reference line (composed by the tracker's
    ``delivery_reference`` from the issue reference — core never formats
    vendor keyword text itself), then the ``document`` verbatim (truncated
    only to fit the host limit, OP-19), then the provenance footer carrying
    the Base Revision, then the Attempt Marker. The runtime adds no
    validation evidence and never rewrites model-authored text (OP-20).
    """
    keyword = delivery_reference
    footer = provenance_footer(
        attempt_id=attempt_id,
        workflow_id=workflow_id,
        step_id=step_id,
        config_digest=config_digest,
        revision_label="Base Revision",
        revision=base_revision,
    )
    fixed = f"{keyword}\n\n\n{footer}\n{effect_marker}"
    rendered_document = _fit_document(
        document,
        artifact_ref=artifact_ref,
        assemble=lambda part: f"{keyword}\n\n{part}\n\n{footer}\n{effect_marker}",
        fixed=fixed,
        max_body_chars=max_body_chars,
    )
    return f"{keyword}\n\n{rendered_document}\n\n{footer}\n{effect_marker}"


def render_review_body(
    *,
    document: str,
    artifact_ref: str,
    attempt_id: str,
    workflow_id: str,
    step_id: str,
    config_digest: str,
    input_head: str,
    effect_marker: str,
    max_body_chars: int = GITHUB_BODY_CHAR_LIMIT,
) -> str:
    """Render a review body from the fixed template (§10.6, §14.4, OP-18).

    The ``document`` verbatim (truncated only to fit, OP-19), then the
    provenance footer carrying the reviewed Input Head, then the Attempt
    Marker.
    """
    footer = provenance_footer(
        attempt_id=attempt_id,
        workflow_id=workflow_id,
        step_id=step_id,
        config_digest=config_digest,
        revision_label="Reviewed head",
        revision=input_head,
    )
    fixed = f"\n\n{footer}\n{effect_marker}"
    rendered_document = _fit_document(
        document,
        artifact_ref=artifact_ref,
        assemble=lambda part: f"{part}\n\n{footer}\n{effect_marker}",
        fixed=fixed,
        max_body_chars=max_body_chars,
    )
    return f"{rendered_document}\n\n{footer}\n{effect_marker}"


def render_comment_body(
    *,
    document: str,
    artifact_ref: str,
    attempt_id: str,
    workflow_id: str,
    step_id: str,
    config_digest: str,
    effect_marker: str,
    max_body_chars: int = GITHUB_BODY_CHAR_LIMIT,
) -> str:
    """Render a ``post-comment`` body from the fixed template (§10.7, §14.4, OP-18).

    The ``document`` verbatim (truncated only to fit, OP-19), then the
    provenance footer carrying no revision, then the Attempt Marker.
    """
    footer = provenance_footer(
        attempt_id=attempt_id,
        workflow_id=workflow_id,
        step_id=step_id,
        config_digest=config_digest,
        revision_label=None,
        revision=None,
    )
    fixed = f"\n\n{footer}\n{effect_marker}"
    rendered_document = _fit_document(
        document,
        artifact_ref=artifact_ref,
        assemble=lambda part: f"{part}\n\n{footer}\n{effect_marker}",
        fixed=fixed,
        max_body_chars=max_body_chars,
    )
    return f"{rendered_document}\n\n{footer}\n{effect_marker}"


@dataclass(frozen=True)
class OpenPullRequestOutcome:
    """One ``open-pull-request`` Step Execution's end (§10.5)."""

    result: OpenPullRequestResultName
    revision: str | None
    pull_number: int | None
    pull_url: str | None
    facts: dict[str, object]
    detail: str


@dataclass(frozen=True)
class PublishReviewOutcome:
    """One ``publish-review`` Step Execution's end (§10.6)."""

    result: PublishReviewResultName
    head: str | None
    review_id: int | None
    facts: dict[str, object]
    detail: str


@dataclass(frozen=True)
class PostCommentOutcome:
    """One ``post-comment`` Step Execution's end (§10.7)."""

    result: PostCommentResultName
    comment_id: int | None
    facts: dict[str, object]
    detail: str


@dataclass(frozen=True)
class EnableAutoMergeOutcome:
    """One ``enable-auto-merge`` Step Execution's end (§10.9)."""

    result: EnableAutoMergeResultName
    pull_number: int | None
    merge_method: str | None
    facts: dict[str, object]
    detail: str


def _prior_effect_receipt(
    ledger: PublicationLedger, attempt_id: str, operation: str
) -> tuple[int, str | None] | None:
    """The latest receipt for ``operation`` on this Attempt, if any (§14.3).

    The publication ledger surface is narrow on purpose, so the scan goes
    through the run ledger's ``list_step_effects`` where available: the
    production and test ledgers both carry it. ``None`` where the surface
    has no history to read — the caller then proceeds without the guard.
    Returns the latest ``(execution_number, remote_id)`` with a receipt.
    """
    list_effects = getattr(ledger, "list_step_effects", None)
    if not callable(list_effects):
        return None
    latest: tuple[int, str | None] | None = None
    for effect in list_effects(attempt_id):
        target = getattr(effect, "expected_target", None)
        if not isinstance(target, dict) or target.get("operation") != operation:
            continue
        if getattr(effect, "status", None) != "receipt":
            continue
        seq = getattr(effect, "execution_number", 0)
        seq_number = seq if isinstance(seq, int) else 0
        if latest is None or seq_number >= latest[0]:
            latest = (seq_number, getattr(effect, "remote_id", None))
    return latest


def _delivery_pull_number(
    ledger: PublicationLedger, attempt_id: str
) -> int | None:
    """The delivery pull-request number the Attempt opened, if any (§10.9).

    Read from the latest ``open-pull-request`` receipt: the number the
    receipt carries. ``None`` where no pull request was ever opened (or the
    ledger surface has no history to read).
    """
    receipt = _prior_effect_receipt(ledger, attempt_id, "open-pull-request")
    if receipt is None:
        return None
    try:
        return int(receipt[1]) if receipt[1] is not None else None
    except (TypeError, ValueError):
        return None


def _is_agent_authored(
    *, author_login: str, author_id: int | None, inputs: InputPort
) -> bool:
    """Whether a pull request author is the Agent Identity (§10.9, ADR 0042)."""
    agent_id = inputs.agent_id
    if agent_id is not None:
        return author_id == agent_id
    return author_login == inputs.agent_login


def _auto_merge_disabled_by_other(
    *, code_host: CodeHostPort, number: int
) -> bool:
    """Whether the timeline holds a non-Agent disable event (§10.9, ADR 0042)."""
    probe = getattr(code_host, "auto_merge_disabled_by_other", None)
    if not callable(probe):
        return False
    return bool(probe(number))


def run_enable_auto_merge(
    *,
    git: AttemptWorkspaceGit,
    attempt_id: str,
    workflow_id: str,
    input_number: int,
    attempt_branch: str,
    config_digest: str,
    with_method: str | None = None,
    with_requires: tuple[tuple[str, str], ...] = (),
    validation_registry: ValidationRegistry | None = None,
    tree_id: str | None = None,
    gate: GateChecker | None = None,
    claim_active: bool = True,
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: PublicationLedger | None = None,
    step_id: str = "enable-auto-merge",
    seq: int = 1,
    input_type: str | None = None,
    expected_head: str | None = None,
) -> EnableAutoMergeOutcome:
    """Turn on GitHub native auto-merge for the delivery or Input pull request (§10.9).

    The Worker never merges anything itself: GitHub merges once branch
    protection or rulesets (required checks, reviews) are satisfied. In an
    ``issue`` Workflow the operation targets the Attempt's own delivery pull
    request — the open pull request from ``attempt_branch`` — and ends
    ``unavailable`` where there is none, where it is a draft or closed, where
    the repository has "Allow auto-merge" off, or where the pull request head
    no longer equals the pushed revision. In a ``pull-request`` Workflow
    (ADR 0042) it targets the Input pull request instead: only a pull request
    authored by the Agent Identity is eligible (any other ends
    ``unavailable`` with no Effect Intent), the head must still equal the
    Attempt's last published head — ``expected_head`` where supplied, else the
    Input Head when nothing was pushed — and a timeline
    ``AUTO_MERGE_DISABLED_EVENT`` by a non-Agent actor is a reversal that ends
    ``already-enabled`` without a new write. An already-enabled (or
    already-merged) pull request ends ``already-enabled``. A human-disabled
    auto-merge is a reversal and is never re-created: a prior receipt ends
    ``already-enabled`` without a new write. ``requires`` is checked for
    the revision being published before any write; the Gate runs before the
    write and Drift or withdrawal raises :class:`GateFailed`. Every
    attempted write records its Effect Intent before the write and its
    Receipt — or its ``not-performed`` settlement — after it (§14.1).
    """
    _ = (workflow_id, config_digest)
    resolved_input: str = input_type if input_type in ("issue", "pull-request") else "issue"
    tree = tree_id if tree_id is not None else tree_identity(git.workspace)
    registry = validation_registry if validation_registry is not None else ValidationRegistry()
    if with_requires and not registry.holds(with_requires, tree):
        return EnableAutoMergeOutcome(
            result="requirement-unmet",
            pull_number=None,
            merge_method=None,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail="requirement-unmet: no passed run-validation is bound to this tree",
        )
    _check_gate(gate, claim_active)

    if ledger is None:
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=None,
            merge_method=None,
            facts={"tree_id": tree},
            detail="error: no Run Ledger records the Effect Intent",
        )
    method = with_method or DEFAULT_AUTO_MERGE_METHOD
    if method not in ("merge", "squash", "rebase"):
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=None,
            merge_method=None,
            facts={"tree_id": tree, "with_method": with_method},
            detail=f"error: unknown merge method {with_method!r} (supported: merge, squash, rebase)",
        )
    try:
        revision = git.head_sha()
    except Exception as exc:
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=None,
            merge_method=method,
            facts={"tree_id": tree},
            detail=f"error: could not read HEAD: {exc!r}",
        )

    if resolved_input == "pull-request":
        return _run_enable_auto_merge_on_input(
            git_workspace_head=revision,
            attempt_id=attempt_id,
            input_number=input_number,
            attempt_branch=attempt_branch,
            method=method,
            with_requires=with_requires,
            registry=registry,
            tree=tree,
            inputs=inputs,
            code_host=code_host,
            ledger=ledger,
            step_id=step_id,
            seq=seq,
            expected_head=expected_head,
        )

    if _prior_effect_receipt(ledger, attempt_id, "enable-auto-merge") is not None:
        return EnableAutoMergeOutcome(
            result="already-enabled",
            pull_number=_delivery_pull_number(ledger, attempt_id),
            merge_method=method,
            facts={"tree_id": tree, "revision": revision, "reversal": True},
            detail="already-enabled: auto-merge was already enabled for this Attempt; "
            "a human-disabled auto-merge is a reversal and is never re-created",
        )

    try:
        delivery = code_host.find_delivery_pull_request(attempt_branch)
        if delivery is None:
            resolved_number = _delivery_pull_number(ledger, attempt_id)
            if resolved_number is None:
                return EnableAutoMergeOutcome(
                    result="unavailable",
                    pull_number=None,
                    merge_method=method,
                    facts={
                        "tree_id": tree,
                        "branch": attempt_branch,
                        "revision": revision,
                    },
                    detail="unavailable: no open delivery pull request for this Attempt",
                )
            delivery = code_host.fetch_pull_request(resolved_number)
            if delivery is None:
                return EnableAutoMergeOutcome(
                    result="unavailable",
                    pull_number=resolved_number,
                    merge_method=method,
                    facts={
                        "tree_id": tree,
                        "branch": attempt_branch,
                        "revision": revision,
                    },
                    detail=f"unavailable: pull request #{resolved_number} no longer exists",
                )
    except CredentialFailure:
        raise
    except Exception as exc:
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=None,
            merge_method=method,
            facts={"tree_id": tree, "branch": attempt_branch, "revision": revision},
            detail=f"error: could not read the delivery pull request: {exc!r}",
        )
    pull_number = delivery.number
    if delivery.state == "closed" and not delivery.merged:
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=f"unavailable: pull request #{pull_number} is closed",
        )
    if delivery.draft:
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=f"unavailable: pull request #{pull_number} is a draft",
        )
    if delivery.head_sha is not None and delivery.head_sha != revision:
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision, "pull_head": delivery.head_sha},
            detail=f"unavailable: pull request #{pull_number} head "
            f"{delivery.head_sha!r} is not the pushed revision {revision!r}",
        )
    if _is_gitlab_code_host(code_host):
        # GitLab-only (§10.9, #998): a human cancellation found before the
        # Intent is recorded ends already-enabled with no Intent and no
        # write. Errors are operational errors, also with no Intent.
        try:
            cancelled = _auto_merge_disabled_by_other(
                code_host=code_host, number=pull_number
            )
        except CredentialFailure:
            raise
        except Exception as exc:
            return EnableAutoMergeOutcome(
                result="error",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision},
                detail=f"error: could not read auto-merge cancellation "
                f"state for pull request #{pull_number}: {exc!r}",
            )
        if cancelled:
            return EnableAutoMergeOutcome(
                result="already-enabled",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision, "reversal": True},
                detail="already-enabled: auto-merge was disabled by "
                "someone else; a human cancellation is a reversal and "
                "is never re-created",
            )
    def _recheck() -> str | None:
        """Re-verify the delivery pull request immediately before each write (§10.9)."""
        if with_requires and not registry.holds(with_requires, tree):
            return "requirement-unmet: no passed run-validation is bound to this tree"
        live = code_host.fetch_pull_request(pull_number)
        if live is None:
            return f"unavailable: pull request #{pull_number} no longer exists"
        if live.merged:
            return None
        if live.state == "closed":
            return f"unavailable: pull request #{pull_number} is closed"
        if live.draft:
            return f"unavailable: pull request #{pull_number} is a draft"
        if live.head_sha is not None and live.head_sha != revision:
            return (
                f"unavailable: pull request #{pull_number} head "
                f"{live.head_sha!r} is not the pushed revision {revision!r}"
            )
        return None

    outcome = drive_effect(
        identity=EffectIdentity(
            attempt_id=attempt_id,
            step_id=step_id,
            seq=seq,
            ordinal=0,
            number=input_number,
            input_type="issue",
        ),
        ports=EffectPorts(inputs=inputs, code_host=code_host, ledger=ledger),
        payload=EffectPayload(
            module=ENABLE_AUTO_MERGE,
            target=AutoMergeTarget(
                pull_number=pull_number,
                merge_method=method,
                revision=revision,
                head_branch=attempt_branch,
            ),
            body=(
                f"enable-auto-merge {attempt_id}: {method} "
                f"on pull request #{pull_number}"
            ),
            intent_payload=(
                f"enable-auto-merge {attempt_id}: {method} "
                f"on pull request #{pull_number} at {revision}"
            ),
            record_intent=True,
        ),
        guards=EffectGuards(recheck=_recheck),
    )
    if isinstance(outcome, (Landed, Performed)):
        pull: InputPullRequest | None = outcome.effect
        number = pull.number if isinstance(pull, InputPullRequest) else pull_number
        url = pull.url if isinstance(pull, InputPullRequest) else None
        facts: dict[str, object] = {
            "tree_id": tree,
            "revision": revision,
            "pull_number": number,
            "merge_method": method,
        }
        if url:
            facts["pull_url"] = url
        if isinstance(outcome, Landed):
            return EnableAutoMergeOutcome(
                result="already-enabled",
                pull_number=number,
                merge_method=method,
                facts=facts,
                detail=f"already-enabled: pull request #{number} already has auto-merge enabled",
            )
        return EnableAutoMergeOutcome(
            result="enabled",
            pull_number=number,
            merge_method=method,
            facts=facts,
            detail=f"enabled: auto-merge ({method}) on pull request #{number}",
        )
    if isinstance(outcome, Failed):
        if outcome.ambiguous_write or getattr(
            outcome.error, "ambiguous_write", False
        ):
            # Ambiguous write (#998, ADR 0028): the write may have
            # landed. Leave the Intent open for step_recovery settlement;
            # record no not-performed row and invent no receipt.
            return EnableAutoMergeOutcome(
                result="error",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision},
                detail=f"error: {outcome.error}",
            )
        if isinstance(outcome.error, AutoMergeUnavailable):
            reason = f"unavailable: {outcome.error}"
            ledger.record_step_effect_not_performed(
                attempt_id, step_id, seq, 0, reason=reason
            )
            return EnableAutoMergeOutcome(
                result="unavailable",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision},
                detail=reason,
            )
        reason = f"error: {outcome.error}"
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=reason,
        )
    assert isinstance(outcome, NotPerformed)
    if outcome.reason.startswith("unavailable"):
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=outcome.reason,
        )
    if outcome.reason.startswith("requirement-unmet"):
        return EnableAutoMergeOutcome(
            result="requirement-unmet",
            pull_number=None,
            merge_method=method,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail=outcome.reason,
        )
    return EnableAutoMergeOutcome(
        result="error",
        pull_number=pull_number,
        merge_method=method,
        facts={"tree_id": tree, "revision": revision},
        detail=f"error: {outcome.reason}",
    )


def _run_enable_auto_merge_on_input(
    *,
    git_workspace_head: str,
    attempt_id: str,
    input_number: int,
    attempt_branch: str,
    method: str,
    with_requires: tuple[tuple[str, str], ...],
    registry: ValidationRegistry,
    tree: str,
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: PublicationLedger,
    step_id: str,
    seq: int,
    expected_head: str | None,
) -> EnableAutoMergeOutcome:
    """Turn on auto-merge for the Input pull request (§10.9, ADR 0042)."""
    _ = attempt_branch
    if _prior_effect_receipt(ledger, attempt_id, "enable-auto-merge") is not None:
        return EnableAutoMergeOutcome(
            result="already-enabled",
            pull_number=input_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": git_workspace_head, "reversal": True},
            detail="already-enabled: auto-merge was already enabled for this Attempt; "
            "a human-disabled auto-merge is a reversal and is never re-created",
        )
    try:
        current = code_host.fetch_pull_request(input_number)
    except CredentialFailure:
        raise
    except Exception as exc:
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=None,
            merge_method=method,
            facts={"tree_id": tree, "input_number": input_number},
            detail=f"error: could not read the Input pull request: {exc!r}",
        )
    if current is None:
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=input_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": git_workspace_head},
            detail=f"unavailable: pull request #{input_number} no longer exists",
        )
    pull_number = current.number
    if not _is_agent_authored(
        author_login=current.author_login,
        author_id=current.author_id,
        inputs=inputs,
    ):
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": git_workspace_head},
            detail=f"unavailable: pull request #{pull_number} is not authored "
            "by the Agent Identity",
        )
    if current.merged:
        return EnableAutoMergeOutcome(
            result="already-enabled",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": git_workspace_head},
            detail=f"already-enabled: pull request #{pull_number} is already merged",
        )
    if current.state == "closed":
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": git_workspace_head},
            detail=f"unavailable: pull request #{pull_number} is closed",
        )
    if current.draft:
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": git_workspace_head},
            detail=f"unavailable: pull request #{pull_number} is a draft",
        )
    try:
        tracked = inputs.fetch_input(input_number, "pull-request")
        input_head = tracked.head_sha
    except CredentialFailure:
        raise
    except Exception as exc:
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "input_number": input_number},
            detail=f"error: could not read the Input pull request: {exc!r}",
        )
    pin = expected_head if expected_head is not None else input_head
    if pin is None:
        pin = git_workspace_head
    live_head = current.head_sha
    if live_head is not None and live_head != pin:
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": pin, "pull_head": live_head},
            detail=f"unavailable: pull request #{pull_number} head "
            f"{live_head!r} is not the Attempt's last published head {pin!r}",
        )
    revision = pin
    try:
        if _auto_merge_disabled_by_other(code_host=code_host, number=pull_number):
            return EnableAutoMergeOutcome(
                result="already-enabled",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision, "reversal": True},
                detail="already-enabled: auto-merge was disabled by a non-Agent actor; "
                "a human-disabled auto-merge is a reversal and is never re-created",
            )
    except CredentialFailure:
        raise
    except Exception as exc:
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=f"error: could not read the auto-merge timeline: {exc!r}",
        )
    head_branch = current.head_branch or attempt_branch
    def _recheck_input() -> str | None:
        """Re-verify the Input pull request immediately before each write (§10.9)."""
        if with_requires and not registry.holds(with_requires, tree):
            return "requirement-unmet: no passed run-validation is bound to this tree"
        live = code_host.fetch_pull_request(pull_number)
        if live is None:
            return f"unavailable: pull request #{pull_number} no longer exists"
        if live.merged:
            return None
        if live.state == "closed":
            return f"unavailable: pull request #{pull_number} is closed"
        if live.draft:
            return f"unavailable: pull request #{pull_number} is a draft"
        if live.head_sha is not None and live.head_sha != revision:
            return (
                f"unavailable: pull request #{pull_number} head "
                f"{live.head_sha!r} is not the Attempt's last published head {revision!r}"
            )
        return None

    outcome = drive_effect(
        identity=EffectIdentity(
            attempt_id=attempt_id,
            step_id=step_id,
            seq=seq,
            ordinal=0,
            number=input_number,
            input_type="pull-request",
        ),
        ports=EffectPorts(inputs=inputs, code_host=code_host, ledger=ledger),
        payload=EffectPayload(
            module=ENABLE_AUTO_MERGE,
            target=AutoMergeTarget(
                pull_number=pull_number,
                merge_method=method,
                revision=revision,
                head_branch=head_branch,
            ),
            body=(
                f"enable-auto-merge {attempt_id}: {method} "
                f"on pull request #{pull_number}"
            ),
            intent_payload=(
                f"enable-auto-merge {attempt_id}: {method} "
                f"on pull request #{pull_number} at {revision}"
            ),
            record_intent=True,
        ),
        guards=EffectGuards(recheck=_recheck_input),
    )
    if isinstance(outcome, (Landed, Performed)):
        pull: InputPullRequest | None = outcome.effect
        number = pull.number if isinstance(pull, InputPullRequest) else pull_number
        url = pull.url if isinstance(pull, InputPullRequest) else None
        facts: dict[str, object] = {
            "tree_id": tree,
            "revision": revision,
            "pull_number": number,
            "merge_method": method,
        }
        if url:
            facts["pull_url"] = url
        if isinstance(outcome, Landed):
            return EnableAutoMergeOutcome(
                result="already-enabled",
                pull_number=number,
                merge_method=method,
                facts=facts,
                detail=f"already-enabled: pull request #{number} already has auto-merge enabled",
            )
        return EnableAutoMergeOutcome(
            result="enabled",
            pull_number=number,
            merge_method=method,
            facts=facts,
            detail=f"enabled: auto-merge ({method}) on pull request #{number}",
        )
    if isinstance(outcome, Failed):
        if outcome.ambiguous_write or getattr(
            outcome.error, "ambiguous_write", False
        ):
            # Ambiguous write (#998, ADR 0028): the write may have
            # landed. Leave the Intent open for step_recovery settlement;
            # record no not-performed row and invent no receipt.
            return EnableAutoMergeOutcome(
                result="error",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision},
                detail=f"error: {outcome.error}",
            )
        if isinstance(outcome.error, AutoMergeUnavailable):
            reason = f"unavailable: {outcome.error}"
            ledger.record_step_effect_not_performed(
                attempt_id, step_id, seq, 0, reason=reason
            )
            return EnableAutoMergeOutcome(
                result="unavailable",
                pull_number=pull_number,
                merge_method=method,
                facts={"tree_id": tree, "revision": revision},
                detail=reason,
            )
        reason = f"error: {outcome.error}"
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return EnableAutoMergeOutcome(
            result="error",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=reason,
        )
    assert isinstance(outcome, NotPerformed)
    if outcome.reason.startswith("unavailable"):
        return EnableAutoMergeOutcome(
            result="unavailable",
            pull_number=pull_number,
            merge_method=method,
            facts={"tree_id": tree, "revision": revision},
            detail=outcome.reason,
        )
    if outcome.reason.startswith("requirement-unmet"):
        return EnableAutoMergeOutcome(
            result="requirement-unmet",
            pull_number=None,
            merge_method=method,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail=outcome.reason,
        )
    return EnableAutoMergeOutcome(
        result="error",
        pull_number=pull_number,
        merge_method=method,
        facts={"tree_id": tree, "revision": revision},
        detail=f"error: {outcome.reason}",
    )


def _check_gate(
    gate: GateChecker | None, claim_active: bool
) -> None:
    """Enforce the pre-write precondition: an active Claim, no withdrawal or Drift.

    Wherever the operation is placed, it is not performed without an active
    Claim (OP-11, §10.1): a missing Claim raises :class:`GateFailed` like a
    withdrawn Gate. :class:`GateFailed` is never routed: the Attempt ends
    with the runtime-only outcome.
    """
    if not claim_active:
        raise GateFailed("withdrawn", "no active Claim for this Attempt")
    if gate is not None:
        verdict = gate()
        if verdict.status != "ok":
            raise GateFailed(verdict.status, verdict.reason or verdict.status)


def run_open_pull_request(
    *,
    context: PublicationContext,
    git: AttemptWorkspaceGit,
    issue_title: str,
    branches: PullRequestBranches,
    claimed: ClaimedRevision | None = None,
    draft: bool = False,
) -> OpenPullRequestOutcome:
    """Open a pull request from the pushed revision (§10.5).

    The title is the fixed runtime template over the Target Issue title;
    the body renders the named ``document`` with the ready/draft closing
    keyword and a provenance footer carrying the Base Revision. ``draft``
    defaults to ready. An Attempt pull request that already exists (open or
    human-closed, never re-created) yields ``already-open``. ``requires``
    is checked for the revision being published before any write; the Gate
    runs before the write and Drift or withdrawal raises :class:`GateFailed`.
    Every attempted write records its Effect Intent before the write and its
    Receipt — or its ``not-performed`` settlement — after it (§14.1).

    A verification-only claimed Continuation carries no new commit, so where
    the Claim pins handoff coordinates (work commit, named ref and Base
    Revision, never model-supplied) and HEAD is the claimed work commit, the
    inherited path verifies them on the exact tree being published — clean
    workspace, HEAD is the claimed work commit, the claimed ref still
    resolves remotely to exactly that commit, the recorded Base Revision is
    an ancestor, the base-to-HEAD diff is nonempty, and the configured
    ``requires`` holds bound to that same tree — and opens the pull request
    from the verified inherited head without a manufactured commit. The head
    is the Attempt branch where that branch remotely serves the workspace
    HEAD, else the verified claimed ref. Any verification miss yields
    ``unavailable-revision`` with the actionable diagnostic and no Effect
    Intent is written; a ref that moves after the intent settles that intent
    ``not-performed`` per the settlement rules instead of claiming no intent
    existed (a previously landed PR stays a receipt). The persisted inherited
    intent carries the Claim-pinned coordinates, so settlement replays the
    pin.

    A claimed Continuation that committed new work opens an ordinary pull
    request from its Attempt branch, as a first-round Attempt would: where
    HEAD is a new commit, the claimed work commit must be an ancestor of
    HEAD, and only a HEAD that does not descend from the claimed commit (or
    an unverifiable ancestry) yields ``unavailable-revision``.

    The host API offers no atomic head precondition: the read-back narrows
    but does not eliminate the check-to-create race between the final
    re-verification and the write.
    """
    attempt_id = context.attempt_id
    workflow_id = context.workflow_id
    input_number = context.input_number
    config_digest = context.config_digest
    with_body = context.with_body
    with_requires = context.with_requires
    validation_registry = context.validation_registry
    tree_id = context.tree_id
    gate = context.gate
    claim_active = context.claim_active
    inputs = context.inputs
    code_host = context.code_host
    ledger = context.ledger
    step_id = context.step_id
    seq = context.seq
    attempt_branch = branches.attempt_branch
    base_branch = branches.base_branch
    base_revision = branches.base_revision
    active_claimed = claimed if claimed is not None else ClaimedRevision()
    claimed_work_commit = active_claimed.claimed_work_commit
    claimed_ref = active_claimed.claimed_ref
    claimed_base_revision = active_claimed.claimed_base_revision
    tree = tree_id if tree_id is not None else tree_identity(git.workspace)
    registry = validation_registry if validation_registry is not None else ValidationRegistry()
    if with_requires and not registry.holds(with_requires, tree):
        return OpenPullRequestOutcome(
            result="requirement-unmet",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail="requirement-unmet: no passed run-validation is bound to this tree",
        )
    _check_gate(gate, claim_active)

    if ledger is None:
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree, "with_body": with_body},
            detail="error: no Run Ledger resolves with.body",
        )
    try:
        document, artifact_ref = resolve_document(ledger, attempt_id, with_body)
    except DocumentResolutionError as exc:
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree, "with_body": with_body},
            detail=f"error: {exc}",
        )
    refusal = _trusted_document_refusal(context, document)
    if refusal is not None:
        reason, measured, limit = refusal
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={
                "tree_id": tree,
                "with_body": with_body,
                "trusted_comment_chars": measured,
                "trusted_comment_max_chars": limit,
            },
            detail=reason,
        )
    try:
        clean = git.is_clean()
    except Exception as exc:
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree},
            detail=f"error: could not read the working tree: {exc!r}",
        )
    if not clean:
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree},
            detail="error: the working tree is dirty; the pull request needs a pushed revision",
        )
    try:
        revision = git.head_sha()
    except Exception as exc:
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree},
            detail=f"error: could not read HEAD: {exc!r}",
        )
    has_claim_pin = (
        claimed_work_commit is not None
        and claimed_ref is not None
        and claimed_base_revision is not None
    )
    head_branch = attempt_branch
    inherited_facts: dict[str, object] = {}
    if has_claim_pin and revision != claimed_work_commit:
        assert claimed_work_commit is not None
        assert claimed_ref is not None
        assert claimed_base_revision is not None
        try:
            descends = git.is_ancestor(claimed_work_commit, revision)
        except Exception as exc:
            return OpenPullRequestOutcome(
                result="unavailable-revision",
                revision=revision,
                pull_number=None,
                pull_url=None,
                facts={
                    "claimed_ref": claimed_ref,
                    "claimed_work_commit": claimed_work_commit,
                    "base_revision": claimed_base_revision,
                    "tree_id": tree,
                    "branch": attempt_branch,
                    "revision": revision,
                    "head": revision,
                },
                detail=(
                    "unavailable-revision: the claimed work commit "
                    f"{claimed_work_commit} is unverifiable in history: {exc!r}"
                ),
            )
        if not descends:
            return OpenPullRequestOutcome(
                result="unavailable-revision",
                revision=revision,
                pull_number=None,
                pull_url=None,
                facts={
                    "claimed_ref": claimed_ref,
                    "claimed_work_commit": claimed_work_commit,
                    "base_revision": claimed_base_revision,
                    "tree_id": tree,
                    "branch": attempt_branch,
                    "revision": revision,
                    "head": revision,
                },
                detail=(
                    "unavailable-revision: the workspace HEAD "
                    f"{revision} does not descend from the claimed work commit "
                    f"{claimed_work_commit}"
                ),
            )
    inherited = has_claim_pin and revision == claimed_work_commit
    if inherited:
        assert claimed_work_commit is not None
        assert claimed_ref is not None
        assert claimed_base_revision is not None
        verification = verify_claimed_handoff(
            git,
            claimed_work_commit=claimed_work_commit,
            claimed_ref=claimed_ref,
            claimed_base_revision=claimed_base_revision,
            tree_id=tree,
        )
        if not verification.ok:
            return OpenPullRequestOutcome(
                result="unavailable-revision",
                revision=revision,
                pull_number=None,
                pull_url=None,
                facts={
                    **verification.facts,
                    "tree_id": tree,
                    "branch": attempt_branch,
                    "revision": revision,
                },
                detail=verification.reason,
            )
        try:
            attempt_remote = git.remote_sha(attempt_branch)
        except Exception:
            attempt_remote = None
        if attempt_remote is not None and attempt_remote == revision:
            head_branch = attempt_branch
        else:
            head_branch = claimed_ref
        inherited_facts = {
            "claimed_ref": claimed_ref,
            "claimed_work_commit": claimed_work_commit,
            "base_revision": claimed_base_revision,
            "inherited": True,
        }
    marker = AttemptMarker(
        attempt=attempt_id,
        kind=OPEN_PULL_REQUEST_KIND,
        step=step_id,
        execution_number=seq,
        ordinal=0,
    )
    # GitLab delivery safeguards follow the Code Host; the closing
    # reference follows the Issue Tracker (§10.5, ADR 0038 decision 3).
    # Neither is inferred from the Jira-only ``project`` key: a GitLab
    # tracker on the GitLab host gets the Quick Action refusal, the
    # pre-create Claim/Gate/source-revision recheck, the pinned
    # project/description and the stored-body read-back below, with a
    # tracker-rendered closing line; the Jira pairing keeps its key
    # link and closing-directive refusal; GitHub is unchanged.
    is_gitlab_delivery = _is_gitlab_code_host(code_host)
    is_jira_tracker = _is_jira_tracker(inputs)
    gitlab_issue_key = ""
    gitlab_link = ""
    if is_gitlab_delivery and is_jira_tracker:
        gitlab_issue_key, gitlab_link = _jira_markdown_link(inputs, input_number)
        delivery_ref = gitlab_link
    elif is_gitlab_delivery:
        delivery_ref = _tracker_delivery_reference(
            inputs, code_host, input_number, draft=draft
        )
        gitlab_link = delivery_ref
    else:
        delivery_ref = code_host.delivery_reference(str(input_number), draft=draft)
    marker_text = code_host.format_marker(marker)
    title = pull_request_title_for_issue(issue_title)
    body = render_open_pull_request_body(
        document=document,
        artifact_ref=artifact_ref,
        attempt_id=attempt_id,
        workflow_id=workflow_id,
        step_id=step_id,
        config_digest=config_digest,
        delivery_reference=delivery_ref,
        base_revision=base_revision,
        effect_marker=marker_text,
        max_body_chars=code_host.profile.max_body_chars,
    )
    refusal = _trusted_document_refusal(context, document, rendered_body=body)
    if refusal is not None:
        reason, measured, limit = refusal
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={
                "tree_id": tree,
                "branch": head_branch,
                "revision": revision,
                "with_body": with_body,
                "trusted_comment_chars": measured,
                "trusted_comment_max_chars": limit,
            },
            detail=reason,
        )
    if is_gitlab_delivery:
        # The Quick Action duty runs over the final rendered
        # description — after truncation — and before any create
        # intent is recorded (§10.5, §14.4): a command the truncation
        # dropped is gone, one that survived refuses here.
        quick_refusal = _reject_gitlab_quick_actions(body)
        if quick_refusal is not None:
            return OpenPullRequestOutcome(
                result="error",
                revision=None,
                pull_number=None,
                pull_url=None,
                facts={"tree_id": tree, "branch": head_branch, "revision": revision},
                detail=quick_refusal,
            )
        if is_jira_tracker:
            closing_refusal = _reject_jira_closing_directives(document, gitlab_issue_key)
            if closing_refusal is not None:
                return OpenPullRequestOutcome(
                    result="error",
                    revision=None,
                    pull_number=None,
                    pull_url=None,
                    facts={"tree_id": tree, "branch": head_branch, "revision": revision},
                    detail=closing_refusal,
                )
    if is_gitlab_delivery and (gitlab_link not in body or marker_text not in body):
        return OpenPullRequestOutcome(
            result="error",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree, "branch": head_branch, "revision": revision},
            detail="error: the rendered merge-request body carries no link or marker",
        )
    def _recheck() -> str | None:
        """Re-verify the inherited pin immediately before each write (§10.5).

        The module ``check`` replays only the persisted pin; this live
        re-resolution — the claimed ref still serving the validated HEAD,
        the recorded Base Revision still an ancestor, the diff still
        nonempty, on an unchanged clean tree with the ``requires`` evidence
        still bound — runs before the first write and every in-place retry.
        A refusal records ``not-performed`` with its reason and no write is
        attempted. ``None`` on the ordinary path: there is no pin to keep.
        """
        if not inherited:
            if not is_gitlab_delivery:
                return None
            if not claim_active:
                return "withdrawn: no active Claim for this Attempt"
            if gate is not None:
                verdict = gate()
                if verdict.status != "ok":
                    return f"{verdict.status}: {verdict.reason or verdict.status}"
            try:
                still_clean = git.is_clean()
            except Exception as exc:
                return f"unavailable-revision: could not read the working tree: {exc!r}"
            if not still_clean:
                return "unavailable-revision: the working tree is dirty"
            try:
                current_head = git.head_sha()
            except Exception as exc:
                return f"unavailable-revision: could not read HEAD: {exc!r}"
            if current_head != revision:
                return (
                    "unavailable-revision: the workspace HEAD moved since validation"
                )
            try:
                live_ref = git.remote_sha(head_branch)
            except Exception as exc:
                return f"unavailable-revision: could not read the source ref: {exc!r}"
            if live_ref is None:
                return (
                    "unavailable-revision: the source ref is missing; "
                    "the intent stays durable as not-performed"
                )
            if live_ref != revision:
                return (
                    "unavailable-revision: the source ref moved; "
                    "the intent stays durable as not-performed"
                )
            try:
                current_tree = tree_identity(git.workspace)
            except Exception as exc:
                return f"unavailable-revision: could not read the workspace tree: {exc!r}"
            if with_requires and not registry.holds(with_requires, current_tree):
                return (
                    "requirement-unmet: no passed run-validation is bound to this tree"
                )
            return None
        assert claimed_work_commit is not None
        assert claimed_ref is not None
        assert claimed_base_revision is not None
        try:
            still_clean = git.is_clean()
        except Exception as exc:
            return f"unavailable-revision: could not read the working tree: {exc!r}"
        if not still_clean:
            return (
                "unavailable-revision: the working tree is dirty; "
                "the inherited pull request needs the validated tree"
            )
        try:
            current_tree = tree_identity(git.workspace)
        except Exception as exc:
            return f"unavailable-revision: could not read the workspace tree: {exc!r}"
        if current_tree != tree:
            return (
                "unavailable-revision: the workspace tree changed since "
                "validation; the inherited pull request needs the validated tree"
            )
        reverified = verify_claimed_handoff(
            git,
            claimed_work_commit=claimed_work_commit,
            claimed_ref=claimed_ref,
            claimed_base_revision=claimed_base_revision,
            tree_id=current_tree,
        )
        if not reverified.ok:
            return reverified.reason
        if with_requires and not registry.holds(with_requires, current_tree):
            return (
                "requirement-unmet: no passed run-validation is bound to this tree"
            )
        return None

    outcome = drive_effect(
        identity=EffectIdentity(
            attempt_id=attempt_id,
            step_id=step_id,
            seq=seq,
            ordinal=0,
            number=input_number,
            input_type="issue",
        ),
        ports=EffectPorts(inputs=inputs, code_host=code_host, ledger=ledger),
        payload=EffectPayload(
            module=OPEN_PULL_REQUEST,
            target=PullRequestTarget(
                head_branch=head_branch,
                base_branch=base_branch,
                title=title,
                draft=draft,
                revision=revision,
                claimed_ref=claimed_ref or "",
                claimed_work_commit=claimed_work_commit or "",
                claimed_base_revision=claimed_base_revision or "",
                inherited=inherited,
                project_id=(
                    getattr(code_host, "project_id", None)
                    if is_gitlab_delivery
                    and isinstance(getattr(code_host, "project_id", None), int)
                    else None
                ),
                project_path=(
                    getattr(code_host, "project_path", "")
                    if is_gitlab_delivery
                    and isinstance(getattr(code_host, "project_path", ""), str)
                    else ""
                ),
                description=body if is_gitlab_delivery else "",
            ),
            body=body,
            intent_payload=(
                f"open-pull-request {attempt_id}: {title} "
                f"from {revision}\n{body}"
            ),
            record_intent=True,
        ),
        guards=EffectGuards(recheck=_recheck),
    )
    if isinstance(outcome, (Landed, Performed)):
        pull: InputPullRequest = outcome.effect
        if is_gitlab_delivery:
            if isinstance(outcome, Landed) and pull.state != "opened":
                # A matching merge request closed, merged or retargeted
                # recovers its IID, URL and observed state, even after its
                # source ref moves or disappears. Retargeting is recorded;
                # human closure (closed without merge) is a reversal. The
                # observed result is preserved: nothing is re-created.
                retargeted = bool(pull.base_branch) and pull.base_branch != base_branch
                reversal = pull.state == "closed" and not pull.merged
                facts: dict[str, object] = {
                    "tree_id": tree,
                    "branch": head_branch,
                    "revision": revision,
                    "pull_number": pull.number,
                    "pull_url": pull.url,
                    "pull_state": pull.state,
                    "merged": pull.merged,
                    "base_branch": pull.base_branch,
                    "expected_base": base_branch,
                    **inherited_facts,
                }
                if pull.head_sha is not None:
                    facts["head_sha"] = pull.head_sha
                if retargeted:
                    facts["retargeted"] = True
                if reversal:
                    facts["reversal"] = True
                detail = (
                    f"already-open: merge request #{pull.number} already carries "
                    f"this Attempt ({pull.state}"
                    + (", merged" if pull.merged else "")
                    + (", retargeted" if retargeted else "")
                    + (", reversal" if reversal else "")
                    + ")"
                )
                return OpenPullRequestOutcome(
                    result="already-open",
                    revision=revision,
                    pull_number=pull.number,
                    pull_url=pull.url,
                    facts=facts,
                    detail=detail,
                )
            if gitlab_link and gitlab_link not in (pull.body or ""):
                return OpenPullRequestOutcome(
                    result="error",
                    revision=revision,
                    pull_number=pull.number,
                    pull_url=pull.url,
                    facts={
                        "tree_id": tree,
                        "branch": head_branch,
                        "revision": revision,
                        "pull_number": pull.number,
                        "pull_url": pull.url,
                    },
                    detail="error: the stored merge request carries no issue link",
                )
            if marker_text not in (pull.body or ""):
                return OpenPullRequestOutcome(
                    result="error",
                    revision=revision,
                    pull_number=pull.number,
                    pull_url=pull.url,
                    facts={
                        "tree_id": tree,
                        "branch": head_branch,
                        "revision": revision,
                        "pull_number": pull.number,
                        "pull_url": pull.url,
                    },
                    detail="error: the stored merge request carries no Attempt Marker",
                )
            if pull.head_sha is not None and pull.head_sha != revision:
                return OpenPullRequestOutcome(
                    result="error",
                    revision=revision,
                    pull_number=pull.number,
                    pull_url=pull.url,
                    facts={
                        "tree_id": tree,
                        "branch": head_branch,
                        "revision": revision,
                        "pull_number": pull.number,
                        "pull_url": pull.url,
                        "head_sha": pull.head_sha,
                        "expected_sha": revision,
                    },
                    detail=(
                        "error: the merge-request head "
                        f"{pull.head_sha!r} differs from the validated SHA "
                        f"{revision!r}; the original merge request is preserved"
                    ),
                )
        if isinstance(outcome, Landed):
            landed_facts: dict[str, object] = {
                "tree_id": tree,
                "branch": head_branch,
                "revision": revision,
                "pull_number": pull.number,
                "pull_url": pull.url,
                "pull_state": pull.state,
                **inherited_facts,
            }
            landed_detail = f"already-open: pull request #{pull.number} already carries this Attempt"
            if is_gitlab_delivery and bool(pull.base_branch) and pull.base_branch != base_branch:
                landed_facts["retargeted"] = True
                landed_facts["base_branch"] = pull.base_branch
                landed_facts["expected_base"] = base_branch
                landed_detail += f" (retargeted to {pull.base_branch!r})"
            return OpenPullRequestOutcome(
                result="already-open",
                revision=revision,
                pull_number=pull.number,
                pull_url=pull.url,
                facts=landed_facts,
                detail=landed_detail,
            )
        return OpenPullRequestOutcome(
            result="opened",
            revision=revision,
            pull_number=pull.number,
            pull_url=pull.url,
            facts={
                "tree_id": tree,
                "branch": head_branch,
                "revision": revision,
                "pull_number": pull.number,
                "pull_url": pull.url,
                "draft": draft,
                **inherited_facts,
            },
            detail=f"opened: pull request #{pull.number} from {revision}",
        )
    if isinstance(outcome, Failed):
        reason = f"error: {outcome.error}"
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return OpenPullRequestOutcome(
            result="error",
            revision=revision,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree, "branch": head_branch, "revision": revision},
            detail=reason,
        )
    assert isinstance(outcome, NotPerformed)
    if outcome.reason.startswith("unavailable-revision"):
        return OpenPullRequestOutcome(
            result="unavailable-revision",
            revision=revision,
            pull_number=None,
            pull_url=None,
            facts={
                "tree_id": tree,
                "branch": head_branch,
                "revision": revision,
                **inherited_facts,
            },
            detail=outcome.reason,
        )
    if outcome.reason.startswith("requirement-unmet"):
        return OpenPullRequestOutcome(
            result="requirement-unmet",
            revision=None,
            pull_number=None,
            pull_url=None,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail=outcome.reason,
        )
    return OpenPullRequestOutcome(
        result="error",
        revision=revision,
        pull_number=None,
        pull_url=None,
        facts={"tree_id": tree, "branch": head_branch, "revision": revision},
        detail=f"error: {outcome.reason}",
    )


def run_publish_review(
    *,
    context: PublicationContext,
    workspace: Path,
    expected_head: str | None,
) -> PublishReviewOutcome:
    """Publish a review through the GitHub review API (§10.6).

    A COMMENT event against the current Input Head, with the named
    ``document`` as its body and a provenance footer carrying the reviewed
    head. A head that moved between the Gate and the write yields
    ``stale-head`` and the review is recorded ``not-performed``. ``requires``
    is checked for the revision being published before any write; the Gate
    runs before the write and Drift or withdrawal raises :class:`GateFailed`.
    Every attempted write records its Effect Intent before the write and its
    Receipt — or its ``not-performed`` settlement — after it (§14.1).
    """
    attempt_id = context.attempt_id
    workflow_id = context.workflow_id
    input_number = context.input_number
    config_digest = context.config_digest
    with_body = context.with_body
    with_requires = context.with_requires
    validation_registry = context.validation_registry
    tree_id = context.tree_id
    gate = context.gate
    claim_active = context.claim_active
    inputs = context.inputs
    code_host = context.code_host
    ledger = context.ledger
    step_id = context.step_id
    seq = context.seq
    tree = tree_id if tree_id is not None else tree_identity(workspace)
    registry = validation_registry if validation_registry is not None else ValidationRegistry()
    if with_requires and not registry.holds(with_requires, tree):
        return PublishReviewOutcome(
            result="requirement-unmet",
            head=None,
            review_id=None,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail="requirement-unmet: no passed run-validation is bound to this tree",
        )
    _check_gate(gate, claim_active)

    if ledger is None:
        return PublishReviewOutcome(
            result="error",
            head=None,
            review_id=None,
            facts={"tree_id": tree, "with_body": with_body},
            detail="error: no Run Ledger resolves with.body",
        )
    try:
        document, artifact_ref = resolve_document(ledger, attempt_id, with_body)
    except DocumentResolutionError as exc:
        return PublishReviewOutcome(
            result="error",
            head=None,
            review_id=None,
            facts={"tree_id": tree, "with_body": with_body},
            detail=f"error: {exc}",
        )
    refusal = _trusted_document_refusal(context, document)
    if refusal is not None:
        reason, measured, limit = refusal
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return PublishReviewOutcome(
            result="error",
            head=None,
            review_id=None,
            facts={
                "tree_id": tree,
                "with_body": with_body,
                "trusted_comment_chars": measured,
                "trusted_comment_max_chars": limit,
            },
            detail=reason,
        )
    try:
        readback = inputs.fetch_input(input_number, "pull-request")
    except CredentialFailure:
        raise
    except Exception as exc:
        return PublishReviewOutcome(
            result="error",
            head=None,
            review_id=None,
            facts={"tree_id": tree, "input_number": input_number},
            detail=f"error: could not re-read the pull request: {exc}",
        )
    head = readback.head_sha
    if head is None:
        return PublishReviewOutcome(
            result="error",
            head=None,
            review_id=None,
            facts={"tree_id": tree, "input_number": input_number},
            detail="error: the pull request reports no head sha",
        )
    if expected_head is not None and head != expected_head:
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason="stale-head: the remote head moved"
        )
        return PublishReviewOutcome(
            result="stale-head",
            head=head,
            review_id=None,
            facts={"tree_id": tree, "expected_head": expected_head, "head": head},
            detail="stale-head: the remote head differs from the Input Head",
        )
    marker = AttemptMarker(
        attempt=attempt_id,
        kind=PUBLISH_REVIEW_KIND,
        step=step_id,
        execution_number=seq,
        ordinal=0,
    )
    body = render_review_body(
        document=document,
        artifact_ref=artifact_ref,
        attempt_id=attempt_id,
        workflow_id=workflow_id,
        step_id=step_id,
        config_digest=config_digest,
        input_head=head,
        effect_marker=code_host.format_marker(marker),
        max_body_chars=code_host.profile.max_body_chars,
    )
    refusal = _trusted_document_refusal(context, document, rendered_body=body)
    if refusal is not None:
        reason, measured, limit = refusal
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return PublishReviewOutcome(
            result="error",
            head=head,
            review_id=None,
            facts={
                "tree_id": tree,
                "with_body": with_body,
                "trusted_comment_chars": measured,
                "trusted_comment_max_chars": limit,
            },
            detail=reason,
        )
    outcome = drive_effect(
        identity=EffectIdentity(
            attempt_id=attempt_id,
            step_id=step_id,
            seq=seq,
            ordinal=0,
            number=input_number,
            input_type="pull-request",
        ),
        ports=EffectPorts(inputs=inputs, code_host=code_host, ledger=ledger),
        payload=EffectPayload(
            module=PUBLISH_REVIEW,
            target=ReviewTarget(input_number=input_number, commit_id=head),
            body=body,
            intent_payload=f"publish-review {attempt_id}: review {head}\n{body}",
            record_intent=True,
        ),
    )
    if isinstance(outcome, (Landed, Performed)):
        review: InputReview = outcome.effect
        if isinstance(outcome, Landed):
            return PublishReviewOutcome(
                result="published",
                head=head,
                review_id=review.review_id,
                facts={"tree_id": tree, "head": head, "review_id": review.review_id},
                detail=f"published: review {review.review_id} already carries this Attempt",
            )
        return PublishReviewOutcome(
            result="published",
            head=head,
            review_id=review.review_id,
            facts={"tree_id": tree, "head": head, "review_id": review.review_id},
            detail=f"published: review {review.review_id} against {head}",
        )
    if isinstance(outcome, NotPerformed):
        if outcome.reason.startswith("stale-head"):
            try:
                reread = inputs.fetch_input(input_number, "pull-request")
            except CredentialFailure:
                raise
            except Exception:
                reread = None
            reread_head = reread.head_sha if reread is not None else head
            return PublishReviewOutcome(
                result="stale-head",
                head=reread_head,
                review_id=None,
                facts={
                    "tree_id": tree,
                    "expected_head": expected_head,
                    "head": reread_head,
                },
                detail="stale-head: the remote head differs from the Input Head",
            )
        return PublishReviewOutcome(
            result="error",
            head=head,
            review_id=None,
            facts={"tree_id": tree, "head": head},
            detail=outcome.reason,
        )
    assert isinstance(outcome, Failed)
    failure = outcome.error
    try:
        reread = inputs.fetch_input(input_number, "pull-request")
    except CredentialFailure:
        raise
    except Exception:
        reread = None
    reread_head = reread.head_sha if reread is not None else None
    if expected_head is not None and reread_head != expected_head:
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason="stale-head: the remote head moved"
        )
        return PublishReviewOutcome(
            result="stale-head",
            head=reread_head,
            review_id=None,
            facts={
                "tree_id": tree,
                "expected_head": expected_head,
                "head": reread_head,
            },
            detail="stale-head: the remote head differs from the Input Head",
        )
    reason = f"error: {failure}"
    ledger.record_step_effect_not_performed(
        attempt_id, step_id, seq, 0, reason=reason
    )
    return PublishReviewOutcome(
        result="error",
        head=head,
        review_id=None,
        facts={"tree_id": tree, "head": head},
        detail=reason,
    )


def _with_body_is_trusted_document(
    steps: Mapping[str, WorkflowStep], with_body: str | None
) -> bool:
    """Whether ``with.body`` names a scalar ``trusted-document`` field.

    The declared type is the opt-in (ADR 0051): trusted-ness derives
    from the Workflow graph, never from the document's length or text.
    """
    if not with_body:
        return False
    parts = with_body.split(".")
    if len(parts) != 3:
        return False
    step_id, result_name, field_name = parts
    step = steps.get(step_id)
    if step is None or step.agent is None:
        return False
    schema = step.agent.results.get(result_name)
    if schema is None:
        return False
    return schema.get(field_name) == "trusted-document"


def _trusted_document_refusal(
    context: PublicationContext,
    document: str,
    rendered_body: str | None = None,
) -> tuple[str, int, int] | None:
    """The fail-closed reason where a ``trusted-document`` body must not post.

    Returns ``(reason, measured, limit)`` — an over-limit document, or
    (where ``rendered_body`` is given) one host-fit truncation would
    cut, recognised by the truncation marker ``_fit_document`` stamps
    with the document's own length. ``None`` for a plain ``document``
    body or a trusted document that fits whole. The count is the
    recipient-recovered stripped text (ADR 0051).
    """
    if not _with_body_is_trusted_document(context.workflow_steps, context.with_body):
        return None
    measured = len(document.strip())
    limit = context.trusted_comment_max_chars
    if measured > limit:
        return (
            (
                f"error: trusted document {context.with_body!r} is {measured} "
                f"characters, exceeding the {limit}-character limit by "
                f"{measured - limit}; refusing to post an incomplete brief"
            ),
            measured,
            limit,
        )
    if rendered_body is not None and (
        f"[truncated: {len(document)} characters total," in rendered_body
    ):
        return (
            (
                f"error: trusted document {context.with_body!r} is {measured} "
                f"characters (within the {limit}-character limit) but would "
                "be truncated to fit the host body limit; refusing to post "
                "an incomplete brief"
            ),
            measured,
            limit,
        )
    return None


def run_post_comment(
    *,
    context: PublicationContext,
    workspace: Path,
) -> PostCommentOutcome:
    """Post one comment on the input issue or pull request (§10.7).

    The named ``document`` renders with a provenance footer carrying no
    revision. A ``trusted-document`` body over the effective per-comment
    limit — or one host-fit truncation would cut — is refused as
    ``error`` before its intent is recorded, with a not-performed record
    instead (ADR 0051); a plain ``document`` posts either way. On a
    GitLab issue a ``document`` carrying an active Quick
    Action is refused as ``error`` before its intent is recorded (#881).
    There is no facts-mode comment. ``requires`` is checked for
    the revision being published before any write; the Gate runs before the
    write and Drift or withdrawal raises :class:`GateFailed`. Every
    attempted write records its Effect Intent before the write and its
    Receipt after it (§14.1); an already-posted comment is found by key and
    never written twice.
    """
    attempt_id = context.attempt_id
    workflow_id = context.workflow_id
    input_number = context.input_number
    raw_input_type = context.input_type
    assert raw_input_type is not None, "post-comment needs input_type in context"
    input_type = raw_input_type
    config_digest = context.config_digest
    with_body = context.with_body
    with_requires = context.with_requires
    validation_registry = context.validation_registry
    tree_id = context.tree_id
    gate = context.gate
    claim_active = context.claim_active
    inputs = context.inputs
    code_host = context.code_host
    ledger = context.ledger
    step_id = context.step_id
    seq = context.seq
    tree = tree_id if tree_id is not None else tree_identity(workspace)
    registry = validation_registry if validation_registry is not None else ValidationRegistry()
    if with_requires and not registry.holds(with_requires, tree):
        return PostCommentOutcome(
            result="requirement-unmet",
            comment_id=None,
            facts={"tree_id": tree, "requires": [list(pair) for pair in with_requires]},
            detail="requirement-unmet: no passed run-validation is bound to this tree",
        )
    _check_gate(gate, claim_active)

    if ledger is None:
        return PostCommentOutcome(
            result="error",
            comment_id=None,
            facts={"tree_id": tree, "with_body": with_body},
            detail="error: no Run Ledger resolves with.body",
        )
    try:
        document, artifact_ref = resolve_document(ledger, attempt_id, with_body)
    except DocumentResolutionError as exc:
        return PostCommentOutcome(
            result="error",
            comment_id=None,
            facts={"tree_id": tree, "with_body": with_body},
            detail=f"error: {exc}",
        )
    # A trusted brief is refused whole rather than posted cut
    # (ADR 0051): the count is the recipient-recovered stripped text —
    # disclaimer and ``Supersedes`` lines count, the runtime footer and
    # Attempt Marker do not.
    refusal = _trusted_document_refusal(context, document)
    if refusal is not None:
        reason, measured, limit = refusal
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return PostCommentOutcome(
            result="error",
            comment_id=None,
            facts={
                "tree_id": tree,
                "with_body": with_body,
                "trusted_comment_chars": measured,
                "trusted_comment_max_chars": limit,
            },
            detail=reason,
        )
    if input_type in ("issue", "pull-request"):
        # A GitLab issue or merge-request note executes Quick Actions
        # (#881, #945): a document carrying one is refused through the
        # operation's error path before its Effect Intent is recorded.
        # Worker-composed notes (Claim, terminal) are escaped by the
        # tracker/host instead, with their Attempt Marker preserved.
        from coding_agent.inputs.gitlab_tracker import is_gitlab_tracker

        if is_gitlab_tracker(inputs):
            quick_refusal = _reject_gitlab_quick_actions(document)
            if quick_refusal is not None:
                return PostCommentOutcome(
                    result="error",
                    comment_id=None,
                    facts={"tree_id": tree, "input_number": input_number},
                    detail=quick_refusal,
                )
    marker = AttemptMarker(
        attempt=attempt_id,
        kind=POST_COMMENT_KIND,
        step=step_id,
        execution_number=seq,
        ordinal=0,
    )
    body = render_comment_body(
        document=document,
        artifact_ref=artifact_ref,
        attempt_id=attempt_id,
        workflow_id=workflow_id,
        step_id=step_id,
        config_digest=config_digest,
        effect_marker=code_host.format_marker(marker),
        max_body_chars=code_host.profile.max_body_chars,
    )
    # Inside the comment limit yet host-fit-truncated by
    # ``_fit_document``: posting would still hand the recipient a cut
    # brief, so refuse it the same way, before any intent.
    refusal = _trusted_document_refusal(context, document, rendered_body=body)
    if refusal is not None:
        reason, measured, limit = refusal
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return PostCommentOutcome(
            result="error",
            comment_id=None,
            facts={
                "tree_id": tree,
                "with_body": with_body,
                "trusted_comment_chars": measured,
                "trusted_comment_max_chars": limit,
            },
            detail=reason,
        )
    outcome = drive_effect(
        identity=EffectIdentity(
            attempt_id=attempt_id,
            step_id=step_id,
            seq=seq,
            ordinal=0,
            number=input_number,
            input_type=input_type,
        ),
        ports=EffectPorts(inputs=inputs, code_host=code_host, ledger=ledger),
        payload=EffectPayload(
            module=POST_COMMENT,
            target=CommentTarget(
                input_number=input_number, input_type=input_type
            ),
            body=body,
            intent_payload=(
                f"post-comment {attempt_id}: comment on "
                f"{input_type} {input_number}\n{body}"
            ),
            record_intent=True,
        ),
    )
    if isinstance(outcome, (Landed, Performed)):
        comment: InputComment = outcome.effect
        if isinstance(outcome, Landed):
            return PostCommentOutcome(
                result="posted",
                comment_id=comment.comment_id,
                facts={
                    "tree_id": tree,
                    "input_number": input_number,
                    "comment_id": comment.comment_id,
                },
                detail=f"posted: comment {comment.comment_id} already carries this Attempt",
            )
        return PostCommentOutcome(
            result="posted",
            comment_id=comment.comment_id,
            facts={
                "tree_id": tree,
                "input_number": input_number,
                "comment_id": comment.comment_id,
            },
            detail=f"posted: comment {comment.comment_id} on {input_type} {input_number}",
        )
    if isinstance(outcome, Failed):
        reason = f"error: {outcome.error}"
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, 0, reason=reason
        )
        return PostCommentOutcome(
            result="error",
            comment_id=None,
            facts={"tree_id": tree, "input_number": input_number},
            detail=reason,
        )
    assert isinstance(outcome, NotPerformed)
    return PostCommentOutcome(
        result="error",
        comment_id=None,
        facts={"tree_id": tree, "input_number": input_number},
        detail=f"error: {outcome.reason}",
    )


# --- Graph integration --------------------------------------------------------


@dataclass
class PublishingOperationRunner:
    """The production S7b :class:`OperationRunner` (§10.1, §10.5–§10.9, §14).

    Delegates the S7a local operations to a :class:`LocalOperationRunner`
    (sharing its Validation Registry, Gate, workspace and pull-request
    compare-and-swap head) and runs the publishing operations for real:
    resolving the named ``document`` from the Run Ledger, rendering the
    fixed publication body around it, and writing through the ports with
    an Effect Intent and Receipt per write.

    The Worker holds two bindings (ADR 0038): ``tracker`` is the input
    binding the Attempt publishes through — the Issue Tracker binding
    for an issue Workflow, the Code Host's pull-request facet for a
    pull-request Workflow (#948) — and ``code_host`` is the Code Host
    binding for repository reads and delivery. The v4 GitHub
    arrangement binds both to the same verified repository, credential
    and Agent Identity.
    """

    local: LocalOperationRunner
    tracker: InputPort
    code_host: CodeHostPort
    workflow_id: str
    config_digest: str
    issue_title: str = ""
    base_branch: str = "main"
    base_revision: str = ""
    claim_active: bool = True
    claimed_work_commit: str | None = None
    claimed_ref: str | None = None
    claimed_base_revision: str | None = None
    workflow_steps: Mapping[str, WorkflowStep] = field(default_factory=dict)
    """The Workflow's steps, for ``trusted-document`` body checks (ADR 0051)."""
    trusted_comment_max_chars: int = DEFAULT_TRUSTED_COMMENT_MAX_CHARS
    """The effective per-comment Trusted Comment limit (ADR 0051)."""

    def run(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: PublishingOperationLedger,
    ) -> OperationExecution:
        """Run one ``operation`` step (§10.1–§10.9)."""
        assert step.operation is not None, "PublishingOperationRunner needs an operation step"
        if step.operation in (
            "check-readiness",
            "run-validation",
            "commit-and-push",
            "update-from-base",
            "read-ci-status",
            "read-base-conflict",
        ):
            return self.local.run(step, seq, attempt_id, ledger)
        assert step.operation in PUBLISHING_OPERATIONS, (
            f"PublishingOperationRunner cannot run {step.operation!r}"
        )
        return self._run_publishing(
            step, seq, attempt_id, ledger, with_body=step.with_body
        )

    def _run_publishing(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: PublicationLedger,
        *,
        with_body: str | None,
    ) -> OperationExecution:
        """Dispatch one publishing ``operation`` step to its S7b executor."""
        assert step.operation is not None
        runners = {
            "open-pull-request": self._run_open_pull_request,
            "publish-review": self._run_publish_review,
            "post-comment": self._run_post_comment,
            "enable-auto-merge": self._run_enable_auto_merge,
        }
        assert step.operation in runners, (
            f"PublishingOperationRunner cannot run {step.operation!r}"
        )
        return runners[step.operation](
            step, seq, attempt_id, ledger, with_body=with_body
        )

    def _run_open_pull_request(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: PublicationLedger,
        *,
        with_body: str | None,
    ) -> OperationExecution:
        """Run one ``open-pull-request`` step through its S7b executor."""
        outcome = run_open_pull_request(
            context=PublicationContext(
                attempt_id=attempt_id,
                workflow_id=self.workflow_id,
                input_number=self.local.input_number,
                config_digest=self.config_digest,
                inputs=self.tracker,
                code_host=self.code_host,
                with_body=with_body,
                with_requires=step.with_requires,
                validation_registry=self.local.validation_registry,
                gate=self.local.gate,
                claim_active=self.claim_active,
                ledger=ledger,
                step_id=step.id,
                seq=seq,
                workflow_steps=self.workflow_steps,
                trusted_comment_max_chars=self.trusted_comment_max_chars,
            ),
            git=self.local.git,
            issue_title=self.issue_title,
            branches=PullRequestBranches(
                attempt_branch=self.local.attempt_branch,
                base_branch=self.base_branch,
                base_revision=self.base_revision,
            ),
            claimed=ClaimedRevision(
                claimed_work_commit=self.claimed_work_commit,
                claimed_ref=self.claimed_ref,
                claimed_base_revision=self.claimed_base_revision,
            ),
            draft=bool(step.with_draft),
        )
        payload: dict[str, object] = {"result": outcome.result}
        if outcome.revision is not None:
            payload["revision"] = outcome.revision
        if outcome.pull_number is not None:
            payload["pull_number"] = outcome.pull_number
        if outcome.pull_url is not None:
            payload["pull_url"] = outcome.pull_url
        return OperationExecution(
            result=outcome.result,
            payload=payload,
            facts={**outcome.facts, "detail": outcome.detail},
        )

    def _run_publish_review(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: PublicationLedger,
        *,
        with_body: str | None,
    ) -> OperationExecution:
        """Run one ``publish-review`` step through its S7b executor."""
        review_outcome = run_publish_review(
            context=PublicationContext(
                attempt_id=attempt_id,
                workflow_id=self.workflow_id,
                input_number=self.local.input_number,
                config_digest=self.config_digest,
                inputs=self.tracker,
                code_host=self.code_host,
                with_body=with_body,
                with_requires=step.with_requires,
                validation_registry=self.local.validation_registry,
                gate=self.local.gate,
                claim_active=self.claim_active,
                ledger=ledger,
                step_id=step.id,
                seq=seq,
                workflow_steps=self.workflow_steps,
                trusted_comment_max_chars=self.trusted_comment_max_chars,
            ),
            workspace=self.local.git.workspace,
            expected_head=self.local.expected_head,
        )
        review_payload: dict[str, object] = {"result": review_outcome.result}
        if review_outcome.head is not None:
            review_payload["head"] = review_outcome.head
        if review_outcome.review_id is not None:
            review_payload["review_id"] = review_outcome.review_id
        return OperationExecution(
            result=review_outcome.result,
            payload=review_payload,
            facts={**review_outcome.facts, "detail": review_outcome.detail},
        )

    def _run_post_comment(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: PublicationLedger,
        *,
        with_body: str | None,
    ) -> OperationExecution:
        """Run one ``post-comment`` step through its S7b executor."""
        comment_outcome = run_post_comment(
            context=PublicationContext(
                attempt_id=attempt_id,
                workflow_id=self.workflow_id,
                input_number=self.local.input_number,
                config_digest=self.config_digest,
                inputs=self.tracker,
                code_host=self.code_host,
                with_body=with_body,
                with_requires=step.with_requires,
                validation_registry=self.local.validation_registry,
                gate=self.local.gate,
                claim_active=self.claim_active,
                ledger=ledger,
                step_id=step.id,
                seq=seq,
                input_type=cast(InputType, self.local.input_type),
                workflow_steps=self.workflow_steps,
                trusted_comment_max_chars=self.trusted_comment_max_chars,
            ),
            workspace=self.local.git.workspace,
        )
        comment_payload: dict[str, object] = {"result": comment_outcome.result}
        if comment_outcome.comment_id is not None:
            comment_payload["comment_id"] = comment_outcome.comment_id
        return OperationExecution(
            result=comment_outcome.result,
            payload=comment_payload,
            facts={**comment_outcome.facts, "detail": comment_outcome.detail},
        )

    def _run_enable_auto_merge(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: PublicationLedger,
        *,
        with_body: str | None,
    ) -> OperationExecution:
        """Run one ``enable-auto-merge`` step through its S7b executor."""
        _ = with_body
        auto_merge_outcome = run_enable_auto_merge(
            git=self.local.git,
            attempt_id=attempt_id,
            workflow_id=self.workflow_id,
            input_number=self.local.input_number,
            attempt_branch=self.local.attempt_branch,
            config_digest=self.config_digest,
            with_method=step.with_method,
            with_requires=step.with_requires,
            validation_registry=self.local.validation_registry,
            gate=self.local.gate,
            claim_active=self.claim_active,
            inputs=self.tracker,
            code_host=self.code_host,
            ledger=ledger,
            step_id=step.id,
            seq=seq,
            input_type=self.local.input_type,
            expected_head=self.local.expected_head,
        )
        auto_merge_payload: dict[str, object] = {"result": auto_merge_outcome.result}
        if auto_merge_outcome.pull_number is not None:
            auto_merge_payload["pull_number"] = auto_merge_outcome.pull_number
        if auto_merge_outcome.merge_method is not None:
            auto_merge_payload["merge_method"] = auto_merge_outcome.merge_method
        return OperationExecution(
            result=auto_merge_outcome.result,
            payload=auto_merge_payload,
            facts={**auto_merge_outcome.facts, "detail": auto_merge_outcome.detail},
        )


def publishing_operations() -> frozenset[str]:
    """The S7b publishing operations, for the graph's runner consult (§10.9)."""
    return PUBLISHING_OPERATIONS
