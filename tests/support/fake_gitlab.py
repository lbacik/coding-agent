"""A stateful in-memory GitLab Self-Managed API fake for tracker tests.

The fake serves the slice of the GitLab REST API the issue tracker and
the merge-request code host read and write: issues, notes, resource
label events, issue links, users and merge requests, with ``page`` /
``per_page`` pagination on every listing except issue links, which
GitLab returns unpaginated in one response. It is a test double at the
HTTP boundary only: the adapters run their real request, classification
and payload code against it.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

AGENT_ID = 1001
AGENT_LOGIN = "coding-agent"
HUMAN_ID = 7
HUMAN_LOGIN = "human"
BOT_ID = 4321

PROJECT_ID = 77
PROJECT_PATH = "group/project"
INSTANCE_URL = "https://gitlab.example.test"


@dataclass
class FakeGitLabResponse:
    """One HTTP response as the adapters read it."""

    status_code: int
    payload: Any
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return str(self.payload)

    @property
    def content(self) -> bytes:
        if isinstance(self.payload, bytes):
            return self.payload
        if isinstance(self.payload, str):
            return self.payload.encode("utf-8")
        return json.dumps(self.payload).encode("utf-8")

    def json(self) -> Any:
        return self.payload


def _page(
    entries: list[Any], query: dict[str, str]
) -> FakeGitLabResponse:
    """One ``page``/``per_page`` slice of ``entries``."""
    page = int(query.get("page", "1"))
    per_page = int(query.get("per_page", "100"))
    start = (page - 1) * per_page
    return FakeGitLabResponse(200, entries[start : start + per_page])


GHOST_ID = 556
"""GitLab's Ghost User: an internal account that a lookup reports as ``bot: false``."""


def user_payload(user_id: int, username: str, *, bot: bool | None = False) -> dict[str, Any]:
    """One GitLab user record; ``bot=None`` omits the ``bot`` field entirely."""
    payload: dict[str, Any] = {"id": user_id, "username": username}
    if bot is not None:
        payload["bot"] = bot
    return payload


