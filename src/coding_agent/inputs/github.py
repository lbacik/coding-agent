"""The GitHub adapter of ``InputPort`` and ``CodeHostPort``: inputs, Claim and Gates.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (Workflow
Inputs and selection: candidates are the open inputs of the Workflow's
type carrying its Selection Label; selection writes nothing), §5.1 (the
latest ``labeled`` event for the Selection Label, tested under the detected
identity mode), §6 (the Claim: the Agent Identity's assignment plus a Claim
Comment bearing an Attempt Marker with ``kind=claim``; among Claim Comments
in force the lowest comment id wins), §7 (Gate re-reads; the base-branch
tip), §14 (Effect Intent keys travel in Attempt Markers; lookups filter by
the Agent Identity's numeric id and read the full paginated list — a write
by another account carrying our marker is not our receipt) and §18 (the two
structural abstentions: no operation applies the Selection Label and none
edits an input's title or body; the numeric account id is the identity;
startup is non-mutating).

Row ids: INP-1 … INP-20, OP-14 (with S7b), REC-22.

Every request goes through ``request_with_retry`` (§14.4): a 401 confirmed
by the identity probe raises ``CredentialFailure``, an unconfirmed 401 is
infrastructure-class ``github``, a permission-shaped 403 raises
``PermissionRefusal``, rate limits are retried in place, a transient failure
(a 5xx, a connection error or a timeout) on a safe request is retried in
place, and every other status comes back here to be read by the operation
itself. A write that fails with a 5xx raises ``StepTrackerError`` marked
transient, so the effect driver retries it by Attempt-Marker lookup.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import requests

from coding_agent.github.client import DEFAULT_BASE_URL as DEFAULT_BASE_URL  # noqa: PLC0414 -- re-exported; core ports resolve the base URL through the adapter
from coding_agent.github.client import GitHubClient as GitHubClient  # noqa: PLC0414 -- re-exported; tests import github.GitHubClient
from coding_agent.github.client import (
    canonical_github_api_url as canonical_github_api_url,  # noqa: PLC0414 -- re-exported; workflow validation canonicalises through the adapter
)
from coding_agent.github.client import resolve_github_api_url as resolve_github_api_url  # noqa: PLC0414 -- re-exported; startup and Probe resolve through the adapter
from coding_agent.github.errors import request_with_retry
from coding_agent.inputs.errors import InputError, InputNotFound
from coding_agent.inputs.errors import StepTrackerError as StepTrackerError  # noqa: PLC0414 -- re-exported for one release (see note below); tests import github.StepTrackerError
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.marker import format_attempt_marker as format_attempt_marker  # noqa: PLC0414 -- re-exported; tests import github.format_attempt_marker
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
    PAGE_NUMBERS,
    Authored,
    Page,
    authored_by_agent,
    collect_pages,
    first_match,
    is_idempotent_missing,
)

if TYPE_CHECKING:
    from coding_agent.identity.startup import StartupCheckResult

_PAGE_SIZE = 100
"""One candidate, comment or pull-request page (reads paginate)."""


# ``StepTrackerError`` is canonical in ``coding_agent.inputs.errors`` and
# re-exported here for one release, so ``from coding_agent.inputs.github
# import StepTrackerError`` keeps resolving to the same class object.


def _write_error(method: str, path: str, response: requests.Response) -> StepTrackerError:
    """Build the write failure for one non-2xx response (§14.4).

    A 5xx marks the error transient: the write may have landed, so the
    effect driver re-looks it up by Attempt Marker before repeating it.
    Any other status is terminal for the write.
    """
    status_code = response.status_code
    return StepTrackerError(
        f"{method} {path} returned {status_code}: {response.text}",
        transient=500 <= status_code <= 599,
        method=method,
        path=path,
        status_code=status_code,
    )


def resolve_target_api_base_url(target: Any, env: Mapping[str, str]) -> str:
    """Resolve the GitHub REST API base URL for a ``target`` block.

    Omitted (neither ``api-url`` nor ``api-url-env``) reads exactly as
    today (``https://api.github.com``). A literal is canonicalised; an env
    name is resolved through :func:`resolve_github_api_url`, so an unset,
    empty or malformed value raises ``ValueError`` naming the variable -
    never the value. The adapter owns the transport: core startup and the
    Probe pass only this resolved URL to the factories below.
    """
    api_url: str | None = getattr(target, "api_url", None)
    api_url_env: str | None = getattr(target, "api_url_env", None)
    if api_url is not None:
        return canonical_github_api_url(api_url)
    if api_url_env is not None:
        return resolve_github_api_url(api_url_env, env)
    return DEFAULT_BASE_URL


def github_step_tracker(
    *,
    owner: str,
    repo: str,
    token: str,
    agent_login: str,
    agent_id: int | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> GitHubStepTracker:
    """Build the production step tracker, owning its transport (§5, §14, §18).

    The worker startup port owns the transport: callers pass only the
    credential and the Target Repository coordinates, never a client.
    """
    return GitHubStepTracker(
        owner=owner,
        repo=repo,
        client=GitHubClient(token, base_url=base_url),
        agent_login=agent_login,
        agent_id=agent_id,
    )


def fetch_repository_file(
    *,
    token: str,
    owner: str,
    repo: str,
    rev: str,
    path: str,
    base_url: str = DEFAULT_BASE_URL,
) -> requests.Response:
    """GET one repository file at a revision; statuses come back to read.

    The worker startup port owns the transport: callers pass only the
    credential and the Target Repository coordinates, never a client.
    """
    return GitHubClient(token, base_url=base_url).get(
        f"/repos/{owner}/{repo}/contents/{path}?ref={rev}"
    )


@dataclass(frozen=True)
class GitHubStepTracker:
    """A ``InputPort`` and ``CodeHostPort`` over the GitHub REST API.

    ``owner`` and ``repo`` name the Target Repository; ``client`` carries
    the Agent Identity's token. ``agent_login`` is the only login assigned
    or unassigned. ``agent_id`` is the Agent Identity's numeric account id,
    which every receipt lookup filters by (§14); where it is ``None`` the
    login decides instead. One object serves the ``inputs`` and the
    ``code_host`` ports: ``pull_requests`` returns ``self``.
    """

    owner: str
    repo: str
    client: GitHubClient
    agent_login: str
    agent_id: int | None = None
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time
    profile: CodeHostProfile = GITHUB_PROFILE

    @property
    def target_repo(self) -> str:
        """The Target Repository, ``owner/name`` (§2.1)."""
        return f"{self.owner}/{self.repo}"

    @property
    def pull_requests(self) -> InputPort:
        """The pull-request facet: pull-request Workflows claim through it.

        Issues and pull requests share the GitHub issues API, so the facet
        is this tracker itself.
        """
        return self

    def delivery_reference(self, ref: str, *, draft: bool = False) -> str:
        """The pull-request-to-issue link line for issue ``ref`` (§10.5).

        Composed through this host's :class:`CodeHostProfile`: core passes
        the semantic reference and never formats vendor text itself.
        """
        return self.profile.delivery_reference(ref, draft=draft)

    def format_marker(self, marker: AttemptMarker) -> str:
        """Render an Attempt Marker to today's HTML comment line (§14.1)."""
        return format_attempt_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """GitHub writes the v1 Round Handoff record (§8, #995)."""
        return 1

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """One §14.4-classified call; statuses outside 401/403/429 are returned."""
        return request_with_retry(
            self.client,
            method,
            path,
            sleep=self.sleep,
            now=self.now,
            raise_other=False,
            **kwargs,
        )

    def _issue_path(self, number: int) -> str:
        return f"/repos/{self.owner}/{self.repo}/issues/{number}"

    def fetch_agent_identity(self) -> AgentFacts:
        """Resolve the Agent Identity: login and numeric id (§18)."""
        response = self._request("GET", "/user")
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /user returned {response.status_code}: {response.text}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError("GET /user returned an unexpected body")
        try:
            return AgentFacts(
                login=str(payload["login"]), account_id=int(payload["id"])
            )
        except (KeyError, TypeError, ValueError) as error:
            raise StepTrackerError(
                f"GET /user returned an unexpected body: {error}"
            ) from error

    def fetch_repository_owner_id(self) -> int:
        """Resolve the Target Repository owner's numeric id (§18)."""
        response = self._request("GET", f"/repos/{self.owner}/{self.repo}")
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo} returned "
                f"{response.status_code}: {response.text}"
            )
        payload = response.json()
        owner = payload.get("owner") if isinstance(payload, dict) else None
        owner_id = owner.get("id") if isinstance(owner, dict) else None
        if not isinstance(owner_id, int):
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo} returned no owner id"
            )
        return owner_id

    @staticmethod
    def _input_from_issue_payload(
        payload: dict[str, Any], input_type: InputType
    ) -> TrackedInput:
        """Report one input's guard and Gate facts from its issue JSON."""
        raw_assignees = payload.get("assignees") or []
        raw_labels = payload.get("labels") or []
        user = payload.get("user") or {}
        return TrackedInput(
            number=int(payload["number"]),
            input_type=input_type,
            title=str(payload.get("title") or ""),
            body=str(payload.get("body") or ""),
            is_open=payload.get("state") == "open",
            labels=tuple(
                str(entry.get("name"))
                for entry in raw_labels
                if isinstance(entry, dict) and entry.get("name")
            ),
            assignees=tuple(
                str(entry.get("login"))
                for entry in raw_assignees
                if isinstance(entry, dict) and entry.get("login")
            ),
            created_at=str(payload.get("created_at") or ""),
            author_login=str(user.get("login", "")),
            author_id=int(user["id"]) if isinstance(user.get("id"), int) else None,
        )

    @staticmethod
    def _apply_pull_payload(
        candidate: TrackedInput, payload: dict[str, Any], target_repo: str
    ) -> TrackedInput:
        """Enrich a candidate with its pull-request facts (§5.2, §7.2)."""
        from dataclasses import replace

        head = payload.get("head") or {}
        base = payload.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        merged_at = payload.get("merged_at")
        return replace(
            candidate,
            draft=bool(payload.get("draft", False)),
            merged=bool(payload.get("merged", False)) or merged_at is not None,
            head_sha=str(head.get("sha") or "") or None,
            head_branch=str(head.get("ref") or "") or None,
            head_repo=str(head_repo) if isinstance(head_repo, str) else target_repo,
            base_branch=str(base.get("ref") or "") or None,
        )

    def _pull_payload(self, number: int) -> dict[str, Any]:
        """Read one pull request's own JSON (§7.2: head, base, draft, merged)."""
        response = self._request("GET", f"/repos/{self.owner}/{self.repo}/pulls/{number}")
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/pulls/{number} returned "
                f"{response.status_code}: {response.text}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/pulls/{number} returned "
                "an unexpected body"
            )
        return payload

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        """Read one input with every guard and Gate fact (§5, §7)."""
        response = self._request("GET", self._issue_path(number))
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET {self._issue_path(number)} returned "
                f"{response.status_code}: {response.text}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"GET {self._issue_path(number)} returned an unexpected body"
            )
        # GitHub shares one numbering space: an issue-shaped payload
        # carrying `pull_request` is a pull request, whatever type was
        # asked for, so a caller reading "the issue at N" can tell a
        # pull-request number from an issue (ADR 0046). No pull-request
        # payload read follows: the type alone is the answer.
        if "pull_request" in payload and input_type == "issue":
            return self._input_from_issue_payload(payload, "pull-request")
        candidate = self._input_from_issue_payload(payload, input_type)
        if input_type == "pull-request":
            candidate = self._apply_pull_payload(
                candidate, self._pull_payload(number), self.target_repo
            )
        return candidate

    def _list_page(
        self, path: str, params: dict[str, Any], page: int
    ) -> Page:
        """Read one numbered page of a listing endpoint (§14)."""
        response = self._request(
            "GET", path, params={**params, "per_page": _PAGE_SIZE, "page": page}
        )
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET {path} returned {response.status_code}: {response.text}"
            )
        batch = response.json()
        if not isinstance(batch, list):
            raise StepTrackerError(f"GET {path} returned an unexpected body")
        return Page(entries=batch)

    def _list_all[T](
        self,
        path: str,
        convert: Callable[[dict[str, Any]], T],
        params: dict[str, Any] | None = None,
    ) -> list[T]:
        """Every entry of a listing endpoint, page by page, in list order."""
        return collect_pages(
            lambda page: self._list_page(path, params or {}, page),
            convert,
            paging=PAGE_NUMBERS,
            page_size=_PAGE_SIZE,
        )

    def _list_labeled_inputs(self, selection_label: str) -> list[dict[str, Any]]:
        """One paginated sweep of the open inputs carrying the label (§5.2)."""
        return self._list_all(
            f"/repos/{self.owner}/{self.repo}/issues",
            lambda entry: entry,
            {
                "labels": selection_label,
                "state": "open",
                "sort": "created",
                "direction": "asc",
            },
        )

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        """List the open issues carrying ``selection_label`` (§5.2).

        Read-only: pull requests (which the issues endpoint also lists)
        are filtered out. Selection writes nothing.
        """
        return [
            self._input_from_issue_payload(entry, "issue")
            for entry in self._list_labeled_inputs(selection_label)
            if "pull_request" not in entry
        ]

    def list_pull_request_candidates(self, selection_label: str) -> list[TrackedInput]:
        """List the open pull requests carrying ``selection_label`` (§5.2).

        Read-only: each labelled pull request is read back for its head,
        base, draft and merged facts. Selection writes nothing.
        """
        candidates: list[TrackedInput] = []
        for entry in self._list_labeled_inputs(selection_label):
            if "pull_request" not in entry:
                continue
            candidate = self._input_from_issue_payload(entry, "pull-request")
            try:
                number = int(entry["number"])
            except (KeyError, TypeError, ValueError):
                continue
            candidate = self._apply_pull_payload(
                candidate, self._pull_payload(number), self.target_repo
            )
            candidates.append(candidate)
        return candidates

    def list_open_pull_requests(self) -> list[TrackedInput]:
        """List every open pull request with its body (§5.3).

        Read-only: the ``skip-open-agent-pr`` scan looks for the Agent
        Identity's open pull request bearing an issue's Attempt Marker.
        """

        def _open_pull(entry: dict[str, Any]) -> TrackedInput:
            user = entry.get("user") or {}
            return TrackedInput(
                number=int(entry.get("number", 0)),
                input_type="pull-request",
                title=str(entry.get("title") or ""),
                body=str(entry.get("body") or ""),
                is_open=entry.get("state") == "open",
                labels=tuple(
                    str(label.get("name"))
                    for label in entry.get("labels") or []
                    if isinstance(label, dict) and label.get("name")
                ),
                assignees=tuple(
                    str(assignee.get("login"))
                    for assignee in entry.get("assignees") or []
                    if isinstance(assignee, dict) and assignee.get("login")
                ),
                created_at=str(entry.get("created_at") or ""),
                author_login=str(user.get("login", "")),
                author_id=(
                    int(user["id"])
                    if isinstance(user.get("id"), int)
                    else None
                ),
                draft=bool(entry.get("draft", False)),
            )

        return self._list_all(
            f"/repos/{self.owner}/{self.repo}/pulls", _open_pull, {"state": "open"}
        )

    def read_labeled_event(
        self, number: int, input_type: InputType, label: str
    ) -> LabeledEvent | None:
        """Read the latest ``labeled`` event for ``label`` (§5.1).

        Pull requests are issues for the events API, so ``input_type``
        changes nothing about the endpoint. The full paginated list is
        searched and the latest matching event wins; ``None`` where no
        such event exists.
        """
        _ = input_type

        def _labeled(entry: dict[str, Any]) -> LabeledEvent | None:
            if entry.get("event") != "labeled":
                return None
            event_label = entry.get("label") or {}
            if event_label.get("name") != label:
                return None
            actor = entry.get("actor") or {}
            return LabeledEvent(
                label=label,
                actor_login=str(actor.get("login", "")),
                actor_id=(
                    int(actor["id"])
                    if isinstance(actor.get("id"), int)
                    else None
                ),
                actor_type=str(actor.get("type", "")),
                created_at=str(entry.get("created_at") or ""),
            )

        latest: LabeledEvent | None = None
        for candidate in self._list_all(f"{self._issue_path(number)}/events", _labeled):
            if candidate is None:
                continue
            if latest is None or candidate.created_at >= latest.created_at:
                latest = candidate
        return latest

    def has_open_blocker(
        self, number: int, input_type: InputType, *, description_blockers: bool = False
    ) -> bool:
        """Whether the input has an open native blocker (§5.2).

        ``issue_dependencies_summary.blocked_by`` counts open blockers only,
        so a positive count decides with no further read. The
        ``description_blockers`` setting (§5.3) is GitLab-only and is
        refused by ``config validate`` here, so it never arrives.
        """
        _ = input_type, description_blockers
        response = self._request("GET", self._issue_path(number))
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET {self._issue_path(number)} returned "
                f"{response.status_code}: {response.text}"
            )
        payload = response.json()
        summary = payload.get("issue_dependencies_summary") if isinstance(
            payload, dict
        ) else None
        if isinstance(summary, dict):
            blocked_by = summary.get("blocked_by", 0)
            if isinstance(blocked_by, int) and blocked_by > 0:
                return True
            if isinstance(blocked_by, list) and blocked_by:
                return True
        return False

    def fetch_base_tip(self, base_branch: str) -> str:
        """Resolve the base-branch tip at Claim (§7.1, §7.2)."""
        branch = quote(base_branch, safe="")
        response = self._request(
            "GET", f"/repos/{self.owner}/{self.repo}/branches/{branch}"
        )
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/branches/{branch} returned "
                f"{response.status_code}: {response.text}"
            )
        payload = response.json()
        commit = payload.get("commit") if isinstance(payload, dict) else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not sha:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/branches/{branch} returned "
                "no commit sha"
            )
        return sha

    def assign_input(self, number: int, input_type: InputType) -> None:
        """Assign the Agent Identity: the Claim's first write (§6)."""
        _ = input_type
        response = self._request(
            "POST",
            f"{self._issue_path(number)}/assignees",
            json={"assignees": [self.agent_login]},
        )
        if response.status_code not in (200, 201):
            raise _write_error(
                "POST", f"{self._issue_path(number)}/assignees", response
            )

    def unassign_input(self, number: int, input_type: InputType) -> None:
        """Remove the Agent Identity's assignment, only the Worker's own (§6)."""
        _ = input_type
        response = self._request(
            "DELETE",
            f"{self._issue_path(number)}/assignees",
            json={"assignees": [self.agent_login]},
        )
        if response.status_code != 200:
            raise _write_error(
                "DELETE", f"{self._issue_path(number)}/assignees", response
            )

    @staticmethod
    def _comment_from_payload(
        payload: dict[str, Any], marker: str | None = None
    ) -> InputComment:
        """Read one listed comment, noting whether our marker is present.

        With a marker to look for, only its presence counts (§14). Without
        one — a posted write, whose body the caller just rendered — the
        flag records whether the body carries an Attempt Marker at all.
        """
        user = payload.get("user") or {}
        body = payload.get("body") or ""
        text = body if isinstance(body, str) else ""
        if marker is not None:
            present = marker in text
        else:
            present = "attempt=" in text and "kind=" in text
        created = payload.get("created_at")
        updated = payload.get("updated_at")
        return InputComment(
            comment_id=int(payload.get("id", 0)),
            body=text,
            author_login=str(user.get("login", "")),
            author_id=int(user["id"]) if isinstance(user.get("id"), int) else None,
            marker_present=present,
            created_at=str(created) if isinstance(created, str) else "",
            updated_at=str(updated) if isinstance(updated, str) else None,
        )

    def _authored_by_agent(self, candidate: Authored) -> bool:
        """Whether ``candidate`` is authored by the Agent Identity (§14)."""
        return authored_by_agent(
            candidate, agent_id=self.agent_id, agent_login=self.agent_login
        )

    def post_claim_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        """Post the Claim Comment bearing the Attempt Marker (§6.1)."""
        _ = input_type
        _ = marker
        response = self._request(
            "POST", f"{self._issue_path(number)}/comments", json={"body": body}
        )
        if response.status_code != 201:
            raise _write_error(
                "POST", f"{self._issue_path(number)}/comments", response
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"POST {self._issue_path(number)}/comments returned "
                "an unexpected body"
            )
        return self._comment_from_payload(payload)

    def list_comments(self, number: int, input_type: InputType) -> list[InputComment]:
        """List the input's comments, oldest first (§6.1, §14)."""
        _ = input_type
        return self._list_all(
            f"{self._issue_path(number)}/comments", self._comment_from_payload
        )

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        """Find our comment by Attempt Marker (§14)."""
        rendered = self.format_marker(marker)
        return first_match(
            self.list_comments(number, input_type),
            lambda comment: rendered in comment.body,
            self._authored_by_agent,
        )

    def find_comments_by_body_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> list[InputComment]:
        """Find every Agent-authored comment carrying ``marker`` in its body."""
        rendered = self.format_marker(marker)
        return [
            comment
            for comment in self.list_comments(number, input_type)
            if rendered in comment.body and self._authored_by_agent(comment)
        ]

    def delete_comment(
        self, number: int, input_type: InputType, comment_id: int
    ) -> None:
        """Delete one of the Worker's own comments (§6.2, §16.2)."""
        _ = number, input_type
        response = self._request(
            "DELETE",
            f"/repos/{self.owner}/{self.repo}/issues/comments/{comment_id}",
        )
        if is_idempotent_missing(response.status_code):
            return
        if response.status_code != 204:
            raise _write_error(
                "DELETE",
                f"/repos/{self.owner}/{self.repo}/issues/comments/{comment_id}",
                response,
            )

    def post_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        """Post one comment on the input, body already rendered (§10.7)."""
        posted = self.post_claim_comment(number, input_type, body, marker)
        return InputComment(
            comment_id=posted.comment_id,
            body=posted.body,
            author_login=posted.author_login,
            author_id=posted.author_id,
            marker_present=posted.marker_present,
        )

    def publish_review(
        self, number: int, *, commit_id: str, body: str, marker: AttemptMarker
    ) -> InputReview:
        """Publish a COMMENT-event review against ``commit_id`` (§10.6)."""
        _ = marker
        response = self._request(
            "POST",
            f"/repos/{self.owner}/{self.repo}/pulls/{number}/reviews",
            json={"commit_id": commit_id, "body": body, "event": "COMMENT"},
        )
        if response.status_code != 200:
            raise _write_error(
                "POST",
                f"/repos/{self.owner}/{self.repo}/pulls/{number}/reviews",
                response,
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"POST /repos/{self.owner}/{self.repo}/pulls/{number}/reviews "
                "returned an unexpected body"
            )
        user = payload.get("user") or {}
        return InputReview(
            review_id=int(payload.get("id", 0)),
            body=body,
            author_login=str(user.get("login", self.agent_login)),
            author_id=(
                int(user["id"])
                if isinstance(user.get("id"), int)
                else self.agent_id
            ),
            commit_id=commit_id,
            marker_present="attempt=" in body and "kind=" in body,
        )

    def list_reviews(self, number: int) -> list[InputReview]:
        """List the pull request's reviews, oldest first (§14)."""

        def _review(entry: dict[str, Any]) -> InputReview:
            user = entry.get("user") or {}
            body = entry.get("body") or ""
            return InputReview(
                review_id=int(entry.get("id", 0)),
                body=body if isinstance(body, str) else "",
                author_login=str(user.get("login", "")),
                author_id=(
                    int(user["id"])
                    if isinstance(user.get("id"), int)
                    else None
                ),
                commit_id=str(entry.get("commit_id") or "") or None,
                marker_present=False,
            )

        return self._list_all(
            f"/repos/{self.owner}/{self.repo}/pulls/{number}/reviews", _review
        )

    def find_review_by_marker(
        self, number: int, marker: AttemptMarker
    ) -> InputReview | None:
        """Find our review by Attempt Marker (§14)."""
        rendered = self.format_marker(marker)
        return first_match(
            self.list_reviews(number),
            lambda review: rendered in review.body,
            self._authored_by_agent,
        )

    @staticmethod
    def _pull_request_from_payload(
        payload: dict[str, Any], marker: str | None = None
    ) -> InputPullRequest:
        """Read one listed pull request, noting whether our marker is present."""
        user = payload.get("user") or {}
        head = payload.get("head") or {}
        base = payload.get("base") or {}
        body = payload.get("body") or ""
        text = body if isinstance(body, str) else ""
        if marker is not None:
            present = marker in text
        else:
            present = "attempt=" in text and "kind=" in text
        return InputPullRequest(
            number=int(payload.get("number", 0)),
            url=str(payload.get("html_url", "")),
            title=str(payload.get("title") or ""),
            head_branch=str(head.get("ref", "")),
            base_branch=str(base.get("ref", "")),
            body=text,
            state=str(payload.get("state", "")),
            author_login=str(user.get("login", "")),
            author_id=(
                int(user["id"]) if isinstance(user.get("id"), int) else None
            ),
            marker_present=present,
            draft=bool(payload.get("draft", False)),
            head_sha=str(head.get("sha") or "") or None,
            merged=bool(payload.get("merged", False)),
            node_id=str(payload.get("node_id") or "") or None,
        )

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
        """Open one pull request from ``head_branch`` (§10.5, §14)."""
        _ = marker
        response = self._request(
            "POST",
            f"/repos/{self.owner}/{self.repo}/pulls",
            json={
                "title": title,
                "head": head_branch,
                "base": base_branch,
                "body": body,
                "draft": draft,
            },
        )
        if response.status_code != 201:
            raise _write_error(
                "POST", f"/repos/{self.owner}/{self.repo}/pulls", response
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"POST /repos/{self.owner}/{self.repo}/pulls returned "
                "an unexpected body"
            )
        opened = self._pull_request_from_payload(payload)
        return InputPullRequest(
            number=opened.number,
            url=opened.url,
            title=opened.title or title,
            head_branch=head_branch,
            base_branch=base_branch,
            body=body,
            state=opened.state or "open",
            author_login=opened.author_login or self.agent_login,
            author_id=(
                opened.author_id if opened.author_id is not None else self.agent_id
            ),
            marker_present=True,
            draft=draft,
            head_sha=opened.head_sha,
            merged=opened.merged,
            node_id=opened.node_id,
        )

    def find_pull_request(
        self, head_branch: str, marker: AttemptMarker
    ) -> InputPullRequest | None:
        """Find our pull request by head branch and Attempt Marker (§14).

        Lists pull requests with ``head=<owner>:<branch>`` and ``state=all``,
        then returns the one whose body carries the rendered marker and
        whose author is the Agent Identity — open preferred where both
        states match. An unmarked pull request from the same branch is not
        ours: the lookup never adopts it and returns ``None`` instead.
        """
        rendered = self.format_marker(marker)
        response = self._request(
            "GET",
            f"/repos/{self.owner}/{self.repo}/pulls",
            params={
                "head": f"{self.owner}:{head_branch}",
                "state": "all",
                "per_page": _PAGE_SIZE,
                "page": 1,
            },
        )
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/pulls returned "
                f"{response.status_code}: {response.text}"
            )
        batch = response.json()
        items = batch if isinstance(batch, list) else []
        matching: list[InputPullRequest] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            candidate = self._pull_request_from_payload(entry, rendered)
            if candidate.head_branch != head_branch:
                continue
            if not candidate.marker_present:
                continue
            if not self._authored_by_agent(candidate):
                continue
            matching.append(candidate)
        for candidate in matching:
            if candidate.state == "open":
                return candidate
        return matching[0] if matching else None

    _AUTO_MERGE_METHODS = {"merge": "MERGE", "squash": "SQUASH", "rebase": "REBASE"}
    """The `with.method` spelling to GitHub's GraphQL enum (§10.9)."""

    _AUTO_MERGE_UNAVAILABLE_HINTS = (
        "auto-merge is not allowed",
        "auto merge is not allowed",
        "not allowed to enable auto merge",
        "pull request is in draft",
        "draft pull request",
        "pull request is closed",
        "pull request is merged",
        "not eligible",
        "no linked branch",
    )
    """GraphQL error-message hints that mean `unavailable`, never `error` (§10.9)."""

    def _graphql(self, query: str, variables: dict[str, object]) -> dict[str, Any]:
        """Run one GraphQL operation; GraphQL `errors` raise (§10.9, §14.4)."""
        response = self._request(
            "POST",
            "/graphql",
            json={"query": query, "variables": variables},
        )
        if response.status_code != 200:
            raise _write_error("POST", "/graphql", response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        errors = payload.get("errors")
        if errors:
            messages = "; ".join(
                str(entry.get("message", entry))
                if isinstance(entry, dict)
                else str(entry)
                for entry in errors
            )
            lowered = messages.lower()
            if any(hint in lowered for hint in self._AUTO_MERGE_UNAVAILABLE_HINTS):
                raise AutoMergeUnavailable(messages)
            raise StepTrackerError(f"POST /graphql returned errors: {messages}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise StepTrackerError("POST /graphql returned no data")
        return data

    @staticmethod
    def _auto_merge_method_from_graphql(value: object) -> str | None:
        """Map GitHub's merge-method enum back to the `with.method` spelling."""
        if value == "MERGE":
            return "merge"
        if value == "SQUASH":
            return "squash"
        if value == "REBASE":
            return "rebase"
        return None

    def fetch_pull_request(self, number: int) -> InputPullRequest | None:
        """Fetch one pull request by number, or ``None`` where absent (§10.9)."""
        response = self._request(
            "GET",
            f"/repos/{self.owner}/{self.repo}/pulls/{number}",
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise _write_error(
                "GET",
                f"/repos/{self.owner}/{self.repo}/pulls/{number}",
                response,
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/pulls/{number} "
                "returned an unexpected body"
            )
        return self._pull_request_from_payload(payload)

    def fetch_base_conflict(self, number: int) -> BaseConflictState:
        payload = self._pull_payload(number)
        raw_mergeable = payload.get("mergeable")
        mergeable: bool | None = None
        if isinstance(raw_mergeable, bool):
            mergeable = raw_mergeable
        raw_state = payload.get("mergeable_state")
        mergeable_state = str(raw_state) if isinstance(raw_state, str) and raw_state else "unknown"
        head = payload.get("head") or {}
        base = payload.get("base") or {}
        head_sha = head.get("sha") if isinstance(head, dict) else None
        base_sha = base.get("sha") if isinstance(base, dict) else None
        return BaseConflictState(
            mergeable=mergeable,
            mergeable_state=mergeable_state,
            head_sha=str(head_sha) if isinstance(head_sha, str) and head_sha else None,
            base_sha=str(base_sha) if isinstance(base_sha, str) and base_sha else None,
        )

    def find_delivery_pull_request(
        self, head_branch: str
    ) -> InputPullRequest | None:
        """Find our delivery pull request for ``head_branch`` (§10.9).

        The Attempt branch names exactly one pull request; the lookup
        filters by the Agent Identity like every other receipt lookup, but
        needs no Attempt Marker — the auto-merge write carries none.
        Open is preferred; a closed or merged pull request is still
        returned so the caller can report `unavailable` or
        `already-enabled` with its number instead of `None`. A closed
        match is re-fetched by number: the list response carries no
        `merged` flag, so only the single pull-request read tells a
        merged pull request apart from a merely closed one.
        """
        response = self._request(
            "GET",
            f"/repos/{self.owner}/{self.repo}/pulls",
            params={
                "head": f"{self.owner}:{head_branch}",
                "state": "all",
                "per_page": _PAGE_SIZE,
                "page": 1,
            },
        )
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/pulls returned "
                f"{response.status_code}: {response.text}"
            )
        batch = response.json()
        items = batch if isinstance(batch, list) else []
        fallback: InputPullRequest | None = None
        for entry in items:
            if not isinstance(entry, dict):
                continue
            candidate = self._pull_request_from_payload(entry)
            if candidate.head_branch != head_branch:
                continue
            if not self._authored_by_agent(candidate):
                continue
            if candidate.state == "open":
                return candidate
            if fallback is None:
                fallback = candidate
        if fallback is None:
            return None
        authoritative = self.fetch_pull_request(fallback.number)
        return authoritative if authoritative is not None else fallback

    def fetch_auto_merge(self, number: int) -> AutoMergeState | None:
        """Read the pull request's native auto-merge state (§10.9, §14.2).

        ``None`` where the pull request has no auto-merge request and is
        not merged; a merged pull request reports ``merged=True``.
        """
        data = self._graphql(
            "query($owner:String!,$repo:String!,$number:Int!){"
            "repository(owner:$owner,name:$repo){"
            "pullRequest(number:$number){"
            "number state merged isDraft headRefOid "
            "autoMergeRequest{mergeMethod}}}}",
            {"owner": self.owner, "repo": self.repo, "number": number},
        )
        repository = data.get("repository")
        if not isinstance(repository, dict):
            return None
        pull = repository.get("pullRequest")
        if pull is None:
            return None
        if not isinstance(pull, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        merged = bool(pull.get("merged", False))
        request = pull.get("autoMergeRequest")
        if not isinstance(request, dict):
            if merged:
                return AutoMergeState(enabled=False, merge_method=None, merged=True)
            return None
        return AutoMergeState(
            enabled=True,
            merge_method=self._auto_merge_method_from_graphql(
                request.get("mergeMethod")
            ),
            merged=merged,
        )

    def enable_auto_merge(
        self, number: int, merge_method: str, *, sha: str | None = None
    ) -> AutoMergeState:
        """Turn on GitHub native auto-merge for the pull request (§10.9).

        ``merge_method`` is `merge` / `squash` / `rebase`. ``sha`` is
        accepted for the shared port and ignored (GitHub's mutation has
        no head pin). Raises :class:`AutoMergeUnavailable` where the
        repository has "Allow auto-merge" off or the pull request is not
        eligible; any other failure is an operational error.
        """
        _ = sha
        graphql_method = self._AUTO_MERGE_METHODS.get(merge_method)
        if graphql_method is None:
            raise AutoMergeUnavailable(
                f"unknown merge method {merge_method!r} "
                "(supported: merge, squash, rebase)"
            )
        current = self.fetch_pull_request(number)
        if current is None:
            raise AutoMergeUnavailable(
                f"pull request #{number} no longer exists"
            )
        if current.merged or current.state == "closed":
            raise AutoMergeUnavailable(
                f"pull request #{number} is already {'merged' if current.merged else 'closed'}"
            )
        if current.draft:
            raise AutoMergeUnavailable(
                f"pull request #{number} is a draft"
            )
        if current.node_id is None:
            raise AutoMergeUnavailable(
                f"pull request #{number} has no node id for auto-merge"
            )
        data = self._graphql(
            "mutation($pullRequestId:ID!,$mergeMethod:PullRequestMergeMethod){"
            "enablePullRequestAutoMerge(input:{pullRequestId:$pullRequestId,"
            "mergeMethod:$mergeMethod}){"
            "pullRequest{number autoMergeRequest{mergeMethod}}}}",
            {"pullRequestId": current.node_id, "mergeMethod": graphql_method},
        )
        mutation = data.get("enablePullRequestAutoMerge")
        if not isinstance(mutation, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        pull = mutation.get("pullRequest")
        if not isinstance(pull, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        request = pull.get("autoMergeRequest")
        method: str | None = merge_method
        if isinstance(request, dict):
            method = (
                self._auto_merge_method_from_graphql(request.get("mergeMethod"))
                or merge_method
            )
        return AutoMergeState(enabled=True, merge_method=method, merged=False)

    def auto_merge_disabled_by_other(self, number: int) -> bool:
        """Whether a non-Agent actor disabled auto-merge (§10.9, ADR 0042).

        Reads the pull-request timeline for ``AUTO_MERGE_DISABLED_EVENT``
        entries and reports whether any entry's actor is not the Agent
        Identity. A disable by the Agent Identity itself, or an entry with
        no human actor (GitHub itself), is not a reversal.
        """
        data = self._graphql(
            "query($owner:String!,$repo:String!,$number:Int!){"
            "repository(owner:$owner,name:$repo){"
            "pullRequest(number:$number){"
            "timelineItems(itemTypes:[AUTO_MERGE_DISABLED_EVENT],first:100){"
            "nodes{__typename ... on AutoMergeDisabledEvent{"
            "actor{login __typename ... on User{id} ... on Bot{id}}"
            "reasonCode}}}}}}",
            {"owner": self.owner, "repo": self.repo, "number": number},
        )
        repository = data.get("repository")
        if not isinstance(repository, dict):
            return False
        pull = repository.get("pullRequest")
        if not isinstance(pull, dict):
            return False
        timeline = pull.get("timelineItems")
        nodes: list[object] = []
        if isinstance(timeline, dict):
            raw_nodes = timeline.get("nodes")
            if isinstance(raw_nodes, list):
                nodes = raw_nodes
        for entry in nodes:
            if not isinstance(entry, dict):
                continue
            actor = entry.get("actor")
            if not isinstance(actor, dict):
                continue
            login = actor.get("login")
            actor_id = actor.get("id")
            login_str = str(login) if isinstance(login, str) else ""
            id_int = int(actor_id) if isinstance(actor_id, int) else None
            if self.agent_id is not None:
                if id_int is not None:
                    if id_int != self.agent_id:
                        return True
                    continue
                if login_str and login_str != self.agent_login:
                    return True
                continue
            if login_str and login_str != self.agent_login:
                return True
        return False

    def list_closing_issue_references(
        self, number: int
    ) -> tuple[ClosingIssueReference, ...]:
        """List this pull request's closing issues per GitHub (§7.4, ADR 0046).

        Reads GraphQL ``closingIssuesReferences`` — GitHub's own closing
        set, including cross-repository references — never a search of
        the body text. A failed read raises StepTrackerError, which the
        linked-issue resolution folds into an absent ``unreadable``.
        """
        data = self._graphql(
            "query($owner:String!,$repo:String!,$number:Int!){"
            "repository(owner:$owner,name:$repo){"
            "pullRequest(number:$number){"
            "closingIssuesReferences(first:100){"
            "nodes{number repository{nameWithOwner}}}"
            "}}}",
            {"owner": self.owner, "repo": self.repo, "number": number},
        )
        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        pull_request = repository.get("pullRequest")
        if not isinstance(pull_request, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        closing = pull_request.get("closingIssuesReferences")
        if not isinstance(closing, dict):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        nodes = closing.get("nodes")
        if not isinstance(nodes, list):
            raise StepTrackerError("POST /graphql returned an unexpected body")
        references: list[ClosingIssueReference] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            raw_number = node.get("number")
            if not isinstance(raw_number, int) or isinstance(raw_number, bool):
                continue
            raw_repo = node.get("repository")
            repo_name = (
                str(raw_repo.get("nameWithOwner") or "")
                if isinstance(raw_repo, dict)
                else ""
            )
            references.append(
                ClosingIssueReference(number=raw_number, repository=repo_name)
            )
        return tuple(references)

    def remove_label(self, number: int, input_type: InputType, label: str) -> None:
        """Remove one label from the input (§15.3).

        Issues and pull requests share the issues label API. A 404 is the
        idempotent absent case.
        """
        _ = input_type
        response = self._request(
            "DELETE",
            f"{self._issue_path(number)}/labels/{quote(label, safe='')}",
        )
        if response.status_code == 200 or is_idempotent_missing(
            response.status_code
        ):
            return
        raise _write_error(
            "DELETE",
            f"{self._issue_path(number)}/labels/{label}",
            response,
        )

    def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
        """List Actions jobs for the Input Head (ADR 0040, §10.10)."""
        runs: list[dict[str, Any]] = []
        page = 1
        while True:
            response = self._request(
                "GET",
                f"/repos/{self.owner}/{self.repo}/actions/runs",
                params={"head_sha": head_sha, "per_page": 100, "page": page},
            )
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET /repos/{self.owner}/{self.repo}/actions/runs returned "
                    f"{response.status_code}: {response.text}"
                )
            payload = response.json()
            batch = payload.get("workflow_runs") if isinstance(payload, dict) else None
            if not isinstance(batch, list):
                raise StepTrackerError(
                    f"GET /repos/{self.owner}/{self.repo}/actions/runs returned "
                    "an unexpected body"
                )
            for entry in batch:
                if isinstance(entry, dict):
                    runs.append(entry)
            if len(batch) < 100:
                break
            page += 1
            if page > 10:
                break
        latest: dict[tuple[str, str], CiActionsJob] = {}
        latest_run: dict[tuple[str, str], int] = {}
        for run in runs:
            run_id = run.get("id")
            workflow_name = str(run.get("name") or run.get("workflow_id") or "")
            run_head = str(run.get("head_sha") or "")
            if not isinstance(run_id, int):
                continue
            if run_head != head_sha:
                continue
            jobs_page = 1
            while True:
                jobs_response = self._request(
                    "GET",
                    f"/repos/{self.owner}/{self.repo}/actions/runs/{run_id}/jobs",
                    params={"per_page": 100, "page": jobs_page},
                )
                if jobs_response.status_code != 200:
                    raise StepTrackerError(
                        "GET /repos/"
                        f"{self.owner}/{self.repo}/actions/runs/{run_id}/jobs returned "
                        f"{jobs_response.status_code}: {jobs_response.text}"
                    )
                jobs_payload = jobs_response.json()
                jobs_batch = (
                    jobs_payload.get("jobs") if isinstance(jobs_payload, dict) else None
                )
                if not isinstance(jobs_batch, list):
                    raise StepTrackerError(
                        "GET /repos/"
                        f"{self.owner}/{self.repo}/actions/runs/{run_id}/jobs returned "
                        "an unexpected body"
                    )
                for job in jobs_batch:
                    if not isinstance(job, dict):
                        continue
                    job_id = job.get("id")
                    job_name = str(job.get("name") or "")
                    if not isinstance(job_id, int) or not job_name:
                        continue
                    key = (workflow_name, job_name)
                    # Latest run wins: higher run id supersedes the earlier run
                    # of the same (workflow name, job name) check.
                    if key in latest_run and run_id <= latest_run[key]:
                        continue
                    status = str(job.get("status") or "")
                    conclusion = job.get("conclusion")
                    latest[key] = CiActionsJob(
                        job_id=job_id,
                        run_id=run_id,
                        workflow_name=workflow_name,
                        job_name=job_name,
                        status=status,
                        conclusion=str(conclusion) if isinstance(conclusion, str) else None,
                        head_sha=head_sha,
                        details_url=str(job.get("html_url") or ""),
                    )
                    latest_run[key] = run_id
                if len(jobs_batch) < 100:
                    break
                jobs_page += 1
                if jobs_page > 10:
                    break
        return list(latest.values())

    def list_ci_commit_statuses(self, head_sha: str) -> list[CiCommitStatus]:
        """List commit statuses for the Input Head (ADR 0040, §10.10)."""
        statuses: list[CiCommitStatus] = []
        page = 1
        while True:
            response = self._request(
                "GET",
                f"/repos/{self.owner}/{self.repo}/commits/{head_sha}/statuses",
                params={"per_page": 100, "page": page},
            )
            if response.status_code != 200:
                raise StepTrackerError(
                    f"GET /repos/{self.owner}/{self.repo}/commits/{head_sha}/statuses "
                    f"returned {response.status_code}: {response.text}"
                )
            batch = response.json()
            if not isinstance(batch, list):
                raise StepTrackerError(
                    f"GET /repos/{self.owner}/{self.repo}/commits/{head_sha}/statuses "
                    "returned an unexpected body"
                )
            for entry in batch:
                if not isinstance(entry, dict):
                    continue
                context = entry.get("context")
                state = entry.get("state")
                if not isinstance(context, str) or not context:
                    continue
                if not isinstance(state, str) or not state:
                    continue
                raw_id = entry.get("id")
                description = entry.get("description")
                statuses.append(
                    CiCommitStatus(
                        context=context,
                        state=state,
                        description=str(description) if isinstance(description, str) else None,
                        target_url=str(entry.get("target_url") or ""),
                        head_sha=head_sha,
                        status_id=raw_id if isinstance(raw_id, int) else None,
                    )
                )
            if len(batch) < 100:
                break
            page += 1
            if page > 10:
                break
        # Latest per context wins: the statuses API returns newest first,
        # so keep the first entry per context.
        seen: set[str] = set()
        deduped: list[CiCommitStatus] = []
        for entry in statuses:
            if entry.context in seen:
                continue
            seen.add(entry.context)
            deduped.append(entry)
        return deduped

    def fetch_ci_job_log(self, job_id: int) -> str:
        """Fetch one Actions job log as text (ADR 0040, §10.10)."""
        response = self._request(
            "GET", f"/repos/{self.owner}/{self.repo}/actions/jobs/{job_id}/logs"
        )
        if response.status_code != 200:
            raise StepTrackerError(
                f"GET /repos/{self.owner}/{self.repo}/actions/jobs/{job_id}/logs "
                f"returned {response.status_code}: {response.text}"
            )
        return response.text or ""

    def add_labels(
        self, number: int, input_type: InputType, labels: tuple[str, ...]
    ) -> None:
        """Apply end labels declared for the Terminal Outcome (§15.3)."""
        _ = input_type
        if not labels:
            return
        response = self._request(
            "POST",
            f"{self._issue_path(number)}/labels",
            json={"labels": list(labels)},
        )
        if response.status_code != 200:
            raise _write_error(
                "POST", f"{self._issue_path(number)}/labels", response
            )


def make_step_tracker(
    *,
    owner: str,
    repo: str,
    token: str,
    agent_login: str,
    agent_id: int | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> GitHubStepTracker:
    """Build the production step tracker for the Agent Identity (§5, §14, §18).

    The adapter owns the concrete client: core startup and the port
    factory pass the token, never the client type. No configuration can
    select a fake: production always builds this one.
    """
    return GitHubStepTracker(
        owner=owner,
        repo=repo,
        client=GitHubClient(token, base_url=base_url),
        agent_login=agent_login,
        agent_id=agent_id,
    )


def probe_ci_status_permissions(
    *,
    owner: str,
    repo: str,
    token: str,
    base_branch: str = "main",
    base_url: str = DEFAULT_BASE_URL,
) -> None:
    """Probe the two conditional CI Status permissions (ADR 0040, §4.1, §18).

    When any declared Workflow uses ``read-ci-status`` or ``input.ci-status``,
    startup makes one read with each permission: an Actions read and a
    commit-statuses read. A 403 is a Startup Refusal naming the missing
    permission. This is the first startup check depending on which
    operations the Workflows use.
    """
    from coding_agent.github.errors import PermissionRefusal
    from coding_agent.identity.startup import StartupCheckFailed

    client = GitHubClient(token, base_url=base_url)
    try:
        response = client.get(
            f"/repos/{owner}/{repo}/actions/runs", params={"per_page": 1, "page": 1}
        )
    except PermissionRefusal as exc:
        raise StartupCheckFailed(
            "GET /repos/{owner}/{repo}/actions/runs returned 403: "
            "the token needs `Actions: read` for `read-ci-status`/`ci-status`"
        ) from exc
    except Exception:
        # Any other transport outcome is not a permission refusal: the
        # operation itself will surface it fail-closed at selection.
        response = None
    if response is not None and response.status_code == 403:
        raise StartupCheckFailed(
            "GET /repos/{owner}/{repo}/actions/runs returned 403: "
            "the token needs `Actions: read` for `read-ci-status`/`ci-status`"
        )
    try:
        status_response = client.get(
            f"/repos/{owner}/{repo}/commits/{base_branch}/status",
            params={"per_page": 1},
        )
    except PermissionRefusal as exc:
        raise StartupCheckFailed(
            "GET /repos/{owner}/{repo}/commits/{ref}/status returned 403: "
            "the token needs `Commit statuses: read` for `read-ci-status`/`ci-status`"
        ) from exc
    except Exception:
        return
    if status_response is not None and status_response.status_code == 403:
        raise StartupCheckFailed(
            "GET /repos/{owner}/{repo}/commits/{ref}/status returned 403: "
            "the token needs `Commit statuses: read` for `read-ci-status`/`ci-status`"
        )


def run_startup_checks(
    token: str,
    owner: str,
    repo: str,
    *,
    rate_limit_minimum: int | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> StartupCheckResult:
    """Run every non-mutating check contract §18 "Worker startup" requires.

    Adapter-owned: the token-shape assertion, the identity resolution, the
    rate-limit headroom read and the push-permission probe all live
    GitHub-side. Raises :class:`StartupCheckFailed` or
    :class:`TokenRejected` from the identity layer — never a GitHub type
    core must name.
    """
    from coding_agent.identity.startup import (
        DEFAULT_RATE_LIMIT_MINIMUM,
    )
    from coding_agent.identity.startup import (
        run_startup_checks as _identity_startup_checks,
    )

    return _identity_startup_checks(
        GitHubClient(token, base_url=base_url),
        token,
        owner,
        repo,
        rate_limit_minimum=(
            DEFAULT_RATE_LIMIT_MINIMUM
            if rate_limit_minimum is None
            else rate_limit_minimum
        ),
    )


def read_text_at_revision(
    *,
    token: str,
    owner: str,
    repo: str,
    path: str,
    ref: str,
    base_url: str = DEFAULT_BASE_URL,
) -> str:
    """Read a text file at a revision through the Contents API (§10.2).

    The deferred project-profile read: the bytes at ``path`` as committed
    at ``ref``, decoded as UTF-8. Raises :class:`InputNotFound` where the
    path is absent at that revision and :class:`InputError` where the read
    otherwise fails. The Contents response shape and its base64 decoding
    are adapter-side; the caller maps the neutral errors to its own
    refusal. Mirrors the previously raw read: no retry classification, so
    a 401 reads as a failed read, never a halt.
    """
    client = GitHubClient(token, base_url=base_url)
    api_path = f"/repos/{owner}/{repo}/contents/{path}?ref={ref}"
    try:
        response = client.get(api_path)
    except requests.RequestException as exc:
        raise InputError(
            "GET", api_path, 0, reason="read-failed", failure_class="github"
        ) from exc
    if response.status_code == 404:
        raise InputNotFound("GET", api_path)
    if response.status_code != 200:
        raise InputError(
            "GET",
            api_path,
            response.status_code,
            reason="read-failed",
            failure_class="github",
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise InputError(
            "GET", api_path, 200, reason="bad-body", failure_class="github"
        ) from exc
    content = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(content, str):
        raise InputError(
            "GET", api_path, 200, reason="bad-body", failure_class="github"
        )
    try:
        return base64.b64decode(content).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise InputError(
            "GET", api_path, 200, reason="bad-body", failure_class="github"
        ) from exc


def make_probe_transport(token: str, *, base_url: str = DEFAULT_BASE_URL) -> GitHubClient:
    """Build the narrow HTTP transport the preflight probes need.

    The adapter owns the concrete client: the probes program against a
    structural HTTP surface and never name the client type.
    """
    return GitHubClient(token, base_url=base_url)
