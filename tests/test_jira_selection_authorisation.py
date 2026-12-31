"""Jira Selection Label authorisation with direct label evidence (§5.1).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5.1 (Jira
needs current exact membership in the pinned project plus the complete
ordered ``labels`` changelog ending in an effective addition with a
recorded opaque ``accountId`` and a verified ``atlassian``
``accountType``; no status fallback), §5–§6 (selection and Claim guards
at selection and read-back, zero writes on refusal, read-back release
without an Attempt, label change or terminal comment) and §14/§16
(provider failures retry, restart settles recorded intents by marker).

Row ids: INP-1 … INP-14, INP-19, INP-20.
"""

from __future__ import annotations

import json as json_module
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    claim_comment_body,
    claim_marker_for,
    recover_unconfirmed_claim,
    release_claim,
    sweep_and_claim,
)
from coding_agent.inputs.errors import InputNotFound, StepTrackerError
from coding_agent.inputs.jira import (
    JiraTracker,
    format_jira_marker,
    jira_label_authorised,
)
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    AgentFacts,
    InputComment,
    InputType,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.jira.client import JiraClient
from coding_agent.ledger.store import RunLedger, step_effect_key

TEST_BASE_URL = "https://jira.test"
PROJECT = "PROJ"
AGENT_LOGIN = "Agent Display"
AGENT_ACCOUNT = "agent-acct-1"
SELECTION_LABEL = "agent:implement"


def _make_tracker(**overrides: Any) -> JiraTracker:
    kwargs: dict[str, Any] = {
        "project": PROJECT,
        "client": JiraClient(
            "jira-token-secret", base_url=TEST_BASE_URL, email="a@t.test"
        ),
        "agent_login": AGENT_LOGIN,
        "account_id": AGENT_ACCOUNT,
        "sleep": lambda _s: None,
        "now": lambda: 0.0,
    }
    kwargs.update(overrides)
    return JiraTracker(**kwargs)


def _user(
    account: str, display: str, account_type: str | None = "atlassian"
) -> dict[str, Any]:
    entry: dict[str, Any] = {"accountId": account, "displayName": display}
    if account_type is not None:
        entry["accountType"] = account_type
    return entry


def _history(
    created: str, author: dict[str, Any], items: list[dict[str, Any]]
) -> dict[str, Any]:
    return {"created": created, "author": author, "items": items}


def _labels_item(from_labels: str | None, to_labels: str | None) -> dict[str, Any]:
    return {"field": "labels", "fromString": from_labels, "toString": to_labels}


def _event(
    account: str,
    display: str,
    account_type: str | None,
    created: str = "2026-10-01T00:00:00.000+0000",
) -> LabeledEvent:
    return LabeledEvent(
        label=SELECTION_LABEL,
        actor_login=display,
        actor_id=None,
        actor_type="User" if account_type == "atlassian" else "Bot",
        created_at=created,
        actor_account_id=account,
        actor_account_type=account_type,
    )


def test_exact_multi_label_matching_is_exact(requests_mock: Any) -> None:
    """A substring label never authorises; only the exact label does."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            _user("human-1", "human"),
            [_labels_item(None, "agent:implement-extra")],
        )
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    assert _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL) is None


def test_revocation_on_removal(requests_mock: Any) -> None:
    """A later removal revokes the earlier addition."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            _user("human-1", "human"),
            [_labels_item(None, SELECTION_LABEL)],
        ),
        _history(
            "2026-10-02T00:00:00.000+0000",
            _user("human-1", "human"),
            [_labels_item(SELECTION_LABEL, None)],
        ),
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    assert _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL) is None


def test_readdition_carries_new_actor_and_time(requests_mock: Any) -> None:
    """A re-addition after removal is a new effective addition."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            _user("human-1", "first"),
            [_labels_item(None, SELECTION_LABEL)],
        ),
        _history(
            "2026-10-02T00:00:00.000+0000",
            _user("human-1", "first"),
            [_labels_item(SELECTION_LABEL, None)],
        ),
        _history(
            "2026-10-03T00:00:00.000+0000",
            _user("human-2", "second"),
            [_labels_item(None, f"other, {SELECTION_LABEL}")],
        ),
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    event = _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL)
    assert event is not None
    assert event.actor_login == "second"
    assert event.actor_account_id == "human-2"
    assert event.created_at == "2026-10-03T00:00:00.000+0000"


def test_unrelated_edits_and_status_are_ignored(requests_mock: Any) -> None:
    """Other labels and status moves never change the effective addition."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            _user("human-1", "human"),
            [_labels_item(None, SELECTION_LABEL)],
        ),
        _history(
            "2026-10-02T00:00:00.000+0000",
            _user("human-2", "mover"),
            [
                _labels_item(SELECTION_LABEL, f"{SELECTION_LABEL}, other"),
                {"field": "status", "fromString": "To Do", "toString": "Done"},
            ],
        ),
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    event = _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL)
    assert event is not None
    assert event.actor_account_id == "human-1"


