"""The GitLab Self-Managed Code Host adapter of ``CodeHostPort``.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (Workflow
Inputs and selection: candidates are the open merge requests of the pinned
project carrying the Selection Label), §6 (the Claim: assignment plus a
Claim comment bearing an Attempt Marker, read back before any Attempt
exists), §10 (Runtime Operations on merge requests: open, review, CI,
auto-merge, inherited work) and §18 (dedicated-only authorisation: a
GitLab host has no repository-owner identity).

Row ids: INP-1 … INP-14 (merge-request facet), OP-14.

Every request goes through the ``GitLabClient`` transport with the
``PRIVATE-TOKEN`` header; the secret itself is never logged or copied into
an exception: only status codes, paths and header values travel outward.
"""
from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote, urlencode

import requests

from coding_agent.gitlab.client import GitLabClient, api_base_for_instance
from coding_agent.gitlab.errors import classify_gitlab_failure, request_with_retry
from coding_agent.inputs.errors import (
    CredentialFailure,
    HostFailure,
    InputNotFound,
    PermissionRefusal,
    RateLimitExhausted,
    StepTrackerError,
)
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    AgentFacts,
    AutoMergeState,
    AutoMergeUnavailable,
    BaseConflictState,
    CiActionsJob,
    CiCommitStatus,
    ClosingIssueReference,
    InputComment,
    InputPort,
    InputPullRequest,
    InputReview,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.profile import GITHUB_PROFILE, CodeHostProfile
from coding_agent.inputs.tracker_common import (
    authored_by_agent,
    first_match,
    is_idempotent_missing,
)

if TYPE_CHECKING:
    from coding_agent.inputs.gitlab_tracker import GitLabTracker

_logger = logging.getLogger(__name__)

_DETAILED_MERGE_STATUS_RE = re.compile(r"[a-z][a-z0-9_]*")
_SHA_RE = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")

_MR_PAGE_SIZE = 100
"""One merge-request (or blocks) page; a full page may have a successor."""

_FOREIGN_HEAD_MARKER_SUFFIX = "#gitlab-foreign-or-unverifiable"
"""Suffix marking a merge-request head that is not verifiably same-project.

Reported as ``head_repo`` for a fork or unverifiable MR so the shared
``selection.exclusion_reason`` fork guard (a known foreign ``head_repo``)
excludes it; it is guaranteed to differ from ``target_repo``.
"""

_LINK_NEXT_RE = re.compile(r"""rel\s*=\s*(?:"next"|'next'|next)(?=[\s;,]|$)""")
_LINK_PAGE_RE = re.compile(r"[?&]page=(\d+)")


def _header_value(headers: Mapping[str, Any] | None, name: str) -> str | None:
    """One response header by name, case-insensitively where needed."""
    if not headers:
        return None
    value = headers.get(name)
    if value is not None:
        return str(value)
    for key, candidate in headers.items():
        if str(key).lower() == name.lower():
            return str(candidate)
    return None


def _is_missing_blocks_endpoint_body(response: requests.Response) -> bool:
    """Whether a ``/blocks`` 404 body is the recognised missing-endpoint shape (#965).

    Recognised iff the JSON body is a mapping whose ``error`` is exactly
    ``"404 Not Found"`` (extra keys allowed) — the body an instance
    without the Enterprise-only route gives for a nonexistent path.
    Invalid JSON and non-mapping bodies are unrecognised.
    """
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, Mapping) and body.get("error") == "404 Not Found"


def _next_page_after(
    headers: Mapping[str, Any] | None, *, page: int, count: int, path: str
) -> int | None:
    """The next page number after ``page``, or ``None`` at the end of a list.

    The indicators are a non-empty ``x-next-page`` header and a ``Link``
    part with ``rel="next"`` (its ``page=`` value; the URL is never
    followed). Any indicator present must agree with the others and equal
    ``page + 1``. With no indicator the list continues only after a full
    page of exactly ``_MR_PAGE_SIZE`` entries, so missing count headers
    never truncate a list carrying a next indicator, and a short page
    with a next indicator is followed.
    """
    indicators: list[int] = []
    raw_next = _header_value(headers, "x-next-page")
    if raw_next is not None and raw_next.strip() != "":
        try:
            indicators.append(int(raw_next.strip()))
        except ValueError as exc:
            raise StepTrackerError(
                f"GET {path} returned a malformed x-next-page header",
                method="GET",
                path=path,
                failure_class="gitlab",
            ) from exc
    link = _header_value(headers, "Link")
    if link:
        for part in link.split(","):
            if _LINK_NEXT_RE.search(part):
                match = _LINK_PAGE_RE.search(part) or re.search(r"page=(\d+)", part)
                if match is None:
                    raise StepTrackerError(
                        f"GET {path} returned a next link without a page",
                        method="GET",
                        path=path,
                        failure_class="gitlab",
                    )
                indicators.append(int(match.group(1)))
    expected = page + 1
    if indicators:
        if len(set(indicators)) != 1 or indicators[0] != expected:
            raise StepTrackerError(
                f"GET {path} returned a conflicting next-page header",
                method="GET",
                path=path,
                failure_class="gitlab",
            )
        return expected
    if count == _MR_PAGE_SIZE:
        return expected
    return None


_CI_PAGE_SIZE = 100
"""GitLab list page size for CI reads (ADR 0050)."""

_MAX_CI_PAGES = 100
"""Hard page bound for CI reads; exceeding it fails closed, never truncates (ADR 0050)."""

_GITLAB_JOB_QUEUED_STATUSES = frozenset(
    {"created", "waiting_for_resource", "preparing", "pending", "scheduled"}
)
"""GitLab pipeline job states that have not started running yet (ADR 0050)."""

_GITLAB_AUTO_MERGE_QUALIFYING_PIPELINE_STATUSES = (
    _GITLAB_JOB_QUEUED_STATUSES | {"running"}
)
"""Pipeline states in which ``enable-auto-merge`` may send its PUT (§10.9, #1004).

The pipeline exists and has not finished: the queued states plus
``running``. Missing, finished, ``canceling``, ``manual`` and
``waiting_for_callback`` pipelines never qualify.
"""

_GITLAB_JOB_STATUSES = frozenset(
    {
        "success",
        "failed",
        "canceled",
        "canceling",
        "skipped",
        "running",
        "manual",
        "waiting_for_callback",
    }
    | _GITLAB_JOB_QUEUED_STATUSES
)
"""Every GitLab pipeline job/pipeline status the CI Status mapping knows (ADR 0050)."""

_GITLAB_COMMIT_STATUS_STATES = frozenset(
    {
        "success",
        "skipped",
        "failed",
        "canceled",
        "error",
        "pending",
        "created",
        "waiting_for_resource",
        "preparing",
        "running",
        "scheduled",
        "manual",
        "canceling",
        "waiting_for_callback",
    }
)
"""Every GitLab commit-status state the CI Status mapping knows (ADR 0050)."""

_GITLAB_COMMIT_STATUS_PENDING_STATES = frozenset(
    {
        "pending",
        "created",
        "waiting_for_resource",
        "preparing",
        "running",
        "scheduled",
        "canceling",
        "waiting_for_callback",
    }
)
"""GitLab commit-status states that have not settled yet (ADR 0050)."""


def _ci_malformed(what: str) -> StepTrackerError:
    """One fail-closed malformed GitLab CI read (ADR 0050)."""
    return StepTrackerError(
        f"GET returned a malformed {what}", failure_class="gitlab"
    )


def _ci_pipeline_id_and_sha(entry: dict[str, Any]) -> tuple[int, str]:
    """Validate one pipeline entry's identity fields (ADR 0050)."""
    pipeline_id = entry.get("id")
    sha = entry.get("sha")
    if type(pipeline_id) is not int or not isinstance(sha, str):
        raise _ci_malformed("pipeline entry (non-integer id or missing sha)")
    return pipeline_id, sha


def _validate_ci_job(entry: dict[str, Any], pipeline_id: int) -> dict[str, Any]:
    """Validate one pipeline job entry against the requested pipeline (ADR 0050)."""
    job_id = entry.get("id")
    name = entry.get("name")
    status = entry.get("status")
    allow_failure = entry.get("allow_failure")
    pipeline = entry.get("pipeline")
    job_pipeline_id = pipeline.get("id") if isinstance(pipeline, dict) else None
    if (
        type(job_id) is not int
        or not isinstance(name, str)
        or not name
        or not isinstance(status, str)
        or status not in _GITLAB_JOB_STATUSES
        or type(allow_failure) is not bool
        or type(job_pipeline_id) is not int
        or job_pipeline_id != pipeline_id
    ):
        raise _ci_malformed(
            "pipeline job entry (bad id, name, status, allow_failure or pipeline)"
        )
    return entry


def _gitlab_job_to_port(
    entry: dict[str, Any], *, head_sha: str, pipeline_id: int
) -> CiActionsJob:
    """Normalise one GitLab pipeline job into the shared vocabulary (ADR 0050)."""
    raw_status = str(entry["status"])
    allow_failure = bool(entry["allow_failure"])
    if raw_status == "success":
        status, conclusion = "completed", "success"
    elif raw_status == "failed":
        status, conclusion = "completed", "failure"
    elif raw_status == "canceled":
        status, conclusion = "completed", "cancelled"
    elif raw_status == "skipped":
        status, conclusion = "completed", "skipped"
    elif raw_status in ("running", "canceling"):
        status, conclusion = "in_progress", None
    elif raw_status == "waiting_for_callback":
        status, conclusion = "waiting", None
    elif raw_status in _GITLAB_JOB_QUEUED_STATUSES:
        status, conclusion = "queued", None
    elif allow_failure:  # manual, optional: never blocks
        status, conclusion = "completed", "neutral"
    else:  # manual, blocking: waits for a human
        status, conclusion = "waiting", None
    web_url = entry.get("web_url")
    return CiActionsJob(
        job_id=int(entry["id"]),
        run_id=pipeline_id,
        workflow_name="",
        job_name=str(entry["name"]),
        status=status,
        conclusion=conclusion,
        head_sha=head_sha,
        details_url=web_url if isinstance(web_url, str) else "",
        raw_status=raw_status,
        allow_failure=allow_failure,
    )


def _gitlab_commit_status_state(raw_status: str, allow_failure: bool) -> str:
    """Normalise one GitLab commit-status state for classification (ADR 0050)."""
    if raw_status in ("success", "skipped"):
        return "success"
    if raw_status in ("failed", "canceled"):
        return "failure"
    if raw_status == "error":
        return "error"
    if raw_status in _GITLAB_COMMIT_STATUS_PENDING_STATES:
        return "pending"
    # manual: an optional manual status never blocks; a blocking one pends.
    return "success" if allow_failure else "pending"


def _gitlab_pipeline_status_state(raw_status: str) -> str:
    """Normalise a jobless pipeline's own status for classification (ADR 0050)."""
    if raw_status in ("success", "skipped"):
        return "success"
    if raw_status in ("failed", "canceled"):
        return "failure"
    return "pending"


@dataclass
class MergeRequestDependenciesWarningState:
    """Warn-once-per-Worker-start state for a missing ``/blocks`` endpoint (#965).

    One instance is shared by every host belonging to a single Worker
    start (see :func:`make_gitlab_code_host` and the operator-listener
    queue binding in ``worker/startup.py``); a fresh state warns again.
    Presence is never cached for behaviour — only the log line is.
    """

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _warned: bool = field(default=False, repr=False, compare=False)

    def warn_missing_endpoint(self, path: str) -> None:
        """Log the missing-endpoint warning once, thread-safely."""
        with self._lock:
            if self._warned:
                return
            self._warned = True
        _logger.warning(
            "GitLab instance does not offer the merge request dependencies "
            "endpoint (GET %s returned 404); treating merge requests as "
            "having no native blockers",
            path,
        )