@dataclass
class FakeGitLabClient:
    """The GitLab API over in-memory dicts, with forced-failure injection."""

    project_id: int = PROJECT_ID
    project_path: str = PROJECT_PATH
    instance_url: str = INSTANCE_URL
    default_branch: str = "main"
    issues_enabled: bool = True
    project_access_level: int = 40
    autoclose_referenced_issues: bool = True
    users: dict[int, dict[str, Any]] = field(default_factory=dict)
    internal_user_ids: set[int] = field(default_factory=set)
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    notes: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    mr_notes: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    """Merge-request notes, kept apart from issue notes (#945)."""
    label_events: dict[int, list[Any]] = field(default_factory=dict)
    mr_label_events: dict[int, list[Any]] = field(default_factory=dict)
    closing_issues: dict[int, list[Any]] = field(default_factory=dict)
    """Per-MR ``closes_issues`` entries, mirroring ``mr_label_events``."""
    links: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    merge_requests: dict[int, dict[str, Any]] = field(default_factory=dict)
    mr_blocks: dict[int, list[Any]] = field(default_factory=dict)
    mr_blocks_enabled: bool = True
    """False simulates a CE instance without the Enterprise ``/blocks`` route (#965)."""
    pipelines: list[dict[str, Any]] = field(default_factory=list)
    """Pipeline rows served by the CI list endpoint, mutable per test."""
    pipeline_jobs: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    """Pipeline id → job rows served by the pipeline-jobs endpoint."""
    pipeline_bridges: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    """Pipeline id → bridge rows served by the pipeline-bridges endpoint."""
    commit_statuses: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    """Head SHA → external commit-status rows for that exact SHA."""
    branches: dict[str, str] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    forced: dict[tuple[str, str], tuple[int, dict[str, str]]] = field(
        default_factory=dict
    )
    malformed_prefixes: set[str] = field(default_factory=set)
    _next_note_id: int = 510
    _next_mr_iid: int = 102
    mr_sha: str = "f" * 40
    max_note_body_chars: int | None = None
    """Optional simulated note-body size limit (#995).

    ``None`` imposes no limit (the fake's default, as before). When set,
    a note POST whose body is longer is rejected with a 400 and stores
    nothing — the host size-rejection case the v2 record's fail-closed
    behaviour is tested against; the real GitLab limit is unverified."""

    # -- transport -----------------------------------------------------

    def _oversized_note(self, body: dict[str, Any]) -> FakeGitLabResponse | None:
        """The simulated size-limit rejection for a note POST, if any (#995)."""
        if (
            self.max_note_body_chars is not None
            and len(str(body.get("body", ""))) > self.max_note_body_chars
        ):
            return FakeGitLabResponse(400, {"message": "body too large"})
        return None

    def _forced_response(
        self, method: str, path: str
    ) -> FakeGitLabResponse | None:
        for (forced_method, prefix), (status, headers) in self.forced.items():
            if method == forced_method and path.startswith(prefix):
                return FakeGitLabResponse(status, {"message": "forced"}, dict(headers))
        return None

    def get(self, path: str, **kwargs: Any) -> FakeGitLabResponse:
        return self.request("GET", path, **kwargs)

    def request(
        self, method: str, path: str, **kwargs: Any
    ) -> FakeGitLabResponse:
        _ = kwargs.pop("headers", None)
        params = kwargs.pop("params", None)
        if params:
            separator = "&" if "?" in path else "?"
            path = f"{path}{separator}{urllib.parse.urlencode(params, doseq=True)}"
        self.calls.append(f"{method} {path}")
        forced = self._forced_response(method, path)
        if forced is not None:
            return forced
        if method == "GET" and any(
            path.startswith(prefix) for prefix in self.malformed_prefixes
        ):
            return FakeGitLabResponse(200, {"not": "a list"})
        base, _, raw_query = path.partition("?")
        query = dict(urllib.parse.parse_qsl(raw_query))
        body = kwargs.get("json") or {}
        segments = [part for part in base.split("/") if part]

        if base == "/user":
            agent = self.users.get(AGENT_ID)
            return FakeGitLabResponse(200, dict(agent) if agent else {})
        if segments[:1] == ["users"] and len(segments) == 2 and method == "GET":
            user_id = int(segments[1])
            user = self.users.get(user_id)
            if user is None:
                return FakeGitLabResponse(404, {"message": "404 User Not Found"})
            return FakeGitLabResponse(200, dict(user))
        if segments[:1] == ["users"] and method == "GET":
            username = query.get("username", "")
            found = [
                dict(user)
                for user in self.users.values()
                if user.get("username") == username
                and not (
                    query.get("exclude_internal") == "true"
                    and user.get("id") in self.internal_user_ids
                )
            ]
            return _page(found, query)
        if segments[:1] == ["projects"] and len(segments) == 2 and method == "GET":
            segment = urllib.parse.unquote(segments[1])
            if segment in (str(self.project_id), self.project_path):
                return FakeGitLabResponse(200, self.project_payload())
            return FakeGitLabResponse(404, {"message": "404 Project Not Found"})
        if segments[:2] == ["projects", str(self.project_id)]:
            return self._project_request(method, segments, query, body)
        return FakeGitLabResponse(404, {"message": "404 Not Found"})

    def project_payload(self) -> dict[str, Any]:
        """The ``GET /projects/:id`` (or by-path) payload startup reads."""
        return {
            "id": self.project_id,
            "path_with_namespace": self.project_path,
            "http_url_to_repo": f"{self.instance_url}/{self.project_path}.git",
            "default_branch": self.default_branch,
            "issues_enabled": self.issues_enabled,
            "autoclose_referenced_issues": self.autoclose_referenced_issues,
            "permissions": {
                "project_access": {"access_level": self.project_access_level},
                "group_access": None,
            },
        }

    # -- project-scoped API --------------------------------------------

    def _project_request(
        self,
        method: str,
        segments: list[str],
        query: dict[str, str],
        body: dict[str, Any],
    ) -> FakeGitLabResponse:
        rest = segments[2:]
        if not rest and method == "GET":
            return FakeGitLabResponse(200, self.project_payload())
        if rest[:1] == ["issues"]:
            return self._issues_request(method, rest, query, body)
        if rest[:1] == ["merge_requests"]:
            return self._merge_requests_request(method, rest, query, body)
        if rest[:1] == ["pipelines"] and method == "GET":
            return self._pipelines_request(rest, query)
        if rest[:2] == ["repository", "commits"] and method == "GET":
            return self._commit_statuses_request(rest, query)
        if rest[:1] == ["jobs"] and method == "GET":
            # A job trace read; an absent job reads as an empty trace.
            return FakeGitLabResponse(200, "trace")
        if rest[:2] == ["repository", "branches"] and method == "GET":
            branch = urllib.parse.unquote("/".join(rest[2:]))
            sha = self.branches.get(branch)
            if sha is None:
                return FakeGitLabResponse(404, {"message": "404 Branch Not Found"})
            return FakeGitLabResponse(
                200, {"name": branch, "commit": {"id": sha}}
            )
        return FakeGitLabResponse(404, {"message": "404 Not Found"})

    def _pipelines_request(
        self, rest: list[str], query: dict[str, str]
    ) -> FakeGitLabResponse:
        """Pipelines list and per-pipeline jobs (#948, ADR 0050).

        ``source=parent_pipeline`` reads only child pipelines; any
        other read excludes them, mirroring the scripted fakes in
        ``test_ci_status``. A ``sha`` filter keeps only that head.
        """
        if len(rest) == 1:
            entries = [dict(pipeline) for pipeline in self.pipelines]
            if query.get("source") == "parent_pipeline":
                entries = [
                    e for e in entries if e.get("source") == "parent_pipeline"
                ]
            else:
                entries = [
                    e for e in entries if e.get("source") != "parent_pipeline"
                ]
            sha = query.get("sha")
            if sha:
                entries = [e for e in entries if e.get("sha") == sha]
            return _page(entries, query)
        pipeline_id = int(rest[1])
        if len(rest) == 3 and rest[2] == "jobs":
            return _page(
                [dict(job) for job in self.pipeline_jobs.get(pipeline_id, [])],
                query,
            )
        if len(rest) == 3 and rest[2] == "bridges":
            return _page(
                [dict(bridge) for bridge in self.pipeline_bridges.get(pipeline_id, [])],
                query,
            )
        return FakeGitLabResponse(404, {"message": "404 Pipeline Not Found"})

    def _commit_statuses_request(
        self, rest: list[str], query: dict[str, str]
    ) -> FakeGitLabResponse:
        """External commit statuses for one exact SHA (#948, ADR 0050)."""
        if len(rest) == 4 and rest[3] == "statuses":
            sha = urllib.parse.unquote(rest[2])
            return _page(
                [dict(row) for row in self.commit_statuses.get(sha, [])], query
            )
        return FakeGitLabResponse(404, {"message": "404 Commit Not Found"})

    def _issues_request(
        self,
        method: str,
        rest: list[str],
        query: dict[str, str],
        body: dict[str, Any],
    ) -> FakeGitLabResponse:
        if len(rest) == 1:
            if method != "GET":
                return FakeGitLabResponse(405, {})
            entries = [dict(issue) for issue in self.issues.values()]
            state = query.get("state")
            if state:
                entries = [e for e in entries if e.get("state") == state]
            labels = query.get("labels")
            if labels:
                wanted = labels.split(",")
                entries = [
                    e
                    for e in entries
                    if all(w in (e.get("labels") or []) for w in wanted)
                ]
            return _page(entries, query)
        iid = int(rest[1])
        issue = self.issues.get(iid)
        if issue is None:
            return FakeGitLabResponse(404, {"message": "404 Issue Not Found"})
        if len(rest) == 2:
            if method == "GET":
                return FakeGitLabResponse(200, dict(issue))
            if method == "PUT":
                return FakeGitLabResponse(200, self._apply_issue_update(issue, body))
            return FakeGitLabResponse(405, {})
        if rest[2] == "notes":
            return self._notes_request(method, iid, rest, query, body)
        if rest[2] == "resource_label_events" and method == "GET":
            return _page(list(self.label_events.get(iid, [])), query)
        if rest[2] == "links" and method == "GET":
            # GitLab's links endpoint is not paginated: it ignores
            # ``page``/``per_page`` and returns every link at once.
            return FakeGitLabResponse(200, list(self.links.get(iid, [])))
        return FakeGitLabResponse(404, {"message": "404 Not Found"})

    def _apply_issue_update(
        self, issue: dict[str, Any], body: dict[str, Any]
    ) -> dict[str, Any]:
        """Apply one issue update the way GitLab's replace semantics do."""
        if "assignee_ids" in body:
            assignees: list[dict[str, Any]] = []
            for user_id in body["assignee_ids"] or []:
                known = self.users.get(int(user_id))
                if known is not None:
                    assignees.append(
                        {"id": known["id"], "username": known.get("username", "")}
                    )
                else:
                    assignees.append({"id": int(user_id), "username": str(user_id)})
            issue["assignees"] = assignees
        if "labels" in body:
            raw = body["labels"]
            if isinstance(raw, str):
                issue["labels"] = [n for n in raw.split(",") if n]
            elif isinstance(raw, list):
                issue["labels"] = [str(n) for n in raw]
        if "add_labels" in body:
            added = body["add_labels"]
            names = added.split(",") if isinstance(added, str) else list(added)
            for name in names:
                if name and name not in issue["labels"]:
                    issue["labels"].append(name)
        if "remove_labels" in body:
            removed = body["remove_labels"]
            names = removed.split(",") if isinstance(removed, str) else list(removed)
            issue["labels"] = [n for n in issue["labels"] if n not in names]
        return dict(issue)

    def _notes_request(
        self,
        method: str,
        iid: int,
        rest: list[str],
        query: dict[str, str],
        body: dict[str, Any],
    ) -> FakeGitLabResponse:
        notes = self.notes.setdefault(iid, [])
        if len(rest) == 3:
            if method == "GET":
                # GitLab's defaults: ``order_by=created_at``, ``sort=desc``.
                order_by = query.get("order_by", "created_at")
                if order_by not in ("created_at", "updated_at"):
                    order_by = "created_at"
                ordered = sorted(
                    (dict(note) for note in notes),
                    key=lambda note: str(note.get(order_by) or ""),
                    reverse=query.get("sort", "desc") != "asc",
                )
                return _page(ordered, query)
            if method == "POST":
                too_large = self._oversized_note(body)
                if too_large is not None:
                    return too_large
                note = {
                    "id": self._next_note_id,
                    "body": body.get("body", ""),
                    "author": {
                        "id": AGENT_ID,
                        "username": self.users.get(AGENT_ID, {}).get(
                            "username", AGENT_LOGIN
                        ),
                    },
                    "system": False,
                    "created_at": "2026-10-02T00:00:00Z",
                    "updated_at": "2026-10-02T00:00:00Z",
                }
                self._next_note_id += 1
                notes.append(note)
                return FakeGitLabResponse(201, dict(note))
            return FakeGitLabResponse(405, {})
        note_id = int(rest[3])
        if method == "DELETE":
            for index, note in enumerate(notes):
                if note.get("id") == note_id:
                    del notes[index]
                    return FakeGitLabResponse(204, {})
            return FakeGitLabResponse(404, {"message": "404 Note Not Found"})
        return FakeGitLabResponse(405, {})

    def _mr_notes_request(
        self,
        method: str,
        iid: int,
        rest: list[str],
        query: dict[str, str],
        body: dict[str, Any],
    ) -> FakeGitLabResponse:
        """MR notes (#945): list/create/delete scoped by the MR iid."""
        notes = self.mr_notes.setdefault(iid, [])
        if len(rest) == 3:
            if method == "GET":
                order_by = query.get("order_by", "created_at")
                if order_by not in ("created_at", "updated_at"):
                    order_by = "created_at"
                ordered = sorted(
                    (dict(note) for note in notes),
                    key=lambda note: str(note.get(order_by) or ""),
                    reverse=query.get("sort", "desc") != "asc",
                )
                return _page(ordered, query)
            if method == "POST":
                too_large = self._oversized_note(body)
                if too_large is not None:
                    return too_large
                note = {
                    "id": self._next_note_id,
                    "body": body.get("body", ""),
                    "author": {
                        "id": AGENT_ID,
                        "username": self.users.get(AGENT_ID, {}).get(
                            "username", AGENT_LOGIN
                        ),
                    },
                    "system": False,
                    "created_at": "2026-10-02T00:00:00Z",
                    "updated_at": "2026-10-02T00:00:00Z",
                }
                self._next_note_id += 1
                notes.append(note)
                return FakeGitLabResponse(201, dict(note))
            return FakeGitLabResponse(405, {})
        note_id = int(rest[3])
        if method == "DELETE":
            for index, note in enumerate(notes):
                if note.get("id") == note_id:
                    del notes[index]
                    return FakeGitLabResponse(204, {})
            return FakeGitLabResponse(404, {"message": "404 Note Not Found"})
        return FakeGitLabResponse(405, {})

    def _merge_requests_request(
        self,
        method: str,
        rest: list[str],
        query: dict[str, str],
        body: dict[str, Any],
    ) -> FakeGitLabResponse:
        if len(rest) == 1:
            if method == "GET":
                entries = [dict(mr) for mr in self.merge_requests.values()]
                branch = query.get("source_branch")
                if branch:
                    entries = [
                        e for e in entries if e.get("source_branch") == branch
                    ]
                state = query.get("state")
                if state == "opened":
                    entries = [e for e in entries if e.get("state") == "opened"]
                return _page(entries, query)
            if method == "POST":
                iid = self._next_mr_iid
                self._next_mr_iid += 1
                title = str(body.get("title", ""))
                mr: dict[str, Any] = {
                    "iid": iid,
                    "id": 2000 + iid,
                    "project_id": self.project_id,
                    "source_project_id": self.project_id,
                    "target_project_id": self.project_id,
                    "source_branch": body.get("source_branch"),
                    "target_branch": body.get("target_branch"),
                    "title": title,
                    "description": body.get("description", ""),
                    "state": "opened",
                    "author": {"id": AGENT_ID, "username": AGENT_LOGIN},
                    "sha": self.mr_sha,
                    "created_at": "2026-10-03T00:00:00Z",
                    "labels": [],
                    "assignees": [],
                    "draft": title.startswith("Draft:"),
                    "work_in_progress": False,
                    "detailed_merge_status": "mergeable",
                    "has_conflicts": False,
                }
                self.merge_requests[iid] = mr
                return FakeGitLabResponse(201, dict(mr))
            return FakeGitLabResponse(405, {})
        iid = int(rest[1])
        existing: dict[str, Any] | None = self.merge_requests.get(iid)
        if existing is None:
            return FakeGitLabResponse(404, {"message": "404 MR Not Found"})
        if len(rest) == 2 and method == "GET":
            return FakeGitLabResponse(200, dict(existing))
        if len(rest) == 2 and method == "PUT":
            return FakeGitLabResponse(200, self._apply_issue_update(existing, body))
        if rest[2] == "blocks" and method == "GET":
            if not self.mr_blocks_enabled:
                return FakeGitLabResponse(404, {"error": "404 Not Found"})
            return _page(list(self.mr_blocks.get(iid, [])), query)
        if rest[2] == "notes":
            return self._mr_notes_request(method, iid, rest, query, body)
        if rest[2] == "resource_label_events" and method == "GET":
            return _page(list(self.mr_label_events.get(iid, [])), query)
        if rest[2] == "closes_issues" and method == "GET":
            return FakeGitLabResponse(200, list(self.closing_issues.get(iid, [])))
        if rest[2] == "discussions":
            if method == "GET":
                return _page(list(self.notes.get(iid, [])), query)
            if method == "POST":
                too_large = self._oversized_note(body)
                if too_large is not None:
                    return too_large
                note = {
                    "id": self._next_note_id,
                    "body": body.get("body", ""),
                    "author": {"id": AGENT_ID, "username": AGENT_LOGIN},
                    "created_at": "2026-10-02T00:00:00Z",
                }
                self._next_note_id += 1
                self.notes.setdefault(iid, []).append(note)
                return FakeGitLabResponse(201, dict(note))
        if rest[2] == "merge" and method == "PUT":
            return FakeGitLabResponse(200, dict(existing))
        return FakeGitLabResponse(405, {})