def test_changelog_pagination_reaches_later_pages(requests_mock: Any) -> None:
    """The complete ordered changelog spans page boundaries."""
    first = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            _user("human-1", "first"),
            [_labels_item(None, SELECTION_LABEL)],
        )
    ]
    second = [
        _history(
            "2026-10-02T00:00:00.000+0000",
            _user("human-1", "first"),
            [_labels_item(SELECTION_LABEL, None)],
        )
    ]

    def _callback(request: Any, context: Any) -> str:
        start = int(request.qs.get("startat", ["0"])[0])
        context.status_code = 200
        if start == 0:
            return json_module.dumps(
                {
                    "key": "PROJ-42",
                    "changelog": {
                        "startAt": 0,
                        "maxResults": 1,
                        "total": 2,
                        "histories": first,
                    },
                }
            )
        return json_module.dumps(
            {
                "key": "PROJ-42",
                "changelog": {
                    "startAt": 1,
                    "maxResults": 1,
                    "total": 2,
                    "histories": second,
                },
            }
        )

    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42", text=_callback
    )
    assert _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL) is None


def test_moved_issue_has_no_effective_addition(requests_mock: Any) -> None:
    """An issue moved outside the pinned project reads as absent evidence."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            _user("human-1", "human"),
            [_labels_item(None, SELECTION_LABEL)],
        )
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "OTHER-7", "changelog": {"histories": histories}},
    )
    assert _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL) is None


def test_fetch_input_moved_issue_refuses_without_failure(
    requests_mock: Any,
) -> None:
    """Moved issues read as closed with no labels; the key mapping holds."""
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={
            "id": "10042",
            "key": "OTHER-7",
            "fields": {
                "summary": "t",
                "description": "b",
                "status": {"statusCategory": {"key": "indeterminate"}},
                "labels": [SELECTION_LABEL],
                "assignee": None,
                "created": "2026-10-01T00:00:00.000+0000",
                "creator": _user("human-1", "human"),
                "reporter": _user("human-1", "human"),
                "project": {"key": "OTHER"},
            },
        },
    )
    read = _make_tracker().fetch_input(42, "issue")
    assert read.number == 42
    assert read.is_open is False
    assert read.labels == ()
    tracker = _make_tracker()
    assert tracker.delivery_reference("42") == "PROJ-42"


def test_missing_account_id_is_unestablished(requests_mock: Any) -> None:
    """An effective addition without an opaque account id refuses."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            {"displayName": "human", "accountType": "atlassian"},
            [_labels_item(None, SELECTION_LABEL)],
        )
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    assert _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL) is None