@dataclass
class GitLabCodeHost:
    """A ``CodeHostPort`` over the GitLab Self-Managed REST API."""

    is_gitlab_code_host: ClassVar[bool] = True
    """A GitLab Code Host: GitLab delivery safeguards key off this."""

    is_gitlab_tracker: ClassVar[bool] = True
    """Serving GitLab issues through its issue-tracker facet (§10.5): the
    dedicated-only rule and Quick Actions apply."""

    project_path: str
    project_id: int
    instance_url: str
    client: GitLabClient
    agent_login: str
    agent_id: int | None = None
    description_blockers: bool = False
    """The issue tracker's declared-blocker default (§5.3), used when a
    ``has_open_blocker`` call omits the Workflow's setting."""
    base_branch: str = "main"
    canonical_remote: str = ""
    sleep: Callable[[float], None] = field(default_factory=lambda: __import__("time").sleep)
    now: Callable[[], float] = field(default_factory=lambda: __import__("time").time)
    profile: CodeHostProfile = GITHUB_PROFILE
    mr_dependencies_warning_state: MergeRequestDependenciesWarningState = field(
        default_factory=MergeRequestDependenciesWarningState, repr=False, compare=False
    )
    _issue_tracker: GitLabTracker | None = field(default=None, repr=False, compare=False)

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """One §14.4-classified call; statuses outside 401/403/429 are returned.

        A 5xx on a request that creates an object (a ``POST``) raises a
        transient ``StepTrackerError`` here, so the effect driver
        re-looks the write up by Attempt Marker before repeating it.
        """
        response = request_with_retry(
            self.client,
            method,
            path,
            sleep=self.sleep,
            now=self.now,
            raise_other=False,
            **kwargs,
        )
        if method == "POST" and 500 <= response.status_code <= 599:
            raise StepTrackerError(
                f"{method} {path} returned {response.status_code}",
                transient=True,
                method=method,
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return response

    def _get(self, path: str, **kwargs: Any) -> requests.Response:
        """One classified ``GET``."""
        return self._request("GET", path, **kwargs)

    def _issues(self) -> GitLabTracker:
        """The issue tracker over the same client, created lazily."""
        if self._issue_tracker is None:
            from coding_agent.inputs.gitlab_tracker import GitLabTracker

            self._issue_tracker = GitLabTracker(
                project_path=self.project_path,
                project_id=self.project_id,
                instance_url=self.instance_url,
                client=self.client,
                agent_login=self.agent_login,
                agent_id=self.agent_id,
                description_blockers=self.description_blockers,
                sleep=self.sleep,
                now=self.now,
                _profile=self.profile,
            )
        return self._issue_tracker

    @property
    def target_repo(self) -> str:
        """The pinned project path."""
        return self.project_path

    @property
    def pull_requests(self) -> InputPort:
        """The merge-request facet: pull-request Workflows claim through it."""
        return self

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        """The merge-request-to-issue link line (§10.5).

        A numeric GitLab issue iid renders through the profile
        (the closing-keyword line ready, the non-closing line draft) — the shape the
        coinciding GitLab tracker needs. A non-numeric ref is already
        a foreign tracker key (the Jira pairing passes ``PROJ-N``):
        it travels unchanged, never as a closing line over a Jira key.
        """
        if ref.isdigit():
            return self.profile.delivery_reference(ref, draft=draft)
        return ref

    def format_marker(self, marker: AttemptMarker) -> str:
        """Render an Attempt Marker to its short line."""
        from coding_agent.inputs.marker import format_attempt_marker

        return format_attempt_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """GitLab writes the v2 Round Handoff record (#995, §8)."""
        return 2

    def fetch_agent_identity(self) -> AgentFacts:
        """The Agent Identity facts."""
        return AgentFacts(login=self.agent_login, account_id=self.agent_id or 0)

    def fetch_repository_owner_id(self) -> int:
        """No repository-owner identity on GitLab: dedicated-only rule."""
        return 0

    def list_closing_issue_references(
        self, number: int
    ) -> tuple[ClosingIssueReference, ...]:
        """List this merge request's closing issues per GitLab (§7.4, ADR 0046).

        Reads the project's ``closes_issues`` endpoint for the merge
        request — GitLab's own closing set. An entry whose
        ``project_id`` is this project reports this host's repository;
        an entry from another project reports a distinct
        ``<target>#gitlab-project:<id>`` repository, so the caller
        resolves it to ``another-repository`` (or ``several`` beside a
        same-project entry) and never pins a local issue of the same
        number (#970). An entry without a usable ``project_id`` or
        ``iid`` fails closed. A failed read raises, folded into an
        absent ``unreadable`` by the caller.
        """
        response = self._get(
            f"/projects/{self.project_id}/merge_requests/{number}/closes_issues"
        )
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET closes_issues/{number} returned {response.status_code}",
                failure_class="gitlab",
            )
        body = response.json()
        if not isinstance(body, list):
            raise StepTrackerError(
                f"GET closes_issues/{number} returned an unexpected body",
                failure_class="gitlab",
            )
        def _positive_int(entry: dict[str, Any], field: str) -> int:
            raw = entry.get(field)
            if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
                raise StepTrackerError(
                    f"GET closes_issues/{number} returned an entry "
                    f"with an invalid {field} {raw!r}",
                    failure_class="gitlab",
                )
            return raw

        references: list[ClosingIssueReference] = []
        for entry in body:
            if not isinstance(entry, dict):
                raise StepTrackerError(
                    f"GET closes_issues/{number} returned a non-object entry",
                    failure_class="gitlab",
                )
            raw_iid = _positive_int(entry, "iid")
            raw_project_id = _positive_int(entry, "project_id")
            repository = (
                self.target_repo
                if raw_project_id == self.project_id
                else f"{self.target_repo}#gitlab-project:{raw_project_id}"
            )
            references.append(
                ClosingIssueReference(number=raw_iid, repository=repository)
            )
        return tuple(references)

    def fetch_base_tip(self, base_branch: str) -> str:
        """The base-branch tip SHA through the repository-branches API."""
        from urllib.parse import quote

        encoded = quote(base_branch, safe="")
        response = self._get(f"/projects/{self.project_id}/repository/branches/{encoded}")
        if response.status_code != 200:
            raise StepTrackerError(f"GET branches/{base_branch} returned {response.status_code}", failure_class="gitlab")
        body = response.json()
        commit = body.get("commit", {}) if isinstance(body, dict) else {}
        sha = commit.get("id") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not sha:
            raise StepTrackerError(f"GET branches/{base_branch} carried no commit id", failure_class="gitlab")
        return sha

    def fetch_branch_sha(self, branch: str) -> str | None:
        """The live source-branch SHA without a workspace; ``None`` where missing.

        ``None`` on a 404 (the ref is gone, so a pending create cannot be
        repeated). Any other non-200, a transport failure, a non-mapping
        body or a missing commit id raises, preserving the unsettled
        intent for a later restart.
        """
        from urllib.parse import quote

        encoded = quote(branch, safe="")
        try:
            response = self._get(
                f"/projects/{self.project_id}/repository/branches/{encoded}"
            )
        except HostFailure:
            raise
        except Exception as exc:
            raise StepTrackerError(
                f"GET branches/{branch!r} failed: {exc!r}",
                failure_class="gitlab",
            ) from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET branches/{branch!r} returned {response.status_code}",
                failure_class="gitlab",
            )
        body = response.json()
        if not isinstance(body, dict):
            raise StepTrackerError(
                f"GET branches/{branch!r} returned a non-mapping body",
                failure_class="gitlab",
            )
        commit = body.get("commit", {})
        sha = commit.get("id") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not sha:
            raise StepTrackerError(
                f"GET branches/{branch!r} carried no commit id",
                failure_class="gitlab",
            )
        return sha

    # --- Selection reads (merge requests as pull requests) ---
    def _mr_head_repo(self, mr: dict[str, Any]) -> str:
        """The head repository reported for a merge request (#943).

        Only an MR whose ``source_project_id`` and ``target_project_id``
        are both genuine ``int`` values equal to the pinned project is
        verifiably same-project, and reports the project path. Every
        other case (fork, target mismatch, missing, non-int, bool)
        reports the documented foreign-or-unverifiable marker, which
        differs from ``target_repo`` so the shared fork guard in
        ``exclusion_reason`` excludes it (``"fork"``) rather than the
        read raising and poisoning the whole list.
        """
        source = mr.get("source_project_id")
        target = mr.get("target_project_id")
        if (
            type(source) is int
            and type(target) is int
            and source == self.project_id
            and target == self.project_id
        ):
            return self.project_path
        return f"{self.project_path}{_FOREIGN_HEAD_MARKER_SUFFIX}"

    def _mr_to_tracked(self, mr: dict[str, Any]) -> TrackedInput:
        iid = mr.get("iid")
        if not isinstance(iid, int):
            raise StepTrackerError("merge request carried no iid", failure_class="gitlab")
        labels = tuple(mr.get("labels", []) or [])
        assignees = tuple(
            (user.get("username") for user in (mr.get("assignees") or []) if isinstance(user, dict))
        )
        author = mr.get("author") if isinstance(mr.get("author"), dict) else {}
        raw_author_id = author.get("id") if isinstance(author, dict) else None
        raw_description = mr.get("description", "")
        return TrackedInput(
            number=int(iid),
            input_type="pull-request",
            title=str(mr.get("title", "")),
            body="" if raw_description is None else str(raw_description),
            is_open=str(mr.get("state", "")) == "opened",
            labels=tuple(str(label) for label in labels),
            assignees=tuple(str(a) for a in assignees if a),
            created_at=str(mr.get("created_at", "")),
            author_login=str(author.get("username", "")) if isinstance(author, dict) else "",
            author_id=raw_author_id if type(raw_author_id) is int else None,
            draft=bool(mr.get("draft", False) or mr.get("work_in_progress", False)),
            merged=str(mr.get("state", "")) == "merged",
            head_sha=str(mr.get("sha", "") or "") or None,
            head_branch=str(mr.get("source_branch", "") or "") or None,
            head_repo=self._mr_head_repo(mr),
            base_branch=str(mr.get("target_branch", "") or "") or None,
        )

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        """Fetch one merge request by iid (an issue delegates to the tracker)."""
        if input_type == "issue":
            return self._issues().fetch_input(number, input_type)
        response = self._get(f"/projects/{self.project_id}/merge_requests/{number}")
        if response.status_code == 404:
            from coding_agent.inputs.errors import InputNotFound

            raise InputNotFound("GET", f"/projects/{self.project_id}/merge_requests/{number}")
        if response.status_code != 200:
            raise StepTrackerError(f"GET merge_requests/{number} returned {response.status_code}", failure_class="gitlab")
        body = response.json()
        if not isinstance(body, dict):
            raise StepTrackerError(f"GET merge_requests/{number} returned a non-mapping body", failure_class="gitlab")
        return self._mr_to_tracked(body)

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        """Open issues of the pinned project carrying the Selection Label."""
        return self._issues().list_issue_candidates(selection_label)

    def _paged_list_entries(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        first_response: requests.Response | None = None,
    ) -> list[dict[str, Any]]:
        """Every entry of a paginated GitLab list, in list order (#943).

        Pages are requested from page 1 with ``per_page=100``; the next
        page follows :func:`_next_page_after` (``x-next-page`` / ``Link``
        ``rel="next"`` indicators, else a full page). Any non-200 page,
        malformed JSON body, non-list body or non-mapping entry raises
        ``StepTrackerError(failure_class="gitlab")`` (the transport's
        ``request_with_retry`` classification and timeouts apply first),
        so no partial list is ever returned. This deliberately does not
        reuse the tracker ``collect_pages`` sweep, which stops at a
        short page even when a next-page indicator is present.
        """
        collected: list[dict[str, Any]] = []
        page = 1
        while True:
            if page == 1 and first_response is not None:
                response = first_response
            else:
                query = urlencode(
                    {**(params or {}), "per_page": _MR_PAGE_SIZE, "page": page}
                )
                response = self._get(f"{path}?{query}")
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET {path} returned {response.status_code}",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                )
            try:
                body = response.json()
            except ValueError as exc:
                raise StepTrackerError(
                    f"GET {path} returned a malformed body",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                ) from exc
            if not isinstance(body, list):
                raise StepTrackerError(
                    f"GET {path} returned a non-list body",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                )
            for entry in body:
                if not isinstance(entry, dict):
                    raise StepTrackerError(
                        f"GET {path} returned a non-mapping entry",
                        method="GET",
                        path=path,
                        status_code=response.status_code,
                        failure_class="gitlab",
                    )
                collected.append(entry)
            next_page = _next_page_after(
                response.headers, page=page, count=len(body), path=path
            )
            if next_page is None:
                return collected
            page = next_page

    def list_pull_request_candidates(self, selection_label: str) -> list[TrackedInput]:
        """Open merge requests carrying the Selection Label, across all pages."""
        entries = self._paged_list_entries(
            f"/projects/{self.project_id}/merge_requests", {"state": "opened"}
        )
        out: list[TrackedInput] = []
        for entry in entries:
            if selection_label in tuple(entry.get("labels", []) or []):
                out.append(self._mr_to_tracked(entry))
        return sorted(out, key=lambda item: (item.created_at, item.number))

    def _validate_open_mr_entry(self, entry: dict[str, Any]) -> None:
        """Fail the whole open-MR read on a malformed entry (#996).

        The ``skip-open-agent-pr`` filter proves its match from these
        fields (marker in the description, numeric author id, proven
        same-project head), so a read that cannot prove them must fail
        closed rather than silently read as "no open merge request".
        A proven fork (both project ids genuine ints, either different
        from the pinned project) is not malformed: it converts with the
        foreign-head marker and the shared fork guard excludes it.
        Candidate and single-fetch reads stay permissive (#943).
        """
        detail: str | None = None
        if type(entry.get("iid")) is not int:
            detail = "merge request carried no genuine iid"
        elif entry.get("state") not in ("opened", "closed", "merged"):
            detail = "merge request carried no recognised state"
        elif "description" not in entry or (
            entry["description"] is not None
            and not isinstance(entry["description"], str)
        ):
            detail = "merge request carried no readable description"
        elif not isinstance(entry.get("author"), dict):
            detail = "merge request carried no readable author"
        else:
            author = entry["author"]
            if type(author.get("id")) is not int:
                detail = "merge request author carried no genuine id"
            elif not isinstance(author.get("username"), str):
                detail = "merge request author carried no username"
            elif type(entry.get("source_project_id")) is not int or type(
                entry.get("target_project_id")
            ) is not int:
                detail = "merge request carried no genuine project ids"
        if detail is not None:
            raise StepTrackerError(detail, failure_class="gitlab")

    def list_open_pull_requests(self) -> list[TrackedInput]:
        """All open merge requests, across all pages, in list order.

        Every entry is validated first (#996): a malformed entry fails
        the whole read with no partial list, so a failed read never
        reads as zero open merge requests.
        """
        entries = self._paged_list_entries(
            f"/projects/{self.project_id}/merge_requests", {"state": "opened"}
        )
        for entry in entries:
            self._validate_open_mr_entry(entry)
        return [self._mr_to_tracked(entry) for entry in entries]

    # --- Claim and lifecycle writes (minimal GitLab mappings) ---
    def _mr_path(self, number: int) -> str:
        """The merge-request resource path for one MR iid."""
        return f"/projects/{self.project_id}/merge_requests/{number}"

    def _read_mr_payload(self, number: int) -> dict[str, Any]:
        """Fresh-read one merge request; a 404 is ``InputNotFound``."""
        path = self._mr_path(number)
        response = self._get(path)
        if response.status_code == 404:
            raise InputNotFound("GET", path)
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET {path} returned {response.status_code}",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise StepTrackerError(
                f"GET {path} returned a malformed body",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            ) from exc
        if not isinstance(body, dict):
            raise StepTrackerError(
                f"GET {path} returned a non-mapping body",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return body

    def _put_mr(self, number: int, payload: Mapping[str, Any]) -> None:
        """Replace fields on one merge request; a 5xx is transient (§14.4)."""
        from coding_agent.inputs.gitlab_tracker import _write_error

        path = self._mr_path(number)
        response = self._request("PUT", path, json=dict(payload))
        if response.status_code not in (200, 201):
            raise _write_error("PUT", path, response)

    def _put_mr_labels(self, number: int, payload: Mapping[str, Any]) -> None:
        """Write MR label deltas; a 404 here is the idempotent absent case."""
        from coding_agent.inputs.gitlab_tracker import _write_error

        path = self._mr_path(number)
        response = self._request("PUT", path, json=dict(payload))
        if is_idempotent_missing(response.status_code):
            return
        if response.status_code not in (200, 201):
            raise _write_error("PUT", path, response)

    def assign_input(self, number: int, input_type: InputType) -> None:
        """Assign the Agent Identity to the merge request (§6, #945).

        GitLab replaces the whole assignee list, so the merge request is
        read fresh before any write and every existing assignee is
        resolved to a numeric id (login-only entries through the user
        lookup; an unresolvable entry refuses the write). An already
        assigned Agent Identity is the lost-response no-op success. Any
        other assignee while the agent is absent refuses the Claim: an
        already-assigned merge request stays ineligible under the Any
        Assignee guard, and no note follows this refusal.
        """
        if input_type == "issue":
            self._issues().assign_input(number, input_type)
            return
        from coding_agent.inputs.gitlab_tracker import _assignee_entries

        payload = self._read_mr_payload(number)
        entries = _assignee_entries(payload)
        tracker = self._issues()
        agent_id = tracker._resolve_agent_id()
        if not agent_id:
            raise StepTrackerError(
                "the Agent Identity carries no numeric id",
                method="GET",
                path="/user",
                failure_class="gitlab",
            )
        current = [tracker._assignee_id_for(entry) for entry in entries]
        if agent_id in current:
            return
        if current:
            raise StepTrackerError(
                f"merge request {number} is already assigned to another user",
                method="PUT",
                path=self._mr_path(number),
                failure_class="gitlab",
            )
        self._put_mr(number, {"assignee_ids": [agent_id]})

    def unassign_input(self, number: int, input_type: InputType) -> None:
        """Remove only the Agent Identity's assignment from the MR (§6)."""
        if input_type == "issue":
            self._issues().unassign_input(number, input_type)
            return
        from coding_agent.inputs.gitlab_tracker import (
            _assignee_entries,
            _assignee_login,
        )

        payload = self._read_mr_payload(number)
        entries = _assignee_entries(payload)
        tracker = self._issues()
        if self.agent_id is not None:
            current = [tracker._assignee_id_for(entry) for entry in entries]
            if self.agent_id not in current:
                return
            remaining = [entry_id for entry_id in current if entry_id != self.agent_id]
        elif self.agent_login in [_assignee_login(entry) for entry in entries]:
            remaining = [
                tracker._assignee_id_for(entry)
                for entry in entries
                if _assignee_login(entry) != self.agent_login
            ]
        else:
            return
        self._put_mr(number, {"assignee_ids": remaining})

    def _mr_comment_from_payload(self, payload: dict[str, Any]) -> InputComment:
        """Read one MR note as a comment, with its numeric author id."""
        from coding_agent.inputs.gitlab_tracker import _user_id, _user_login, _user_map

        raw_id = payload.get("id")
        comment_id = (
            raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
        )
        author = _user_map(payload, "author")
        body = payload.get("body")
        text = body if isinstance(body, str) else ""
        created = payload.get("created_at")
        updated = payload.get("updated_at")
        return InputComment(
            comment_id=comment_id,
            body=text,
            author_login=_user_login(author),
            author_id=_user_id(author),
            marker_present="attempt=" in text and "kind=" in text,
            created_at=created if isinstance(created, str) else "",
            updated_at=updated if isinstance(updated, str) else None,
        )

    def post_claim_comment(
        self,
        number: int,
        input_type: InputType,
        body: str,
        marker: AttemptMarker | None = None,
    ) -> InputComment:
        """Post the Claim comment on the merge request (§6.1, #945).

        The note is escaped here — the single posting site for
        Worker-composed MR notes — so no composed Quick Action executes
        and the Attempt Marker stays byte-identical. A malformed 2xx
        (a non-mapping body or a missing/non-integer note id) raises and
        never counts as success; a 5xx/timeout stays transient through
        ``_request`` so the effect driver settles by marker lookup.
        """
        if input_type == "issue":
            return self._issues().post_claim_comment(
                number,
                input_type,
                body,
                marker
                or AttemptMarker(
                    attempt="", kind="claim", step="", execution_number=0, ordinal=0
                ),
            )
        from coding_agent.inputs.gitlab_tracker import (
            _write_error,
            escape_gitlab_quick_actions,
        )

        _ = marker
        path = f"{self._mr_path(number)}/notes"
        response = self._request(
            "POST", path, json={"body": escape_gitlab_quick_actions(body)}
        )
        if response.status_code not in (200, 201):
            raise _write_error("POST", path, response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise StepTrackerError(
                f"POST {path} returned a malformed body",
                method="POST",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            ) from exc
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"POST {path} returned a non-mapping body",
                method="POST",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        raw_id = payload.get("id")
        if not isinstance(raw_id, int) or isinstance(raw_id, bool):
            raise StepTrackerError(
                f"POST {path} carried no integer note id",
                method="POST",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        return self._mr_comment_from_payload(payload)

    def list_comments(self, number: int, input_type: InputType) -> list[InputComment]:
        """List merge-request notes, oldest first, across every page (§14)."""
        if input_type == "issue":
            return self._issues().list_comments(number, input_type)
        entries = self._paged_list_entries(
            f"{self._mr_path(number)}/notes",
            {"sort": "asc", "order_by": "created_at"},
        )
        return [
            self._mr_comment_from_payload(entry)
            for entry in entries
            if entry.get("system") is not True
        ]

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        """Find our MR note by the complete Attempt Marker (§14, #945).

        The first note in the full list whose body carries the exact
        rendered marker *and* whose author is the Agent Identity
        (numeric id where bound, otherwise login). A similar marker, a
        marker copied by another author, or a note on another input
        never matches — the lookup is scoped to this MR's notes.
        """
        if input_type == "issue":
            return self._issues().find_comment_by_marker(number, input_type, marker)
        rendered = self.format_marker(marker)
        return first_match(
            self.list_comments(number, input_type),
            lambda comment: rendered in comment.body,
            lambda comment: authored_by_agent(
                comment, agent_id=self.agent_id, agent_login=self.agent_login
            ),
        )

    def find_comments_by_body_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> list[InputComment]:
        """Find every Agent-authored MR note carrying ``marker`` in its body."""
        if input_type == "issue":
            return self._issues().find_comments_by_body_marker(
                number, input_type, marker
            )
        rendered = self.format_marker(marker)
        return [
            comment
            for comment in self.list_comments(number, input_type)
            if rendered in comment.body
            and authored_by_agent(
                comment, agent_id=self.agent_id, agent_login=self.agent_login
            )
        ]

    def delete_comment(
        self, number: int, input_type: InputType, comment_id: int
    ) -> None:
        """Delete one of the Worker's own MR notes (§6.2, #945).

        Addressed under the named MR iid, so it stays correct after a
        restart; an already-absent note is the successful no-op.
        """
        if input_type == "issue":
            self._issues().delete_comment(number, input_type, comment_id)
            return
        from coding_agent.inputs.gitlab_tracker import _write_error

        path = f"{self._mr_path(number)}/notes/{comment_id}"
        response = self._request("DELETE", path)
        if is_idempotent_missing(response.status_code):
            return
        if response.status_code not in (200, 202, 204):
            raise _write_error("DELETE", path, response)

    def post_comment(
        self,
        number: int,
        input_type: InputType,
        body: str,
        marker: AttemptMarker | None = None,
    ) -> InputComment:
        """Post a follow-up note."""
        return self.post_claim_comment(number, input_type, body, marker)

    def remove_label(self, number: int, input_type: InputType, label: str) -> None:
        """Remove one label from the merge request (§15.3, #945).

        Fresh-read first; an already-absent label is the successful
        no-op, and every unrelated label survives the delta write.
        """
        if input_type == "issue":
            self._issues().remove_label(number, input_type, label)
            return
        from coding_agent.inputs.gitlab_tracker import _label_names

        if label not in _label_names(self._read_mr_payload(number)):
            return
        self._put_mr_labels(number, {"remove_labels": label})

    def add_labels(
        self, number: int, input_type: InputType, labels: tuple[str, ...]
    ) -> None:
        """Add labels to the merge request (§15.3, #945). Empty is a no-op."""
        if input_type == "issue":
            self._issues().add_labels(number, input_type, labels)
            return
        if not labels:
            return
        self._put_mr_labels(number, {"add_labels": ",".join(labels)})

    def read_labeled_event(self, number: int, input_type: InputType, label: str) -> LabeledEvent | None:
        """The effective label addition on an issue or merge request (§5.1)."""
        return self._issues().read_labeled_event(number, input_type, label)

    def has_open_blocker(
        self,
        number: int,
        input_type: InputType,
        *,
        description_blockers: bool | None = None,
    ) -> bool:
        """Whether an issue or merge request has an open blocker (#943).

        For issues an explicit per-Workflow setting wins; where the
        caller omits it, the issue tracker's own ``description_blockers``
        default (this host's field, passed at construction) applies, and
        ``description_blockers`` is otherwise ignored for merge
        requests (native blockers only, as on GitHub).

        For merge requests this reads the blocking-dependencies
        endpoint (``GET .../merge_requests/{number}/blocks``, across
        all pages) and validates every entry on every page before
        answering: a non-mapping entry, a non-mapping
        ``blocking_merge_request``, or a missing/non-string ``state``
        raises. An entry counts as open when its blocker's ``state`` is
        not ``closed`` or ``merged``, and an entry without a
        ``blocking_merge_request`` (a blocker the user cannot access)
        counts as open. Any failed read raises and fails closed, with
        one exception (#965): where the merge request itself was read
        successfully on both sides of a page-1 404 whose JSON body is a
        mapping with ``error == "404 Not Found"`` — the shape an
        instance without the Enterprise-only endpoint gives for a
        nonexistent path — the instance does not offer the endpoint, so
        the merge request is treated as having no native blockers and a
        warning is logged once per Worker start. Absence is re-probed
        on every call (never cached): a later licence, 403, 5xx,
        timeout, malformed body, unrecognised 404 or a 404 for the
        merge request itself still fails closed exactly as before.
        """
        if input_type == "issue":
            return self._issues().has_open_blocker(
                number, input_type, description_blockers=description_blockers
            )
        _ = description_blockers
        path = f"/projects/{self.project_id}/merge_requests/{number}/blocks"
        self._read_mr_payload(number)
        query = urlencode({"per_page": _MR_PAGE_SIZE, "page": 1})
        first_response = self._get(f"{path}?{query}")
        if first_response.status_code == 404:
            if not _is_missing_blocks_endpoint_body(first_response):
                raise StepTrackerError(
                    f"GET {path} returned 404",
                    method="GET",
                    path=path,
                    status_code=404,
                    failure_class="gitlab",
                )
            self._read_mr_payload(number)
            self.mr_dependencies_warning_state.warn_missing_endpoint(path)
            return False
        entries = self._paged_list_entries(path, first_response=first_response)
        blocker_open = False
        for entry in entries:
            blocking = entry.get("blocking_merge_request")
            if blocking is None:
                # No blocking_merge_request attribute: the blocker is
                # inaccessible to this user and counts as open.
                blocker_open = True
                continue
            if not isinstance(blocking, dict):
                raise StepTrackerError(
                    f"GET {path} returned a non-mapping blocking_merge_request",
                    method="GET",
                    path=path,
                    status_code=200,
                    failure_class="gitlab",
                )
            state = blocking.get("state")
            if not isinstance(state, str):
                raise StepTrackerError(
                    f"GET {path} returned a blocker without a state",
                    method="GET",
                    path=path,
                    status_code=200,
                    failure_class="gitlab",
                )
            if state not in ("closed", "merged"):
                blocker_open = True
        return blocker_open

    # --- Gate and delivery reads ---
    def fetch_pull_request(self, number: int) -> InputPullRequest | None:
        """Fetch one merge request as a pull-request record."""
        try:
            tracked = self.fetch_input(number, "pull-request")
        except Exception:
            return None
        return InputPullRequest(
            number=tracked.number,
            url=f"{self.instance_url}/{self.project_path}/-/merge_requests/{tracked.number}",
            title=tracked.title,
            head_branch=tracked.head_branch or "",
            base_branch=tracked.base_branch or self.base_branch,
            body=tracked.body,
            state="opened" if tracked.is_open else "closed",
            author_login=tracked.author_login,
            author_id=tracked.author_id,
            draft=tracked.draft,
            head_sha=tracked.head_sha,
            merged=tracked.merged,
        )

    def find_pull_request(self, head_branch: str, marker: AttemptMarker) -> InputPullRequest | None:
        """Find our merge request by source branch and Attempt Marker (§14).

        Lists the pinned project's complete paginated merge-request list with
        ``scope=all``, ``state=all`` and the exact source branch, then returns
        the one match whose source and target project IDs are the pinned
        project, whose source branch is exact, whose numeric GitLab author ID
        is the Agent Identity and whose raw description carries the full
        Effect Intent marker. Open preferred: an open match returns
        ``already-open``; a closed or merged match recovers the original
        IID, URL and observed state (retargeting recorded by the caller,
        human closure reported as a reversal) so it is never re-created,
        even after its source ref moves or disappears. A failed page, a
        non-list body or multiple matches raises, preserving the unsettled
        intent.
        """
        from urllib.parse import quote as _quote

        rendered = self.format_marker(marker)
        page = 1
        open_matches: list[dict[str, Any]] = []
        closed_matches: list[dict[str, Any]] = []
        while True:
            encoded_branch = _quote(head_branch, safe="")
            path = (
                f"/projects/{self.project_id}/merge_requests?scope=all&state=all"
                f"&source_branch={encoded_branch}&per_page=100&page={page}"
            )
            try:
                response = self._get(path)
            except HostFailure:
                raise
            except Exception as exc:
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} failed: {exc!r}",
                    failure_class="gitlab",
                ) from exc
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned {response.status_code}",
                    failure_class="gitlab",
                )
            batch = response.json()
            if not isinstance(batch, list):
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned a non-list body",
                    failure_class="gitlab",
                )
            if not batch:
                break
            for entry in batch:
                if not isinstance(entry, dict):
                    raise StepTrackerError(
                        f"GET projects/{self.project_id}/merge_requests for branch "
                        f"{head_branch!r} returned a non-mapping entry",
                        failure_class="gitlab",
                    )
                if not self._is_own_merge_request(entry, head_branch, rendered):
                    continue
                if str(entry.get("state", "")) == "opened":
                    open_matches.append(entry)
                else:
                    closed_matches.append(entry)
            # A complete empty page ends pagination; a full page may hide a
            # later match, so only an empty list stops the scan.
            page += 1
            if len(batch) < 100:
                break
        if len(open_matches) > 1:
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} returned multiple matches",
                failure_class="gitlab",
            )
        if open_matches:
            matched = open_matches[0]
            iid = matched.get("iid")
            if not isinstance(iid, int):
                raise StepTrackerError("merge request carried no iid", failure_class="gitlab")
            return self._pull_request_from_raw(matched)
        if len(closed_matches) > 1:
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} returned multiple matches",
                failure_class="gitlab",
            )
        if not closed_matches:
            return None
        matched = closed_matches[0]
        iid = matched.get("iid")
        if not isinstance(iid, int):
            raise StepTrackerError("merge request carried no iid", failure_class="gitlab")
        return self._pull_request_from_raw(matched)

    def find_open_collision(
        self, head_branch: str, base_branch: str, marker: AttemptMarker
    ) -> InputPullRequest | None:
        """First open merge request on the branch pair that is not our receipt.

        A copied marker under another account (same marker, different author)
        and a missing or different marker under the pinned account (same
        author, no marker) are both foreign: neither is our Effect Intent
        receipt. The caller reports the foreign IID and URL through the
        operation error path and preserves the foreign merge request.
        """
        from urllib.parse import quote as _quote

        rendered = self.format_marker(marker)
        page = 1
        while True:
            encoded_branch = _quote(head_branch, safe="")
            path = (
                f"/projects/{self.project_id}/merge_requests?scope=all&state=all"
                f"&source_branch={encoded_branch}&per_page=100&page={page}"
            )
            try:
                response = self._get(path)
            except HostFailure:
                raise
            except Exception as exc:
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} failed: {exc!r}",
                    failure_class="gitlab",
                ) from exc
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned {response.status_code}",
                    failure_class="gitlab",
                )
            batch = response.json()
            if not isinstance(batch, list):
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned a non-list body",
                    failure_class="gitlab",
                )
            if not batch:
                break
            for entry in batch:
                if not isinstance(entry, dict):
                    raise StepTrackerError(
                        f"GET projects/{self.project_id}/merge_requests for branch "
                        f"{head_branch!r} returned a non-mapping entry",
                        failure_class="gitlab",
                    )
                if str(entry.get("state", "")) != "opened":
                    continue
                if entry.get("source_branch") != head_branch:
                    continue
                if entry.get("target_branch") != base_branch:
                    continue
                if entry.get("source_project_id") != self.project_id:
                    continue
                if entry.get("target_project_id") != self.project_id:
                    continue
                if self._is_own_merge_request(entry, head_branch, rendered):
                    continue
                return self._pull_request_from_raw(entry)
            page += 1
            if len(batch) < 100:
                break
        return None

    def find_open_on_branch_pair(
        self, head_branch: str, base_branch: str
    ) -> InputPullRequest | None:
        """First open merge request on the branch pair, any author or marker.

        The settlement lookup already proved our own receipt absent, so any
        open match here is foreign. Used as a marker-free precondition that
        stops publication with the foreign IID and URL while preserving it.
        """
        from urllib.parse import quote as _quote

        page = 1
        while True:
            encoded_branch = _quote(head_branch, safe="")
            path = (
                f"/projects/{self.project_id}/merge_requests?scope=all&state=all"
                f"&source_branch={encoded_branch}&per_page=100&page={page}"
            )
            try:
                response = self._get(path)
            except HostFailure:
                raise
            except Exception as exc:
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} failed: {exc!r}",
                    failure_class="gitlab",
                ) from exc
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned {response.status_code}",
                    failure_class="gitlab",
                )
            batch = response.json()
            if not isinstance(batch, list):
                raise StepTrackerError(
                    f"GET projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned a non-list body",
                    failure_class="gitlab",
                )
            if not batch:
                break
            for entry in batch:
                if not isinstance(entry, dict):
                    raise StepTrackerError(
                        f"GET projects/{self.project_id}/merge_requests for branch "
                        f"{head_branch!r} returned a non-mapping entry",
                        failure_class="gitlab",
                    )
                if str(entry.get("state", "")) != "opened":
                    continue
                if entry.get("source_branch") != head_branch:
                    continue
                if entry.get("target_branch") != base_branch:
                    continue
                if entry.get("source_project_id") != self.project_id:
                    continue
                if entry.get("target_project_id") != self.project_id:
                    continue
                return self._pull_request_from_raw(entry)
            page += 1
            if len(batch) < 100:
                break
        return None

    def _is_own_merge_request(
        self, mr: dict[str, Any], head_branch: str, rendered_marker: str
    ) -> bool:
        """Whether one listed merge request is our Effect Intent receipt."""
        if mr.get("source_branch") != head_branch:
            return False
        if mr.get("source_project_id") != self.project_id:
            return False
        if mr.get("target_project_id") != self.project_id:
            return False
        author = mr.get("author")
        author_id = author.get("id") if isinstance(author, dict) else None
        if not isinstance(author_id, int):
            return False
        if self.agent_id is not None and author_id != self.agent_id:
            return False
        description = mr.get("description")
        if not isinstance(description, str):
            return False
        return rendered_marker in description

    def _pull_request_from_raw(self, mr: dict[str, Any]) -> InputPullRequest:
        """Build a pull-request record from one raw merge-request mapping."""
        iid = mr.get("iid")
        if not isinstance(iid, int):
            raise StepTrackerError("merge request carried no iid", failure_class="gitlab")
        description = str(mr.get("description", ""))
        author = mr.get("author") if isinstance(mr.get("author"), dict) else {}
        raw_author_id = author.get("id") if isinstance(author, dict) else None
        state = str(mr.get("state", ""))
        return InputPullRequest(
            number=int(iid),
            url=f"{self.instance_url}/{self.project_path}/-/merge_requests/{iid}",
            title=str(mr.get("title", "")),
            head_branch=str(mr.get("source_branch", "") or ""),
            base_branch=str(mr.get("target_branch", "") or self.base_branch),
            body=description,
            state="opened" if state == "opened" else "closed",
            author_login=str(author.get("username", "")) if isinstance(author, dict) else "",
            author_id=raw_author_id if isinstance(raw_author_id, int) else None,
            marker_present="[attempt-marker" in description,
            draft=bool(mr.get("draft", False) or mr.get("work_in_progress", False)),
            head_sha=str(mr.get("sha", "") or "") or None,
            merged=state == "merged",
        )

    def find_delivery_pull_request(self, head_branch: str) -> InputPullRequest | None:
        """Find our open delivery merge request for ``head_branch`` (§10.9)."""
        for tracked in self.list_open_pull_requests():
            if tracked.head_branch == head_branch:
                return self.fetch_pull_request(tracked.number)
        return None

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
        """Open a merge request; the body already carries the tracker's reference."""
        try:
            response = self._request(
                "POST",
                f"/projects/{self.project_id}/merge_requests",
                json={
                    "source_branch": head_branch,
                    "target_branch": base_branch,
                    "title": ("Draft: " if draft else "") + title,
                    "description": body,
                },
            )
        except HostFailure:
            raise
        except Exception as exc:
            # A transport failure after possible dispatch never retries in place:
            # the intent stays unsettled for paginated recovery (§14.4).
            raise StepTrackerError(
                f"POST projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} failed: {exc!r}",
                failure_class="gitlab",
            ) from exc
        if response.status_code == 409:
            # The create raced an existing merge request: run receipt lookup
            # again. An own match recovers the original write with no second
            # merge request; an open collision on the intended branch pair is
            # foreign and preserved, reported with its IID and URL.
            try:
                own = self.find_pull_request(head_branch, marker)
            except Exception:
                raise StepTrackerError(
                    f"POST projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned 409",
                    failure_class="gitlab",
                )
            if own is not None:
                return own
            try:
                foreign = self.find_open_collision(head_branch, base_branch, marker)
            except Exception:
                raise StepTrackerError(
                    f"POST projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned 409",
                    failure_class="gitlab",
                )
            if foreign is not None:
                raise StepTrackerError(
                    f"POST projects/{self.project_id}/merge_requests for branch "
                    f"{head_branch!r} returned 409: an open merge request "
                    f"!{foreign.number} ({foreign.url}) already exists for "
                    f"{head_branch!r} -> {base_branch!r}; the foreign merge "
                    "request is preserved",
                    failure_class="gitlab",
                )
            raise StepTrackerError(
                f"POST projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} returned 409",
                failure_class="gitlab",
            )
        if response.status_code not in (200, 201):
            raise StepTrackerError(
                f"POST projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} returned {response.status_code}",
                failure_class="gitlab",
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"POST projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} returned a non-mapping body",
                failure_class="gitlab",
            )
        iid = payload.get("iid")
        if not isinstance(iid, int):
            raise StepTrackerError(
                f"POST projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} carried no iid",
                failure_class="gitlab",
            )
        fetched = self.fetch_pull_request(iid)
        if fetched is None:
            raise StepTrackerError(
                f"POST projects/{self.project_id}/merge_requests for branch "
                f"{head_branch!r} returned an unreadable merge request",
                failure_class="gitlab",
            )
        return fetched

    def publish_review(self, number: int, body: str, *, require_fresh_head: bool = True) -> None:
        """Publish a review as a merge-request discussion."""
        _ = require_fresh_head
        response = self._request(
            "POST",
            f"/projects/{self.project_id}/merge_requests/{number}/discussions",
            json={"body": body},
        )
        if response.status_code not in (200, 201):
            raise StepTrackerError(f"POST merge_requests/{number}/discussions returned {response.status_code}", failure_class="gitlab")

    def list_reviews(self, number: int) -> list[InputReview]:
        """List merge-request discussions as reviews."""
        response = self._get(
            f"/projects/{self.project_id}/merge_requests/{number}/discussions?per_page=100"
        )
        if response.status_code != 200:
            raise StepTrackerError(f"GET merge_requests/{number}/discussions returned {response.status_code}", failure_class="gitlab")
        return []

    def find_review_by_marker(self, number: int, marker: AttemptMarker) -> InputReview | None:
        """Find a discussion carrying the Attempt Marker."""
        _ = number, marker
        return None

    def _auto_merge_step_error(
        self,
        message: str,
        *,
        status_code: int | None = None,
        transient: bool = False,
        ambiguous_write: bool = False,
    ) -> StepTrackerError:
        return StepTrackerError(
            message,
            transient=transient,
            method="GET",
            path=f"projects/{self.project_id}",
            status_code=status_code,
            failure_class="gitlab",
            ambiguous_write=ambiguous_write,
        )

    def _read_merge_request_raw(self, number: int) -> dict[str, Any]:
        """One merge-request read; any failure or malformed body is ``error``."""
        path = f"/projects/{self.project_id}/merge_requests/{number}"
        try:
            response = self._get(path)
        except CredentialFailure:
            raise
        except HostFailure as exc:
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests/{number} returned {exc.status_code}",
                transient=exc.transient or 500 <= exc.status_code <= 599,
                method="GET", path=path, status_code=exc.status_code,
                failure_class="gitlab",
            ) from exc
        except Exception as exc:
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests/{number} failed: {exc!r}",
                failure_class="gitlab",
            ) from exc
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests/{number} returned {response.status_code}",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        try:
            body = response.json()
        except Exception as exc:
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests/{number} returned a malformed body",
                failure_class="gitlab",
            ) from exc
        if not isinstance(body, dict):
            raise StepTrackerError(
                f"GET projects/{self.project_id}/merge_requests/{number} returned a non-mapping body",
                failure_class="gitlab",
            )
        return body

    def _parse_auto_merge_body(
        self, number: int, body: dict[str, Any]
    ) -> AutoMergeState | None:
        """Validate the documented auto-merge fields of one MR body (§10.9)."""
        state = body.get("state")
        if not isinstance(state, str) or state not in (
            "opened", "open", "closed", "locked", "merged",
        ):
            raise self._auto_merge_step_error(
                f"merge request #{number} carried a malformed state {state!r}"
            )
        mwps = body.get("merge_when_pipeline_succeeds")
        if type(mwps) is not bool:
            raise self._auto_merge_step_error(
                f"merge request #{number} carried a malformed "
                f"merge_when_pipeline_succeeds {mwps!r}"
            )
        if state == "merged":
            return AutoMergeState(enabled=False, merge_method=None, merged=True)
        if mwps:
            squash = body.get("squash")
            if type(squash) is not bool:
                raise self._auto_merge_step_error(
                    f"merge request #{number} carried a malformed squash {squash!r}"
                )
            return AutoMergeState(
                enabled=True, merge_method="squash" if squash else "merge"
            )
        return None

    def fetch_auto_merge(self, number: int) -> AutoMergeState | None:
        """Read native auto-merge state from the documented MR fields (§10.9).

        ``state: merged`` reports merged; ``merge_when_pipeline_succeeds``
        reports enabled with the method from ``squash``; otherwise ``None``.
        Any failed read (404 included: GitLab hides unseen resources) and
        any malformed field is an error, never ``None``.
        """
        body = self._read_merge_request_raw(number)
        return self._parse_auto_merge_body(number, body)

    def _merge_request_head_sha(self, number: int, body: dict[str, Any]) -> str:
        sha = body.get("sha")
        if isinstance(sha, str) and sha:
            return sha
        diff_refs = body.get("diff_refs")
        if isinstance(diff_refs, dict):
            diff_sha = diff_refs.get("head_sha")
            if isinstance(diff_sha, str) and diff_sha:
                return diff_sha
        raise self._auto_merge_step_error(
            f"merge request #{number} carried no head sha"
        )

    def _auto_merge_401(self, number: int) -> None:
        """Raise the §14.4 outcome for a 401 from the merge PUT (§10.9)."""
        merge_path = f"/projects/{self.project_id}/merge_requests/{number}/merge"
        try:
            get = getattr(self.client, "get", None)
            if callable(get):
                probe: Any = get("/user")
            else:
                probe = self.client.request("GET", "/user")
        except CredentialFailure:
            raise
        except Exception as exc:
            raise StepTrackerError(
                f"PUT merge_requests/{number}/merge returned 401 and the "
                "identity probe was inconclusive",
                method="PUT", path=merge_path, status_code=401,
                failure_class="gitlab",
            ) from exc
        status = getattr(probe, "status_code", None)
        if status == 401:
            raise CredentialFailure("GET", "/user", 401)
        if isinstance(status, int) and 200 <= status < 300:
            raise AutoMergeUnavailable(
                f"PUT merge_requests/{number}/merge returned 401: this "
                "merge request or account cannot use auto-merge"
            )
        raise StepTrackerError(
            f"PUT merge_requests/{number}/merge returned 401 and the "
            "identity probe was inconclusive",
            method="PUT", path=merge_path, status_code=401,
            failure_class="gitlab",
        )

    def _read_project_auto_merge_settings(self) -> tuple[bool, str]:
        path = f"/projects/{self.project_id}"
        try:
            response = self._get(path)
        except CredentialFailure:
            raise
        except HostFailure as exc:
            raise StepTrackerError(
                f"GET projects/{self.project_id} returned {exc.status_code}",
                transient=exc.transient or 500 <= exc.status_code <= 599,
                method="GET", path=path, status_code=exc.status_code,
                failure_class="gitlab",
            ) from exc
        except Exception as exc:
            raise StepTrackerError(
                f"GET projects/{self.project_id} failed: {exc!r}",
                failure_class="gitlab",
            ) from exc
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET projects/{self.project_id} returned {response.status_code}",
                method="GET", path=path, status_code=response.status_code,
                failure_class="gitlab",
            )
        try:
            body = response.json()
        except Exception as exc:
            raise StepTrackerError(
                f"GET projects/{self.project_id} returned a malformed body",
                failure_class="gitlab",
            ) from exc
        if not isinstance(body, dict):
            raise StepTrackerError(
                f"GET projects/{self.project_id} returned a non-mapping body",
                failure_class="gitlab",
            )
        setting = body.get("only_allow_merge_if_pipeline_succeeds")
        if type(setting) is not bool:
            raise self._auto_merge_step_error(
                "project carried a non-boolean "
                f"only_allow_merge_if_pipeline_succeeds {setting!r}"
            )
        option = body.get("squash_option")
        if not isinstance(option, str) or option not in (
            "never", "always", "default_on", "default_off",
        ):
            raise self._auto_merge_step_error(
                f"project carried an unknown squash_option {option!r}"
            )
        return setting, option

    def auto_merge_disabled_by_other(self, number: int) -> bool:
        """Whether a system note by a non-Agent author may be a reversal (§10.9).

        Reads and validates every notes page. Any ``system`` note whose
        author is not the Agent counts (false positives accepted); an
        unattributable system note or an incomplete/malformed read is an
        error, never ``False``.
        """
        reversal = False
        page = 1
        pages_read = 0
        while True:
            if pages_read >= _MAX_CI_PAGES:
                raise self._auto_merge_step_error(
                    f"GET merge_requests/{number}/notes exceeded {_MAX_CI_PAGES} pages"
                )
            path = (
                f"/projects/{self.project_id}/merge_requests/{number}/notes"
                f"?per_page=100&page={page}"
            )
            try:
                response = self._get(path)
            except CredentialFailure:
                raise
            except HostFailure as exc:
                raise StepTrackerError(
                    f"GET merge_requests/{number}/notes returned {exc.status_code}",
                    transient=exc.transient or 500 <= exc.status_code <= 599,
                    method="GET", path=path, status_code=exc.status_code,
                    failure_class="gitlab",
                ) from exc
            except Exception as exc:
                raise StepTrackerError(
                    f"GET merge_requests/{number}/notes failed: {exc!r}",
                    failure_class="gitlab",
                ) from exc
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET merge_requests/{number}/notes returned {response.status_code}",
                    method="GET", path=path, status_code=response.status_code,
                    failure_class="gitlab",
                )
            try:
                body = response.json()
            except Exception as exc:
                raise StepTrackerError(
                    f"GET merge_requests/{number}/notes returned a malformed body",
                    failure_class="gitlab",
                ) from exc
            if not isinstance(body, list):
                raise StepTrackerError(
                    f"GET merge_requests/{number}/notes returned a non-list body",
                    failure_class="gitlab",
                )
            for entry in body:
                if not isinstance(entry, dict):
                    raise self._auto_merge_step_error(
                        f"GET merge_requests/{number}/notes returned a non-mapping entry"
                    )
                system = entry.get("system")
                if type(system) is not bool:
                    raise self._auto_merge_step_error(
                        f"GET merge_requests/{number}/notes returned a note "
                        f"with a malformed system flag {system!r}"
                    )
                if not system:
                    continue
                author = entry.get("author")
                if not isinstance(author, dict):
                    raise self._auto_merge_step_error(
                        f"GET merge_requests/{number}/notes returned an "
                        "unattributable system note"
                    )
                author_id = author.get("id")
                username = author.get("username")
                if type(author_id) is int and type(self.agent_id) is int:
                    is_agent = author_id == self.agent_id
                elif isinstance(username, str) and username:
                    is_agent = username == self.agent_login
                else:
                    raise self._auto_merge_step_error(
                        f"GET merge_requests/{number}/notes returned an "
                        "unattributable system note"
                    )
                if not is_agent:
                    reversal = True
            pages_read += 1
            headers = getattr(response, "headers", None) or {}
            next_page = headers.get("X-Next-Page") if hasattr(headers, "get") else None
            if next_page is not None:
                text = str(next_page).strip()
                if not text:
                    break
                try:
                    page = int(text)
                except ValueError as exc:
                    raise self._auto_merge_step_error(
                        f"GET merge_requests/{number}/notes returned a "
                        f"malformed X-Next-Page {next_page!r}"
                    ) from exc
                continue
            if len(body) < 100:
                break
            page += 1
        return reversal

    def _confirmed_auto_merge(
        self, number: int, response: Any, merge_method: str
    ) -> AutoMergeState | None:
        """The state a 2xx merge response itself confirms, if any (§10.9).

        A boolean ``squash`` that contradicts the requested method proves
        the write landed with the other method: that is an ambiguous write
        (§14.2), never a success for the requested method (#1017). A
        missing or non-boolean ``squash`` confirms nothing (``None``) and
        the caller falls back to a method-aware re-read.
        """
        try:
            body = response.json()
        except Exception:
            return None
        if not isinstance(body, dict):
            return None
        response_squash = body.get("squash")
        if type(response_squash) is not bool:
            return None
        if response_squash != (merge_method == "squash"):
            status = getattr(response, "status_code", None)
            raise StepTrackerError(
                f"PUT merge_requests/{number}/merge returned "
                f"squash={response_squash} for requested method "
                f"{merge_method!r}: the write may have landed with the "
                "other method",
                method="PUT",
                path=f"/projects/{self.project_id}/merge_requests/{number}/merge",
                status_code=status if isinstance(status, int) else None,
                failure_class="gitlab",
                ambiguous_write=True,
            )
        if body.get("state") == "merged":
            return AutoMergeState(enabled=False, merge_method=None, merged=True)
        if body.get("merge_when_pipeline_succeeds") is True:
            return AutoMergeState(enabled=True, merge_method=merge_method)
        return None

    def enable_auto_merge(
        self, number: int, merge_method: str, *, sha: str | None = None
    ) -> AutoMergeState:
        """Turn on auto-merge on the merge request, safely (§10.9, #998).

        The full pre-write sequence repeats before every PUT: read state
        (already landed settles with no write), validate method and
        ``sha``, probe for a human cancellation in the notes, read the
        project settings, re-read the merge request at the pinned ``sha``
        with a pipeline of that exact head that exists and has not
        finished, then PUT
        ``{"auto_merge": true, "sha": ..., "squash": ...}``.
        """
        # 1. Already merged or enabled settles before any refusal below.
        first = self._parse_auto_merge_body(
            number, self._read_merge_request_raw(number)
        )
        if first is not None and (first.enabled or first.merged):
            return replace(first, already_enabled=True)
        # 2. Validate the method and the pinned sha.
        if merge_method == "rebase":
            raise AutoMergeUnavailable(
                "GitLab has no per-merge-request rebase choice: "
                "method 'rebase' cannot be honoured"
            )
        if merge_method not in ("merge", "squash"):
            raise AutoMergeUnavailable(
                f"unknown merge method {merge_method!r} (supported: merge, squash)"
            )
        if not isinstance(sha, str) or not sha.strip():
            raise StepTrackerError(
                f"enable_auto_merge for merge request #{number} requires "
                "the sha of the validated, pushed revision",
                failure_class="gitlab",
            )
        # 3. A human cancellation is never turned on again.
        if self.auto_merge_disabled_by_other(number):
            raise AutoMergeUnavailable(
                f"auto-merge on merge request #{number} was disabled by "
                "someone else: a reversal is never re-created"
            )
        # 4. Project settings.
        requires_pipeline, squash_option = self._read_project_auto_merge_settings()
        if not requires_pipeline:
            raise AutoMergeUnavailable(
                "the project does not require pipeline success "
                "(only_allow_merge_if_pipeline_succeeds is false): "
                "auto_merge could merge immediately"
            )
        squash = merge_method == "squash"
        if squash_option == "never" and squash:
            raise AutoMergeUnavailable(
                "the project squash_option is 'never' and cannot honour "
                "method 'squash'"
            )
        if squash_option == "always" and not squash:
            raise AutoMergeUnavailable(
                "the project squash_option is 'always' and cannot honour "
                "method 'merge'"
            )
        # 5. Re-read: open, at the pinned sha, with a qualifying pipeline.
        second_body = self._read_merge_request_raw(number)
        second = self._parse_auto_merge_body(number, second_body)
        if second is not None and (second.enabled or second.merged):
            return replace(second, already_enabled=True)
        raw_state = second_body.get("state")
        if raw_state not in ("opened", "open"):
            raise AutoMergeUnavailable(
                f"merge request #{number} is {raw_state!r}, not open"
            )
        head_sha = self._merge_request_head_sha(number, second_body)
        if head_sha != sha:
            raise AutoMergeUnavailable(
                f"merge request #{number} head {head_sha!r} is not the "
                f"validated, pushed revision {sha!r}"
            )
        pipeline = second_body.get("head_pipeline")
        if pipeline is None:
            pipeline = second_body.get("pipeline")
        if pipeline is None:
            raise AutoMergeUnavailable(
                f"merge request #{number} has no pipeline for head {sha!r}: "
                "auto_merge is sent only while a pipeline of that exact "
                "head exists and has not finished"
            )
        if not isinstance(pipeline, dict):
            raise self._auto_merge_step_error(
                f"merge request #{number} carried a malformed pipeline"
            )
        pipeline_status = pipeline.get("status")
        if not isinstance(pipeline_status, str) or pipeline_status not in _GITLAB_JOB_STATUSES:
            raise self._auto_merge_step_error(
                f"merge request #{number} carried a malformed pipeline "
                f"status {pipeline_status!r}"
            )
        pipeline_sha = pipeline.get("sha")
        if not isinstance(pipeline_sha, str) or not pipeline_sha:
            raise self._auto_merge_step_error(
                f"merge request #{number} carried a malformed pipeline sha"
            )
        if pipeline_sha != sha:
            raise AutoMergeUnavailable(
                f"the pipeline of merge request #{number} is for head "
                f"{pipeline_sha!r}, not the validated revision {sha!r}"
            )
        if pipeline_status not in _GITLAB_AUTO_MERGE_QUALIFYING_PIPELINE_STATUSES:
            qualifying = ", ".join(
                sorted(_GITLAB_AUTO_MERGE_QUALIFYING_PIPELINE_STATUSES)
            )
            raise AutoMergeUnavailable(
                f"the pipeline of merge request #{number} for head {sha!r} "
                f"is {pipeline_status!r}, not a qualifying state "
                f"({qualifying}): auto_merge is sent only while "
                "the pipeline exists and has not finished"
            )
        # 5b. GitLab's merge endpoint ignores ``squash: false`` (#1017), so
        # a merge request that already has squash enabled would merge
        # squashed despite ``method: merge``. Refuse before any write
        # rather than pre-clear with a second write (ADR 0028).
        if merge_method == "merge":
            mr_squash = second_body.get("squash")
            if type(mr_squash) is not bool:
                raise self._auto_merge_step_error(
                    f"merge request #{number} carried a malformed squash {mr_squash!r}"
                )
            if mr_squash:
                raise AutoMergeUnavailable(
                    f"merge request #{number} has squash enabled: method "
                    "'merge' cannot be honoured because GitLab's merge "
                    "endpoint ignores 'squash: false'"
                )
        # 6. PUT, with the documented status mapping (§14.4 classification
        # already handled 401/403/429 inside the transport).
        path = f"/projects/{self.project_id}/merge_requests/{number}/merge"
        try:
            response = self._request(
                "PUT",
                path,
                json={"auto_merge": True, "sha": sha, "squash": squash},
            )
        except CredentialFailure:
            raise
        except PermissionRefusal as exc:
            raise AutoMergeUnavailable(
                f"PUT merge_requests/{number}/merge returned 403: this "
                "merge request or account cannot use auto-merge"
            ) from exc
        except RateLimitExhausted:
            raise
        except HostFailure as exc:
            if exc.status_code == 401:
                self._auto_merge_401(number)
            if 500 <= exc.status_code <= 599:
                raise StepTrackerError(
                    f"PUT merge_requests/{number}/merge returned {exc.status_code}",
                    transient=True, method="PUT", path=path,
                    status_code=exc.status_code, failure_class="gitlab",
                    ambiguous_write=True,
                ) from exc
            raise StepTrackerError(
                f"PUT merge_requests/{number}/merge returned {exc.status_code}",
                method="PUT", path=path, status_code=exc.status_code,
                failure_class="gitlab",
            ) from exc
        except (
            requests.ConnectionError, requests.Timeout,
            ConnectionError, TimeoutError,
        ) as exc:
            raise StepTrackerError(
                f"PUT merge_requests/{number}/merge failed: {exc!r}",
                transient=True, method="PUT", path=path, status_code=0,
                failure_class="gitlab", ambiguous_write=True,
            ) from exc
        status = response.status_code
        if 200 <= status < 300:
            confirmed = self._confirmed_auto_merge(number, response, merge_method)
            if confirmed is not None:
                return confirmed
            try:
                raw = self._read_merge_request_raw(number)
            except CredentialFailure:
                raise
            except Exception as exc:
                raise StepTrackerError(
                    f"PUT merge_requests/{number}/merge returned {status} "
                    "without confirming auto-merge and the re-read failed",
                    method="PUT", path=path, status_code=status,
                    failure_class="gitlab", ambiguous_write=True,
                ) from exc
            # Method-aware confirmation (#1017): the parsed state discards
            # ``squash`` for merged merge requests, so only the raw body
            # can prove the requested method — and the raw body must still
            # validate (state / merge_when_pipeline_succeeds), or the
            # re-read confirms nothing.
            reread_squash = raw.get("squash")
            if type(reread_squash) is bool and reread_squash == squash:
                try:
                    parsed = self._parse_auto_merge_body(number, raw)
                except Exception:
                    parsed = None
                if parsed is not None and (parsed.enabled or parsed.merged):
                    return parsed
            raise StepTrackerError(
                f"PUT merge_requests/{number}/merge returned {status} "
                "without confirming auto-merge",
                method="PUT", path=path, status_code=status,
                failure_class="gitlab", ambiguous_write=True,
            )
        if status in (405, 422, 409):
            raise AutoMergeUnavailable(
                f"PUT merge_requests/{number}/merge returned {status}: "
                "this merge request or account cannot use auto-merge"
                + (" (the head moved)" if status == 409 else "")
            )
        if status == 401:
            self._auto_merge_401(number)
        if status == 403:
            headers = getattr(response, "headers", None) or {}
            classification = classify_gitlab_failure(
                status, headers if hasattr(headers, "items") else {}
            )
            if classification in ("primary-rate-limit", "secondary-rate-limit"):
                raise RateLimitExhausted(
                    "PUT", path, status, attempts=1, waited_seconds=0.0,
                    failure_class="gitlab",
                )
            raise AutoMergeUnavailable(
                f"PUT merge_requests/{number}/merge returned 403: this "
                "merge request or account cannot use auto-merge"
            )
        if status == 429:
            raise RateLimitExhausted(
                "PUT", path, status, attempts=1, waited_seconds=0.0,
                failure_class="gitlab",
            )
        if 500 <= status <= 599:
            raise StepTrackerError(
                f"PUT merge_requests/{number}/merge returned {status}",
                transient=True, method="PUT", path=path, status_code=status,
                failure_class="gitlab", ambiguous_write=True,
            )
        raise StepTrackerError(
            f"PUT merge_requests/{number}/merge returned {status}",
            method="PUT", path=path, status_code=status,
            failure_class="gitlab",
        )

    def _ci_get_pages(
        self, path: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Read every page of one GitLab CI list, fail-closed (ADR 0050).

        Follows ``X-Next-Page`` when the header is present, else the
        full-page rule. More than ``_MAX_CI_PAGES`` pages, a non-200
        status, a non-JSON or non-list body, or a non-object entry
        raises: a partial read must never read as ``none`` or ``green``.
        """
        entries: list[dict[str, Any]] = []
        page = 1
        pages_read = 0
        while True:
            if pages_read >= _MAX_CI_PAGES:
                raise StepTrackerError(
                    f"GET {path} exceeded {_MAX_CI_PAGES} pages",
                    method="GET",
                    path=path,
                    failure_class="gitlab",
                )
            response = self._get(path, params={**params, "page": page})
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET {path} returned {response.status_code}",
                    method="GET",
                    path=path,
                    status_code=response.status_code,
                    failure_class="gitlab",
                )
            try:
                body = response.json()
            except ValueError as exc:
                raise _ci_malformed(f"body from {path}") from exc
            if not isinstance(body, list) or not all(
                isinstance(entry, dict) for entry in body
            ):
                raise _ci_malformed(f"body from {path}")
            entries.extend(body)
            pages_read += 1
            next_page = response.headers.get("X-Next-Page")
            if next_page is not None:
                if not next_page.strip():
                    break
                try:
                    page = int(next_page)
                except ValueError as exc:
                    raise _ci_malformed(f"X-Next-Page header from {path}") from exc
                continue
            if len(body) < _CI_PAGE_SIZE:
                break
            page += 1
        return entries

    def _ci_inventory(
        self, head_sha: str
    ) -> tuple[
        list[dict[str, Any]],
        dict[int, list[dict[str, Any]]],
        dict[int, str],
        dict[str, Any] | None,
    ]:
        """The fresh pipeline/job inventory for the exact head (ADR 0050).

        Main pipelines plus same-project child pipelines (identity
        suppression only) for ``head_sha`` exactly, with every job
        attempt of each and every bridge from ``/bridges`` (GitLab does
        not serve bridges through ``/jobs``). Pipelines for any other
        SHA — older, or the synthetic merged-result SHA — are excluded
        and never fetched. Cross-project downstream pipelines are
        never traversed.

        The fourth element is the highest-id main pipeline with zero
        jobs and zero bridges, whose own ``status`` is validated (every
        such pipeline's is), or ``None``: it becomes the synthetic
        ``gitlab/pipeline`` commit status when reported.
        """
        base = f"/projects/{self.project_id}"
        pipeline_params: dict[str, Any] = {
            "sha": head_sha,
            "order_by": "id",
            "sort": "asc",
            "per_page": _CI_PAGE_SIZE,
        }
        main_raw = self._ci_get_pages(f"{base}/pipelines", pipeline_params)
        child_raw = self._ci_get_pages(
            f"{base}/pipelines",
            {**pipeline_params, "source": "parent_pipeline"},
        )

        def on_head(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
            selected: list[dict[str, Any]] = []
            for entry in raw:
                _, sha = _ci_pipeline_id_and_sha(entry)
                if sha == head_sha:
                    selected.append(entry)
            return selected

        main_pipelines = on_head(main_raw)
        seen_ids = {int(entry["id"]) for entry in main_pipelines}
        child_pipelines = [
            entry
            for entry in on_head(child_raw)
            if int(entry["id"]) not in seen_ids
        ]
        jobs_by_pipeline: dict[int, list[dict[str, Any]]] = {}
        identity: dict[int, str] = {}
        for entry in [*main_pipelines, *child_pipelines]:
            pipeline_id = int(entry["id"])
            raw_jobs = self._ci_get_pages(
                f"{base}/pipelines/{pipeline_id}/jobs",
                {"include_retried": "true", "per_page": _CI_PAGE_SIZE},
            )
            jobs = [_validate_ci_job(job, pipeline_id) for job in raw_jobs]
            raw_bridges = self._ci_get_pages(
                f"{base}/pipelines/{pipeline_id}/bridges",
                {"per_page": _CI_PAGE_SIZE},
            )
            bridges = [_validate_ci_job(bridge, pipeline_id) for bridge in raw_bridges]
            for item in [*jobs, *bridges]:
                identity[int(item["id"])] = str(item["name"])
            # A downstream-carrying entry in the jobs response is a bridge
            # served through the wrong endpoint; real bridges are read
            # from /bridges above and merge with jobs for main pipelines.
            counted_jobs = [job for job in jobs if not job.get("downstream_pipeline")]
            if pipeline_id in seen_ids:
                jobs_by_pipeline[pipeline_id] = [*counted_jobs, *bridges]
            else:
                jobs_by_pipeline[pipeline_id] = counted_jobs
        synthetic_pipeline: dict[str, Any] | None = None
        for entry in main_pipelines:
            pipeline_id = int(entry["id"])
            if jobs_by_pipeline.get(pipeline_id):
                continue
            pipeline_status = entry.get("status")
            if (
                not isinstance(pipeline_status, str)
                or pipeline_status not in _GITLAB_JOB_STATUSES
            ):
                raise _ci_malformed(
                    "pipeline entry (missing or unknown status for a jobless pipeline)"
                )
            if synthetic_pipeline is None or pipeline_id > int(
                synthetic_pipeline["id"]
            ):
                synthetic_pipeline = entry
        return main_pipelines, jobs_by_pipeline, identity, synthetic_pipeline

    def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
        """List main-pipeline jobs for the exact head SHA (ADR 0050).

        Latest attempt per ``(pipeline, name)``, then latest pipeline per
        job name across pipelines; bridges (read from ``/bridges``)
        count as ordinary jobs merged with jobs and child pipelines
        never count.
        """
        main_pipelines, jobs_by_pipeline, _identity, _synthetic = self._ci_inventory(
            head_sha
        )
        latest_by_name: dict[str, tuple[int, dict[str, Any]]] = {}
        for entry in main_pipelines:
            pipeline_id = int(entry["id"])
            latest_attempt: dict[str, dict[str, Any]] = {}
            for job in jobs_by_pipeline.get(pipeline_id, []):
                name = str(job["name"])
                current = latest_attempt.get(name)
                if current is None or int(job["id"]) > int(current["id"]):
                    latest_attempt[name] = job
            for name, job in latest_attempt.items():
                winner = latest_by_name.get(name)
                if winner is None or pipeline_id > winner[0]:
                    latest_by_name[name] = (pipeline_id, job)
        return [
            _gitlab_job_to_port(job, head_sha=head_sha, pipeline_id=pipeline_id)
            for name, (pipeline_id, job) in sorted(latest_by_name.items())
        ]

    def list_ci_commit_statuses(self, head_sha: str) -> list[CiCommitStatus]:
        """List external commit statuses for the exact head SHA (ADR 0050).

        A status row that is a pipeline job or bridge (exact id+name in
        the inventory, child pipelines included) is suppressed; the
        same id under a different name is malformed. Same-name distinct
        external statuses always count, deduped by name with the
        highest id. A jobless main pipeline's synthetic
        ``gitlab/pipeline`` status is appended after them, never
        deduped against a real external status of that name.
        """
        _main, _jobs, identity, synthetic_pipeline = self._ci_inventory(head_sha)
        path = (
            f"/projects/{self.project_id}/repository/commits/"
            f"{quote(head_sha, safe='')}/statuses"
        )
        raw = self._ci_get_pages(
            path,
            {
                "all": "true",
                "order_by": "id",
                "sort": "asc",
                "per_page": _CI_PAGE_SIZE,
            },
        )
        latest_by_name: dict[str, dict[str, Any]] = {}
        for entry in raw:
            status_id = entry.get("id")
            name = entry.get("name")
            raw_status = entry.get("status")
            allow_failure = entry.get("allow_failure")
            sha = entry.get("sha")
            if (
                type(status_id) is not int
                or not isinstance(name, str)
                or not name
                or not isinstance(raw_status, str)
                or raw_status not in _GITLAB_COMMIT_STATUS_STATES
                or type(allow_failure) is not bool
                or not isinstance(sha, str)
            ):
                raise _ci_malformed(
                    "commit status entry (bad id, name, status, allow_failure or sha)"
                )
            if sha != head_sha:
                continue
            inventory_name = identity.get(status_id)
            if inventory_name is not None:
                if inventory_name == name:
                    continue
                raise _ci_malformed(
                    "commit status entry (job id under a different name)"
                )
            current = latest_by_name.get(name)
            if current is None or status_id > int(current["id"]):
                latest_by_name[name] = entry
        statuses: list[CiCommitStatus] = []
        for name in sorted(latest_by_name):
            entry = latest_by_name[name]
            raw_status = str(entry["status"])
            allow_failure = bool(entry["allow_failure"])
            description = entry.get("description")
            target_url = entry.get("target_url")
            statuses.append(
                CiCommitStatus(
                    context=name,
                    state=_gitlab_commit_status_state(raw_status, allow_failure),
                    description=description if isinstance(description, str) else None,
                    target_url=target_url if isinstance(target_url, str) else "",
                    head_sha=head_sha,
                    status_id=int(entry["id"]),
                    raw_status=raw_status,
                    allow_failure=allow_failure,
                )
            )
        if synthetic_pipeline is not None:
            synthetic_status = str(synthetic_pipeline["status"])
            synthetic_url = synthetic_pipeline.get("web_url")
            statuses.append(
                CiCommitStatus(
                    context="gitlab/pipeline",
                    state=_gitlab_pipeline_status_state(synthetic_status),
                    description=f"pipeline {int(synthetic_pipeline['id'])}",
                    target_url=synthetic_url if isinstance(synthetic_url, str) else "",
                    head_sha=head_sha,
                    status_id=None,
                    raw_status=synthetic_status,
                    allow_failure=None,
                )
            )
        return statuses

    def fetch_base_conflict(self, number: int) -> BaseConflictState:
        """Whether the merge request conflicts on its base.

        One non-waiting read of the single merge request. Only an exact
        ``detailed_merge_status`` of ``mergeable`` is clean. An exact
        ``conflict`` is dirty only when ``has_conflicts`` is exactly
        ``True``: GitLab can report ``conflict`` while its conflict
        check is still unfinished (the detailed status names the first
        check that has not succeeded), so ``conflict`` with
        ``has_conflicts`` false, absent, null or non-boolean is
        ``unknown``, never ``clear`` or ``conflicting``. That is an
        explicit exception to the malformed-data rule for this field
        only, because it was previously ignored and is often absent;
        every other syntactically valid status (unfinished
        ``checking``/``unchecked``, policy blockers, future enums) is
        likewise ``unknown`` regardless of ``has_conflicts``. The
        legacy ``merge_status`` (deprecated in favour of
        ``detailed_merge_status`` in GitLab 15.6, with no fallback for
        older instances) is never read, and the endpoint cannot supply
        the current target tip, so ``base_sha`` is ``None``
        (``diff_refs`` carries only a merge base / start SHA).
        Malformed status or SHA data still fails closed.
        """
        path = f"/projects/{self.project_id}/merge_requests/{number}"
        response = self._get(path)
        if response.status_code != 200:
            raise StepTrackerError(f"GET merge_requests/{number} returned {response.status_code}", failure_class="gitlab")
        try:
            body = response.json()
        except ValueError as exc:
            raise StepTrackerError(
                f"GET {path} returned a malformed body",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            ) from exc
        if not isinstance(body, dict):
            raise StepTrackerError(
                f"GET merge_requests/{number} returned a non-mapping body",
                failure_class="gitlab",
            )
        status = body.get("detailed_merge_status")
        if not isinstance(status, str) or _DETAILED_MERGE_STATUS_RE.fullmatch(status) is None:
            raise StepTrackerError(
                f"GET merge_requests/{number} carried no valid detailed_merge_status",
                failure_class="gitlab",
            )
        head_sha = body.get("sha")
        if not isinstance(head_sha, str) or _SHA_RE.fullmatch(head_sha) is None:
            raise StepTrackerError(
                f"GET merge_requests/{number} carried no valid sha",
                failure_class="gitlab",
            )
        diff_refs = body.get("diff_refs")
        if diff_refs is not None:
            if not isinstance(diff_refs, dict):
                raise StepTrackerError(
                    f"GET merge_requests/{number} carried a malformed diff_refs",
                    failure_class="gitlab",
                )
            for field_name in ("base_sha", "head_sha", "start_sha"):
                value = diff_refs.get(field_name)
                if value is None or value == "":
                    continue
                if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
                    raise StepTrackerError(
                        f"GET merge_requests/{number} carried a malformed diff_refs",
                        failure_class="gitlab",
                    )
            diff_head = diff_refs.get("head_sha")
            if (
                isinstance(diff_head, str)
                and diff_head
                and diff_head.lower() != head_sha.lower()
            ):
                raise StepTrackerError(
                    f"GET merge_requests/{number} carried a contradictory diff_refs head_sha",
                    failure_class="gitlab",
                )
        if status == "mergeable":
            return BaseConflictState(
                mergeable=True, mergeable_state="clean", head_sha=head_sha, base_sha=None
            )
        if status == "conflict" and body.get("has_conflicts") is True:
            return BaseConflictState(
                mergeable=False, mergeable_state="dirty", head_sha=head_sha, base_sha=None
            )
        return BaseConflictState(
            mergeable=None, mergeable_state="unknown", head_sha=head_sha, base_sha=None
        )

    def fetch_ci_job_log(self, job_id: int) -> str:
        """Fetch one pipeline job trace as text (ADR 0050).

        Anything but a 200 — including the 404 of an absent job or log —
        raises; the shared runtime turns that into an empty tail while
        keeping the failure ``red``.
        """
        path = f"/projects/{self.project_id}/jobs/{job_id}/trace"
        response = self._get(path)
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET {path} returned {response.status_code}",
                method="GET",
                path=path,
                status_code=response.status_code,
                failure_class="gitlab",
            )
        # Charset-less text/plain must not fall back to ISO-8859-1
        # (``response.text``): GitLab traces are UTF-8, invalid bytes
        # become replacement characters.
        return (response.content or b"").decode("utf-8", errors="replace")


def resolve_code_host_instance_url(target: Any, env: Any) -> str:
    """Resolve the configured GitLab instance root URL (literal or env)."""
    from coding_agent.gitlab.startup import resolve_instance_url as _resolve

    return _resolve(target, env)


def verify_code_host_at_startup(
    *,
    instance_url: str,
    project_path: str,
    base_branch: str,
    token: str,
    require_issues: bool = False,
) -> tuple[GitLabCodeHost, Any, Any, str]:
    """Run the GitLab startup probes and build the Code Host binding (§18).

    Adapter-owned transport: resolves the numeric Agent Identity and the
    repository path, uses the numeric project id for project calls, and
    verifies repository, merge-request and base-branch access plus the
    API-returned Git remote against the configured instance. With
    ``require_issues`` (the GitLab-only arrangement) it also verifies
    issues enabled, a role of at least Developer and readable issues
    with their label events, links and notes. Returns the bound Code
    Host plus the verified identity and project.
    """
    from coding_agent.gitlab.client import GitLabClient as _GitLabClient
    from coding_agent.gitlab.client import api_base_for_instance as _api_base
    from coding_agent.gitlab.startup import run_gitlab_startup_checks as _run_checks

    api_base = _api_base(instance_url)
    client = _GitLabClient(token, base_url=api_base)
    result = _run_checks(
        client,
        instance_url=instance_url,
        project_path=project_path,
        base_branch=base_branch,
        require_issues=require_issues,
    )
    code_host = make_gitlab_code_host(
        project_path=result.project.path_with_namespace,
        project_id=result.project.project_id,
        instance_url=instance_url,
        token=token,
        agent_login=result.identity.username,
        agent_id=result.identity.account_id,
        base_branch=base_branch,
        canonical_remote=result.project.http_url_to_repo,
    )
    return code_host, result.identity, result.project, result.api_base_url


def probe_code_host_ci_permissions(
    *, instance_url: str, token: str, project_id: int, base_branch: str = "main"
) -> None:
    """Probe the GitLab CI Status reads; every failure raises (§18, ADR 0050).

    The pipelines list must read 200 with a list body, the base branch
    must resolve to a tip commit, and that tip's commit statuses must
    read 200 with a list body. A 401/403 names the read it refused
    (pipelines vs commit-status); any other status, a malformed body
    or a transport failure raises too — the probe never passes silently.
    The documented floor is GitLab Self-Managed 17.9 (the commit-status
    ``pipeline_id``/``order_by``/``sort`` parameters); no version probe.
    """
    from coding_agent.gitlab.client import GitLabClient as _GitLabClient
    from coding_agent.gitlab.client import api_base_for_instance as _api_base
    from coding_agent.gitlab.startup import StartupCheckFailed as _CheckFailed

    client = _GitLabClient(token, base_url=_api_base(instance_url))

    def read_list(path: str, *, read_name: str) -> list[Any]:
        try:
            response = client.get(path)
        except requests.RequestException as exc:
            raise _CheckFailed(
                f"GitLab CI permission probe failed: the {read_name} read "
                f"did not complete ({exc})"
            ) from exc
        if response.status_code in (401, 403):
            raise _CheckFailed(
                f"GitLab CI permission probe failed: the {read_name} read "
                f"returned {response.status_code} (role code_host, "
                "provider gitlab, category permission-refusal)"
            )
        if response.status_code != 200:
            raise _CheckFailed(
                f"GitLab CI permission probe failed: the {read_name} read "
                f"returned {response.status_code}"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise _CheckFailed(
                f"GitLab CI permission probe failed: the {read_name} read "
                f"returned no JSON body: {exc}"
            ) from exc
        if not isinstance(body, list):
            raise _CheckFailed(
                f"GitLab CI permission probe failed: the {read_name} read "
                "returned a malformed body (expected a list)"
            )
        return body

    read_list(
        f"/projects/{project_id}/pipelines?per_page=1", read_name="pipelines"
    )
    branch_path = (
        f"/projects/{project_id}/repository/branches/{quote(base_branch, safe='')}"
    )
    try:
        tip_response = client.get(branch_path)
    except requests.RequestException as exc:
        raise _CheckFailed(
            "GitLab CI permission probe failed: the base-branch read "
            f"did not complete ({exc})"
        ) from exc
    if tip_response.status_code != 200:
        raise _CheckFailed(
            "GitLab CI permission probe failed: the base-branch read "
            f"returned {tip_response.status_code}"
        )
    try:
        tip_body = tip_response.json()
    except ValueError as exc:
        raise _CheckFailed(
            f"GitLab CI permission probe failed: the base-branch read "
            f"returned no JSON body: {exc}"
        ) from exc
    commit = tip_body.get("commit", {}) if isinstance(tip_body, dict) else {}
    tip = commit.get("id") if isinstance(commit, dict) else None
    if not isinstance(tip, str) or not tip:
        raise _CheckFailed(
            "GitLab CI permission probe failed: cannot resolve the "
            f"base tip of {base_branch}"
        )
    read_list(
        f"/projects/{project_id}/repository/commits/{quote(tip, safe='')}"
        "/statuses?per_page=1",
        read_name="commit-status",
    )


def fetch_code_host_profile_text(
    *, instance_url: str, token: str, project_id: int, base_branch: str
) -> str:
    """Fetch and validate the Project Profile from the GitLab repository."""
    import base64 as _b64
    from urllib.parse import quote as _quote

    from coding_agent.gitlab.client import GitLabClient as _GitLabClient
    from coding_agent.gitlab.client import api_base_for_instance as _api_base
    from coding_agent.gitlab.startup import StartupCheckFailed as _CheckFailed
    from coding_agent.profile.parser import (
        InvalidProfile as _InvalidProfile,
    )
    from coding_agent.profile.parser import (
        MissingReadinessFacts as _MissingFacts,
    )
    from coding_agent.profile.parser import (
        UnknownSchema as _UnknownSchema,
    )
    from coding_agent.profile.parser import parse_profile_yaml as _parse_yaml
    from coding_agent.profile.schema import ProjectProfile as _ProjectProfile
    from coding_agent.runtime.step_operations import PROFILE_RELPATH

    client = _GitLabClient(token, base_url=_api_base(instance_url))
    tip_response = client.get(
        f"/projects/{project_id}/repository/branches/{base_branch}"
    )
    if tip_response.status_code != 200:
        raise _CheckFailed(
            f"cannot resolve the base tip #{base_branch}: "
            f"GET returned {tip_response.status_code}"
        )
    try:
        tip_body = tip_response.json()
    except ValueError as exc:
        raise _CheckFailed(f"base tip returned no JSON body: {exc}") from exc
    commit = tip_body.get("commit", {}) if isinstance(tip_body, dict) else {}
    tip = commit.get("id") if isinstance(commit, dict) else None
    if not isinstance(tip, str) or not tip:
        raise _CheckFailed("cannot resolve the base tip of the project")
    encoded_path = _quote(PROFILE_RELPATH, safe="")
    file_response = client.get(
        f"/projects/{project_id}/repository/files/{encoded_path}?ref={tip}"
    )
    if file_response.status_code != 200:
        raise _CheckFailed(
            f"cannot read {PROFILE_RELPATH} at revision {tip}: "
            f"GET returned {file_response.status_code}"
        )
    try:
        payload = file_response.json()
    except ValueError as exc:
        raise _CheckFailed(
            f"{PROFILE_RELPATH} at revision {tip} returned no JSON body: {exc}"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        raise _CheckFailed(f"{PROFILE_RELPATH} at revision {tip} is not readable")
    try:
        text = _b64.b64decode(payload["content"]).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise _CheckFailed(
            f"{PROFILE_RELPATH} at revision {tip} does not decode: {exc}"
        ) from exc
    outcome = _parse_yaml(text)
    if isinstance(outcome, _ProjectProfile):
        return text
    if isinstance(outcome, _UnknownSchema):
        detail = f"declared schema {outcome.declared!r} is not one this image understands"
    elif isinstance(outcome, _MissingFacts):
        detail = "missing Readiness Facts: " + "; ".join(outcome.missing)
    elif isinstance(outcome, _InvalidProfile):
        detail = outcome.detail
    else:  # pragma: no cover - closed outcome set
        raise AssertionError(  # noqa: TRY004 -- closed outcome set
            f"unexpected profile outcome {type(outcome).__name__}"
        )
    raise _CheckFailed(
        f"{PROFILE_RELPATH} at revision {tip} is not a valid contract: {detail}"
    )


def gitlab_profile_for_instance(instance_url: str) -> CodeHostProfile:
    """The Code Host profile for one verified GitLab instance URL.

    Contract: ``docs/contract/step-workflow-runtime-contract.md`` §18 (git
    authenticates through a short-lived credential helper while the remote
    URL stays the canonical credential-free form). The helper entry is
    scoped to the instance host (lowercased, with an explicit port where
    present); the workflows-path authorship refusal and body cap stay the
    shared conservative values.
    """
    from urllib.parse import urlsplit

    from coding_agent.inputs.profile import GITHUB_PROFILE

    parts = urlsplit(instance_url)
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError(f"instance URL has no host: {instance_url!r}")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"instance URL has a bad port: {exc}") from None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    store_host = f"{host}:{port}" if port is not None else host
    return CodeHostProfile(
        host_label="GitLab",
        base_url=instance_url.rstrip("/"),
        max_body_chars=GITHUB_PROFILE.max_body_chars,
        workflows_path_prefix=GITHUB_PROFILE.workflows_path_prefix,
        workflows_path_root=GITHUB_PROFILE.workflows_path_root,
        closing_keyword=GITHUB_PROFILE.closing_keyword,
        non_closing_keyword=GITHUB_PROFILE.non_closing_keyword,
        marker_fence_open=GITHUB_PROFILE.marker_fence_open,
        marker_fence_close=GITHUB_PROFILE.marker_fence_close,
        host=store_host,
        redaction_hosts=(store_host,),
    )


def make_gitlab_code_host(
    *,
    project_path: str,
    project_id: int,
    instance_url: str,
    token: str,
    agent_login: str,
    agent_id: int | None,
    base_branch: str,
    canonical_remote: str,
    mr_dependencies_warning_state: MergeRequestDependenciesWarningState | None = None,
) -> GitLabCodeHost:
    """Build the production GitLab Code Host for the Agent Identity."""
    api_base = api_base_for_instance(instance_url)
    return GitLabCodeHost(
        project_path=project_path,
        project_id=project_id,
        instance_url=instance_url,
        client=GitLabClient(token, base_url=api_base),
        agent_login=agent_login,
        agent_id=agent_id,
        base_branch=base_branch,
        canonical_remote=canonical_remote,
        profile=gitlab_profile_for_instance(instance_url),
        mr_dependencies_warning_state=(
            mr_dependencies_warning_state
            if mr_dependencies_warning_state is not None
            else MergeRequestDependenciesWarningState()
        ),
    )


__all__ = [
    "GitLabCodeHost",
    "MergeRequestDependenciesWarningState",
    "fetch_code_host_profile_text",
    "gitlab_profile_for_instance",
    "make_gitlab_code_host",
    "probe_code_host_ci_permissions",
    "resolve_code_host_instance_url",
    "verify_code_host_at_startup",
]