def seeded_gitlab_client() -> FakeGitLabClient:
    """One GitLab project seeded for the shared tracker contract suite."""
    from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker

    client = FakeGitLabClient()
    client.users = {
        AGENT_ID: user_payload(AGENT_ID, AGENT_LOGIN),
        HUMAN_ID: user_payload(HUMAN_ID, HUMAN_LOGIN),
        BOT_ID: user_payload(BOT_ID, "some-bot", bot=True),
        555: user_payload(555, "ghosty", bot=None),
        GHOST_ID: user_payload(GHOST_ID, "ghost"),
    }
    client.internal_user_ids = {GHOST_ID}
    rendered = format_attempt_marker(
        AttemptMarker(
            attempt="implement#30/1",
            kind="claim",
            step="",
            execution_number=0,
            ordinal=1,
        )
    )
    client.issues = {
        30: {
            "iid": 30,
            "id": 3000,
            "project_id": PROJECT_ID,
            "title": "a title",
            "description": "a body",
            "state": "opened",
            "labels": ["agent:implement"],
            "assignees": [
                {"id": HUMAN_ID, "username": HUMAN_LOGIN},
                {"id": AGENT_ID, "username": AGENT_LOGIN},
            ],
            "author": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
            "created_at": "2026-10-01T00:00:00Z",
        },
    }
    client.notes = {
        30: [
            {
                "id": 500,
                "body": rendered,
                "author": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
                "system": False,
                "created_at": "2026-10-01T00:00:00Z",
                "updated_at": "2026-10-01T00:00:00Z",
            },
            {
                "id": 501,
                "body": rendered,
                "author": {"id": AGENT_ID, "username": AGENT_LOGIN},
                "system": False,
                "created_at": "2026-10-01T00:01:00Z",
                "updated_at": "2026-10-01T00:01:00Z",
            },
            {
                "id": 502,
                "body": "a system note",
                "author": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
                "system": True,
                "created_at": "2026-10-01T00:02:00Z",
                "updated_at": "2026-10-01T00:02:00Z",
            },
        ]
    }
    client.label_events = {
        30: [
            {
                "id": 1,
                "action": "add",
                "label": {"name": "agent:implement"},
                "user": {"id": BOT_ID, "username": "some-bot"},
                "created_at": "2026-09-01T00:00:00Z",
            },
            {
                "id": 2,
                "action": "remove",
                "label": {"name": "agent:implement"},
                "user": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
                "created_at": "2026-09-15T00:00:00Z",
            },
            {
                "id": 3,
                "action": "add",
                "label": {"name": "agent:implement"},
                "user": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
                "created_at": "2026-10-01T00:00:00Z",
            },
        ]
    }
    client.links = {30: []}
    client.merge_requests = {
        31: {
            "iid": 31,
            "id": 3031,
            "project_id": PROJECT_ID,
            "source_project_id": PROJECT_ID,
            "target_project_id": PROJECT_ID,
            "source_branch": "feature",
            "target_branch": "main",
            "title": "a pull title",
            "description": "a pull body",
            "state": "opened",
            "author": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
            "sha": "h" * 40,
            "created_at": "2026-10-02T00:00:00Z",
            "labels": ["agent:review"],
            "assignees": [],
            "draft": False,
            "work_in_progress": False,
            "detailed_merge_status": "mergeable",
            "has_conflicts": False,
        }
    }
    client.branches = {"main": "t" * 40}
    return client


def make_gitlab_tracker(
    client: FakeGitLabClient, *, description_blockers: bool = False
) -> Any:
    """The GitLab issue tracker over ``client`` with no real sleeping."""
    from coding_agent.inputs.gitlab_tracker import GitLabTracker

    return GitLabTracker(
        project_path=PROJECT_PATH,
        project_id=PROJECT_ID,
        instance_url=INSTANCE_URL,
        client=client,  # type: ignore[arg-type]
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        description_blockers=description_blockers,
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
    )


def make_gitlab_code_host(
    client: FakeGitLabClient, *, mr_dependencies_warning_state: Any = None
) -> Any:
    """The GitLab code host over ``client`` with no real sleeping."""
    from coding_agent.inputs.gitlab_host import (
        GitLabCodeHost,
        MergeRequestDependenciesWarningState,
    )

    return GitLabCodeHost(
        project_path=PROJECT_PATH,
        project_id=PROJECT_ID,
        instance_url=INSTANCE_URL,
        client=client,  # type: ignore[arg-type]
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        base_branch="main",
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
        mr_dependencies_warning_state=(
            mr_dependencies_warning_state
            if mr_dependencies_warning_state is not None
            else MergeRequestDependenciesWarningState()
        ),
    )