def test_missing_type_resolves_by_account_id(requests_mock: Any) -> None:
    """A missing changelog type resolves through the user endpoint."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            {"accountId": "human-9", "displayName": "human"},
            [_labels_item(None, SELECTION_LABEL)],
        )
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/user",
        json={"accountId": "human-9", "accountType": "atlassian"},
    )
    event = _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL)
    assert event is not None
    assert event.actor_account_id == "human-9"
    assert event.actor_account_type == "atlassian"


def test_unresolvable_type_is_unestablished(requests_mock: Any) -> None:
    """A type that stays unknown refuses without a provider failure."""
    histories = [
        _history(
            "2026-10-01T00:00:00.000+0000",
            {"accountId": "human-9", "displayName": "human"},
            [_labels_item(None, SELECTION_LABEL)],
        )
    ]
    requests_mock.get(
        f"{TEST_BASE_URL}/rest/api/3/issue/PROJ-42",
        json={"key": "PROJ-42", "changelog": {"histories": histories}},
    )
    requests_mock.get(f"{TEST_BASE_URL}/rest/api/3/user", status_code=404)
    assert _make_tracker().read_labeled_event(42, "issue", SELECTION_LABEL) is None


def test_jira_authorisation_excludes_agent_apps_customers() -> None:
    """Agent, apps, customers and unverifiable actors never authorise."""
    assert (
        jira_label_authorised(
            _event(AGENT_ACCOUNT, AGENT_LOGIN, "atlassian"),
            agent_account_id=AGENT_ACCOUNT,
        )
        is False
    )
    assert (
        jira_label_authorised(
            _event("app-1", "automation", "app"), agent_account_id=AGENT_ACCOUNT
        )
        is False
    )
    assert (
        jira_label_authorised(
            _event("cust-1", "customer", "customer"),
            agent_account_id=AGENT_ACCOUNT,
        )
        is False
    )
    assert (
        jira_label_authorised(None, agent_account_id=AGENT_ACCOUNT) is False
    )
    assert (
        jira_label_authorised(
            _event("human-1", "human", None), agent_account_id=AGENT_ACCOUNT
        )
        is False
    )
    assert (
        jira_label_authorised(
            _event("human-1", "human", "atlassian"),
            agent_account_id=AGENT_ACCOUNT,
        )
        is True
    )


def test_same_display_name_distinguished_by_id() -> None:
    """Two humans sharing a display name are told apart by account id."""
    agent_event = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="Sam",
        actor_id=None,
        actor_type="User",
        created_at="2026-10-01T00:00:00.000+0000",
        actor_account_id=AGENT_ACCOUNT,
        actor_account_type="atlassian",
    )
    other_event = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="Sam",
        actor_id=None,
        actor_type="User",
        created_at="2026-10-01T00:00:00.000+0000",
        actor_account_id="human-2",
        actor_account_type="atlassian",
    )
    assert (
        jira_label_authorised(agent_event, agent_account_id=AGENT_ACCOUNT)
        is False
    )
    # An eligible second human needs no Worker allowlist.
    assert (
        jira_label_authorised(other_event, agent_account_id=AGENT_ACCOUNT)
        is True
    )


@dataclass
class _FakeCodeHost:
    base_tip: str = "b" * 40
    calls: list[str] = field(default_factory=list)

    def fetch_base_tip(self, base_branch: str) -> str:
        _ = base_branch
        self.calls.append("fetch_base_tip")
        return self.base_tip

    def list_open_pull_requests(self) -> list[TrackedInput]:
        self.calls.append("list_open_pull_requests")
        return []


@dataclass
class _FakeJiraInputs:
    project: str = PROJECT
    account_id: str = AGENT_ACCOUNT
    agent_login: str = AGENT_LOGIN
    inputs: dict[int, TrackedInput] = field(default_factory=dict)
    labeled: dict[tuple[int, str], LabeledEvent | None] = field(
        default_factory=dict
    )
    comments: list[InputComment] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    fail_labeled_with: BaseException | None = None
    fail_fetch_with: BaseException | None = None
    _next_comment_id: int = 1

    @property
    def agent_id(self) -> None:
        return None

    @property
    def target_repo(self) -> str:
        return self.project

    def format_marker(self, marker: AttemptMarker) -> str:
        return format_jira_marker(marker)

    @property
    def handoff_record_version(self) -> int:
        """The fake writes the v1 record (#995)."""
        return 1

    def fetch_agent_identity(self) -> AgentFacts:
        return AgentFacts(login=self.agent_login, account_id=0)

    def fetch_repository_owner_id(self) -> int:
        raise NotImplementedError("no repository owner on a Jira tracker")

    def list_issue_candidates(self, selection_label: str) -> list[TrackedInput]:
        self.calls.append("list_issue_candidates")
        return sorted(
            (
                held
                for held in self.inputs.values()
                if held.is_open and selection_label in held.labels
            ),
            key=lambda held: (held.created_at, held.number),
        )

    def list_pull_request_candidates(self, selection_label: str) -> list[TrackedInput]:
        _ = selection_label
        self.calls.append("list_pull_request_candidates")
        return []

    def read_labeled_event(
        self, number: int, input_type: InputType, label: str
    ) -> LabeledEvent | None:
        _ = input_type
        self.calls.append("read_labeled_event")
        if self.fail_labeled_with is not None:
            raise self.fail_labeled_with
        return self.labeled.get((number, label))

    def fetch_input(self, number: int, input_type: InputType) -> TrackedInput:
        _ = input_type
        self.calls.append("fetch_input")
        if self.fail_fetch_with is not None:
            raise self.fail_fetch_with
        held = self.inputs.get(number)
        if held is None:
            raise InputNotFound("GET", f"/rest/api/3/issue/{self.project}-{number}")
        return held

    def has_open_blocker(
        self, number: int, input_type: InputType, *, description_blockers: bool = False
    ) -> bool:
        _ = (number, input_type, description_blockers)
        self.calls.append("has_open_blocker")
        return False

    def assign_input(self, number: int, input_type: InputType) -> None:
        _ = input_type
        self.calls.append("assign_input")
        held = self.inputs.get(number)
        if held is not None and self.account_id not in held.assignees:
            self.inputs[number] = TrackedInput(
                number=held.number,
                input_type=held.input_type,
                title=held.title,
                body=held.body,
                is_open=held.is_open,
                labels=held.labels,
                assignees=(*held.assignees, self.account_id),
                created_at=held.created_at,
                author_login=held.author_login,
                author_id=held.author_id,
            )

    def unassign_input(self, number: int, input_type: InputType) -> None:
        _ = input_type
        self.calls.append("unassign_input")
        held = self.inputs.get(number)
        if held is not None:
            self.inputs[number] = TrackedInput(
                number=held.number,
                input_type=held.input_type,
                title=held.title,
                body=held.body,
                is_open=held.is_open,
                labels=held.labels,
                assignees=tuple(
                    entry for entry in held.assignees if entry != self.account_id
                ),
                created_at=held.created_at,
                author_login=held.author_login,
                author_id=held.author_id,
            )

    def list_comments(
        self, number: int, input_type: InputType
    ) -> list[InputComment]:
        _ = (number, input_type)
        self.calls.append("list_comments")
        return list(self.comments)

    def find_comment_by_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> InputComment | None:
        _ = (number, input_type)
        self.calls.append("find_comment_by_marker")
        rendered = self.format_marker(marker)
        for comment in self.comments:
            if rendered in comment.body and comment.author_login == self.agent_login:
                return comment
        return None

    def find_comments_by_body_marker(
        self, number: int, input_type: InputType, marker: AttemptMarker
    ) -> list[InputComment]:
        _ = (number, input_type)
        self.calls.append("find_comments_by_body_marker")
        rendered = self.format_marker(marker)
        return [
            comment
            for comment in self.comments
            if rendered in comment.body and comment.author_login == self.agent_login
        ]

    def delete_comment(
        self, number: int, input_type: InputType, comment_id: int
    ) -> None:
        _ = number, input_type
        self.calls.append("delete_comment")
        self.comments = [
            comment for comment in self.comments if comment.comment_id != comment_id
        ]

    def post_claim_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        _ = (number, input_type, marker)
        self.calls.append("post_claim_comment")
        comment = InputComment(
            comment_id=self._next_comment_id,
            body=body,
            author_login=self.agent_login,
            author_id=None,
            marker_present=True,
        )
        self._next_comment_id += 1
        self.comments.append(comment)
        return comment

    def post_comment(
        self, number: int, input_type: InputType, body: str, marker: AttemptMarker
    ) -> InputComment:
        _ = (number, input_type, marker)
        self.calls.append("post_comment")
        comment = InputComment(
            comment_id=self._next_comment_id,
            body=body,
            author_login=self.agent_login,
            author_id=None,
            marker_present=True,
        )
        self._next_comment_id += 1
        self.comments.append(comment)
        return comment

    def remove_label(self, number: int, input_type: InputType, label: str) -> None:
        _ = (number, input_type, label)
        self.calls.append("remove_label")

    def add_labels(
        self, number: int, input_type: InputType, labels: tuple[str, ...]
    ) -> None:
        _ = (number, input_type, labels)
        self.calls.append("add_labels")


def _jira_issue(
    *,
    number: int = 42,
    labels: tuple[str, ...] = (SELECTION_LABEL,),
    assignees: tuple[str, ...] = (),
    is_open: bool = True,
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title="a title",
        body="a body",
        is_open=is_open,
        labels=labels,
        assignees=assignees,
        created_at="2026-10-01T00:00:00.000+0000",
        author_login="human",
        author_id=None,
    )


def _jira_config(inputs: _FakeJiraInputs) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": "implement"}
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=inputs.agent_login,
        agent_id=None,
        effective_configuration=effective,
    )


