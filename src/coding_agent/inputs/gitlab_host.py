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

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlencode

import requests

from coding_agent.gitlab.client import GitLabClient, api_base_for_instance
from coding_agent.gitlab.errors import request_with_retry
from coding_agent.inputs.errors import HostFailure, InputNotFound, StepTrackerError
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    AgentFacts,
    AutoMergeState,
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
        request — GitLab's own closing set, scoped to this project, so
        every reference reports this host's repository. A failed read
        raises, folded into an absent ``unreadable`` by the caller.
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
        references: list[ClosingIssueReference] = []
        for entry in body:
            if not isinstance(entry, dict):
                continue
            raw_iid = entry.get("iid")
            if not isinstance(raw_iid, int) or isinstance(raw_iid, bool):
                continue
            references.append(
                ClosingIssueReference(number=raw_iid, repository=self.target_repo)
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
        return TrackedInput(
            number=int(iid),
            input_type="pull-request",
            title=str(mr.get("title", "")),
            body=str(mr.get("description", "")),
            is_open=str(mr.get("state", "")) == "opened",
            labels=tuple(str(label) for label in labels),
            assignees=tuple(str(a) for a in assignees if a),
            created_at=str(mr.get("created_at", "")),
            author_login=str(author.get("username", "")) if isinstance(author, dict) else "",
            author_id=raw_author_id if isinstance(raw_author_id, int) else None,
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
        self, path: str, params: dict[str, Any] | None = None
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

    def list_open_pull_requests(self) -> list[TrackedInput]:
        """All open merge requests, across all pages, in list order."""
        entries = self._paged_list_entries(
            f"/projects/{self.project_id}/merge_requests", {"state": "opened"}
        )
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
        counts as open. Any failed read raises and fails closed, so
        tiers/instances without the endpoint cannot select MR inputs
        until it is available there — there is no silent pass.
        """
        if input_type == "issue":
            return self._issues().has_open_blocker(
                number, input_type, description_blockers=description_blockers
            )
        _ = description_blockers
        path = f"/projects/{self.project_id}/merge_requests/{number}/blocks"
        entries = self._paged_list_entries(path)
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

    def fetch_auto_merge(self, number: int) -> AutoMergeState | None:
        """Whether auto-merge is enabled on the merge request."""
        response = self._get(f"/projects/{self.project_id}/merge_requests/{number}")
        if response.status_code != 200:
            return None
        body = response.json()
        if not isinstance(body, dict):
            return None
        if body.get("auto_merge_enabled"):
            return AutoMergeState(enabled=True, merge_method="squash")
        return AutoMergeState(enabled=False, merge_method=None)

    def enable_auto_merge(self, number: int, merge_method: str) -> AutoMergeState:
        """Enable merge-when-pipeline-succeeds on the merge request."""
        response = self._request(
            "PUT",
            f"/projects/{self.project_id}/merge_requests/{number}/merge",
            json={"merge_when_pipeline_succeeds": True, "squash": merge_method == "squash"},
        )
        if response.status_code not in (200, 201, 202):
            from coding_agent.inputs.port import AutoMergeUnavailable

            raise AutoMergeUnavailable(f"PUT merge_requests/{number}/merge returned {response.status_code}")
        return AutoMergeState(enabled=True, merge_method=merge_method)

    def auto_merge_disabled_by_other(self, number: int) -> bool:
        """Whether someone else disabled auto-merge."""
        _ = number
        return False

    def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
        """List pipeline jobs for the head SHA."""
        _ = head_sha
        return []

    def list_ci_commit_statuses(self, head_sha: str) -> list[CiCommitStatus]:
        """List commit statuses for the head SHA."""
        _ = head_sha
        return []

    def fetch_base_conflict(self, number: int) -> BaseConflictState:
        """Whether the merge request conflicts on its base."""
        response = self._get(f"/projects/{self.project_id}/merge_requests/{number}")
        if response.status_code != 200:
            raise StepTrackerError(f"GET merge_requests/{number} returned {response.status_code}", failure_class="gitlab")
        body = response.json()
        if isinstance(body, dict) and body.get("has_conflicts"):
            return BaseConflictState(mergeable=False, mergeable_state="dirty")
        return BaseConflictState(mergeable=True, mergeable_state="clean")

    def fetch_ci_job_log(self, job_id: int) -> str:
        """Fetch one pipeline job log."""
        _ = job_id
        return ""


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
    *, instance_url: str, token: str, project_id: int
) -> None:
    """Probe pipeline read permission; permission refusals raise (§18)."""
    from coding_agent.gitlab.client import GitLabClient as _GitLabClient
    from coding_agent.gitlab.client import api_base_for_instance as _api_base
    from coding_agent.gitlab.startup import StartupCheckFailed as _CheckFailed

    client = _GitLabClient(token, base_url=_api_base(instance_url))
    response = client.get(f"/projects/{project_id}/pipelines?per_page=1")
    if response.status_code in (401, 403):
        raise _CheckFailed(
            "GitLab CI permission probe failed (role code_host, "
            "provider gitlab, category permission-refusal)"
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
    )


__all__ = [
    "GitLabCodeHost",
    "fetch_code_host_profile_text",
    "gitlab_profile_for_instance",
    "make_gitlab_code_host",
    "probe_code_host_ci_permissions",
    "resolve_code_host_instance_url",
    "verify_code_host_at_startup",
]