def test_jira_selection_refusal_writes_nothing(tmp_path: Path) -> None:
    """An unauthorised Selection Label refuses with zero tracker writes."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.labeled[(42, SELECTION_LABEL)] = _event("app-1", "auto", "app")
    ledger = RunLedger(tmp_path / "ledger.db")
    assert sweep_and_claim(inputs, _FakeCodeHost(), ledger, _jira_config(inputs)) is None  # type: ignore[arg-type]
    assert inputs.calls.count("assign_input") == 0
    assert inputs.calls.count("post_claim_comment") == 0


def test_jira_readback_refusal_releases_without_attempt(tmp_path: Path) -> None:
    """A removal between the reads releases: own comment gone, released held."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.labeled[(42, SELECTION_LABEL)] = _event("human-1", "human", "atlassian")

    def _remove_label(number: int) -> None:
        held = inputs.inputs[number]
        inputs.inputs[number] = TrackedInput(
            number=held.number,
            input_type=held.input_type,
            title=held.title,
            body=held.body,
            is_open=held.is_open,
            labels=(),
            assignees=held.assignees,
            created_at=held.created_at,
            author_login=held.author_login,
            author_id=held.author_id,
        )
        inputs.labeled[(number, SELECTION_LABEL)] = None

    original_assign = inputs.assign_input

    def _assign_and_remove(number: int, input_type: InputType) -> None:
        original_assign(number, input_type)
        _remove_label(number)

    inputs.assign_input = _assign_and_remove  # type: ignore[method-assign]
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = sweep_and_claim(inputs, _FakeCodeHost(), ledger, _jira_config(inputs))  # type: ignore[arg-type]
    assert claimed is None
    record = ledger.get_attempt("implement#42/1")
    assert record is not None
    assert record.state == "released"
    assert inputs.calls.count("post_claim_comment") == 1
    assert inputs.calls.count("delete_comment") == 1
    assert inputs.calls.count("unassign_input") == 1
    assert "remove_label" not in inputs.calls
    assert "post_comment" not in inputs.calls


def test_jira_competing_claim_keeps_assignment(tmp_path: Path) -> None:
    """Another Claim in force keeps the assignment on read-back release."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.labeled[(42, SELECTION_LABEL)] = _event("human-1", "human", "atlassian")
    ledger = RunLedger(tmp_path / "ledger.db")
    original_assign = inputs.assign_input

    def _assign_rival_and_revoke(number: int, input_type: InputType) -> None:
        original_assign(number, input_type)
        rival_body = (
            "[attempt-marker attempt=implement#42/9 kind=claim step=- n=0 ordinal=1]"
        )
        inputs.comments.append(
            InputComment(
                comment_id=99,
                body=rival_body,
                author_login="someone-else",
                author_id=None,
                marker_present=True,
            )
        )
        inputs.labeled[(number, SELECTION_LABEL)] = None

    inputs.assign_input = _assign_rival_and_revoke  # type: ignore[method-assign]
    assert sweep_and_claim(inputs, _FakeCodeHost(), ledger, _jira_config(inputs)) is None  # type: ignore[arg-type]
    assert inputs.calls.count("delete_comment") == 1
    # A competing Claim Comment stays in force, so the assignment stays.
    assert inputs.calls.count("unassign_input") == 0


def test_jira_kind_claim_sentence_does_not_block_claim(tmp_path: Path) -> None:
    """On Jira (no numeric id) ``kind=claim`` in a sentence is no Claim."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.labeled[(42, SELECTION_LABEL)] = _event("human-1", "human", "atlassian")
    inputs.comments.append(
        InputComment(
            comment_id=1,
            body="I think kind=claim is read first.",
            author_login="someone-else",
            author_id=None,
        )
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = sweep_and_claim(inputs, _FakeCodeHost(), ledger, _jira_config(inputs))  # type: ignore[arg-type]
    assert isinstance(claimed, ConfirmedClaim)


def test_jira_complete_claim_marker_counts_whoever_wrote_it(tmp_path: Path) -> None:
    """On Jira (no numeric id) a complete Claim marker counts regardless."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.labeled[(42, SELECTION_LABEL)] = _event("human-1", "human", "atlassian")
    inputs.comments.append(
        InputComment(
            comment_id=1,
            body=format_jira_marker(claim_marker_for("implement#42/9")),
            author_login="someone-else",
            author_id=None,
        )
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = sweep_and_claim(inputs, _FakeCodeHost(), ledger, _jira_config(inputs))  # type: ignore[arg-type]
    assert claimed is None
    assert inputs.calls.count("post_claim_comment") == 0


def test_jira_valid_human_readdition_confirms(tmp_path: Path) -> None:
    """A valid human re-addition confirms and pins that actor and time."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.labeled[(42, SELECTION_LABEL)] = _event(
        "human-2", "second", "atlassian", "2026-10-03T00:00:00.000+0000"
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    claimed = sweep_and_claim(inputs, _FakeCodeHost(), ledger, _jira_config(inputs))  # type: ignore[arg-type]
    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.pin.selection_actor == "second"
    assert claimed.pin.selection_actor_at == "2026-10-03T00:00:00.000+0000"


def test_jira_provider_failure_raises_for_retry(tmp_path: Path) -> None:
    """A provider read failure raises; a refusal returns a reason."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue()
    inputs.fail_labeled_with = StepTrackerError(
        "GET /rest/api/3/issue/PROJ-42 returned 500",
        method="GET",
        path="/rest/api/3/issue/PROJ-42",
        status_code=500,
        failure_class="jira",
    )
    from coding_agent.inputs.claim import _guard_reason

    ledger = RunLedger(tmp_path / "ledger.db")
    with pytest.raises(StepTrackerError):
        _guard_reason(
            inputs,
            _FakeCodeHost(),  # type: ignore[arg-type]
            ledger,
            _jira_config(inputs),
            inputs.inputs[42],
            identity_mode="dedicated",
        )


def test_jira_recovery_deletes_unconfirmed_comment(tmp_path: Path) -> None:
    """A token intent with a landed Claim Comment settles by body+token (#966)."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue(assignees=(AGENT_ACCOUNT,))
    ledger = RunLedger(tmp_path / "ledger.db")
    attempt = "implement#42/1"
    ledger.open_attempt_if_intake_open(
        attempt, effective_configuration={"workflow": "implement"}, agent_identity_id=None
    )
    marker = claim_marker_for(attempt)
    body = claim_comment_body(
        attempt,
        step_effect_key(attempt, "", 0, 1),
        format_jira_marker(marker),
        claim_token="token-jira-recovery",
    )
    ledger.record_step_effect_intent(
        attempt,
        "",
        0,
        1,
        rendered_payload=body,
        expected_target={"input": "issue#42", "kind": "claim"},
    )
    ledger.set_assigned_by_us(attempt, True)

    posted = inputs.post_claim_comment(42, "issue", body, marker)
    assert inputs.find_comment_by_marker(42, "issue", marker) is not None
    recover_unconfirmed_claim(inputs, ledger, attempt, 42, "issue")
    assert ledger.get_attempt(attempt) is not None
    assert ledger.get_attempt(attempt).state == "released"
    assert posted.comment_id not in [comment.comment_id for comment in inputs.comments]


def test_jira_release_competing_claim_before_delete_keeps_assignment(
    tmp_path: Path,
) -> None:
    """#966 (Jira): a Claim posted between the first list and delete is seen."""
    inputs = _FakeJiraInputs()
    inputs.inputs[42] = _jira_issue(assignees=(AGENT_ACCOUNT,))
    ledger = RunLedger(tmp_path / "ledger.db")
    attempt = "implement#42/1"
    ledger.open_attempt_if_intake_open(
        attempt, effective_configuration={"workflow": "implement"}, agent_identity_id=None
    )
    marker = claim_marker_for(attempt)
    own = inputs.post_claim_comment(
        42,
        "issue",
        claim_comment_body(
            attempt,
            step_effect_key(attempt, "", 0, 1),
            format_jira_marker(marker),
            claim_token="token-jira-own",
        ),
        marker,
    )
    ledger.record_step_effect_intent(
        attempt,
        "",
        0,
        1,
        rendered_payload=inputs.comments[0].body,
        expected_target={"input": "issue#42", "kind": "claim"},
    )
    ledger.record_step_effect_receipt(
        attempt, "", 0, 1, remote_id=str(own.comment_id)
    )
    original_delete = inputs.delete_comment

    def competing_first(number: int, input_type: InputType, comment_id: int) -> None:
        rival = claim_marker_for("implement#42/2")
        inputs.post_claim_comment(
            number,
            input_type,
            claim_comment_body(
                "implement#42/2",
                step_effect_key("implement#42/2", "", 0, 1),
                format_jira_marker(rival),
                claim_token="token-jira-rival",
            ),
            rival,
        )
        original_delete(number, input_type, comment_id)

    inputs.delete_comment = competing_first  # type: ignore[method-assign]
    release_claim(inputs, ledger, attempt, 42, "issue", own.comment_id)

    assert [c.comment_id for c in inputs.comments] != [own.comment_id]
    assert len(inputs.comments) == 1
    assert "token-jira-rival" in inputs.comments[0].body
    assert inputs.inputs[42].assignees == (AGENT_ACCOUNT,)
    assert ledger.get_attempt(attempt).state == "released"
