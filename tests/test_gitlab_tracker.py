"""The GitLab issue tracker through ``IssueTrackerPort`` (issue #880).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (open
candidates carrying the exact Selection Label, in creation order), §5.1
(the effective ``labeled`` event from the complete ordered label-event
history, actor type from the ``bot`` flag of a numeric-id user lookup),
§5.2 (open ``is_blocked_by`` blockers only), §6 (Claim assignment and
comment), §14 (marker lookups filter by the Agent Identity's numeric id
over the full paginated list; a 5xx write is transient) and §14.4
(401/403/429/5xx map to the neutral failure types, classed ``gitlab``).

The seam is the port over a stateful fake GitLab client at the HTTP
boundary (``tests/support/fake_gitlab.py``); the shared suite in
``test_step_tracker_contract.py`` runs the same issue cases against this
adapter unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from support.fake_gitlab import (
    AGENT_ID,
    AGENT_LOGIN,
    BOT_ID,
    GHOST_ID,
    HUMAN_ID,
    make_gitlab_code_host,
    make_gitlab_tracker,
    seeded_gitlab_client,
)

from coding_agent.inputs.errors import (
    CredentialFailure,
    HostFailure,
    PermissionRefusal,
    RateLimitExhausted,
    StepTrackerError,
)
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.runtime.effects.driver import (
    _is_transient_perform_error,
    _transient_exhaustion_error,
)
from coding_agent.worker.run import _failure_class

LABEL = "agent:implement"
FIXTURES = Path(__file__).parent / "fixtures" / "gitlab"


def _marker() -> AttemptMarker:
    return AttemptMarker(
        attempt="implement#30/1",
        kind="claim",
        step="",
        execution_number=0,
        ordinal=1,
    )


def _event(
    event_id: int, action: str, user_id: int, created_at: str
) -> dict[str, Any]:
    return {
        "id": event_id,
        "action": action,
        "label": {"name": LABEL},
        "user": {"id": user_id, "username": f"user-{user_id}"},
        "created_at": created_at,
    }


# -- selection (§5.2) ---------------------------------------------------


def test_candidates_are_open_exact_label_in_creation_order() -> None:
    client = seeded_gitlab_client()
    base = dict(client.issues[30])
    earlier = {**base, "iid": 29, "created_at": "2026-09-01T00:00:00Z"}
    wrong_case = {
        **base,
        "iid": 28,
        "labels": ["Agent:Implement"],
        "created_at": "2026-08-01T00:00:00Z",
    }
    closed = {
        **base,
        "iid": 27,
        "state": "closed",
        "created_at": "2026-07-01T00:00:00Z",
    }
    unlabelled = {**base, "iid": 26, "labels": [], "created_at": "2026-06-01T00:00:00Z"}
    client.issues.update(
        {29: earlier, 28: wrong_case, 27: closed, 26: unlabelled}
    )
    tracker = make_gitlab_tracker(client)
    candidates = tracker.list_issue_candidates(LABEL)
    assert [candidate.number for candidate in candidates] == [29, 30]


def test_candidates_follow_pagination_to_the_end() -> None:
    client = seeded_gitlab_client()
    for iid in range(31, 151):
        client.issues[iid] = {
            **dict(client.issues[30]),
            "iid": iid,
            "created_at": f"2026-10-01T{iid // 60:02d}:{iid % 60:02d}:00Z",
        }
    tracker = make_gitlab_tracker(client)
    candidates = tracker.list_issue_candidates(LABEL)
    assert [candidate.number for candidate in candidates] == list(range(30, 151))
    assert any("page=2" in call for call in client.calls)


def test_failed_page_never_yields_a_partial_result() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues?")] = (500, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(HostFailure):
        tracker.list_issue_candidates(LABEL)


def test_malformed_page_raises_a_provider_failure() -> None:
    client = seeded_gitlab_client()
    client.malformed_prefixes.add("/projects/77/issues?")
    tracker = make_gitlab_tracker(client)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.list_issue_candidates(LABEL)
    assert excinfo.value.failure_class == "gitlab"


# -- labeled events (§5.1) ----------------------------------------------


def test_labeled_event_latest_removal_revokes_the_addition() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = [
        _event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
        _event(2, "remove", HUMAN_ID, "2026-09-02T00:00:00Z"),
    ]
    tracker = make_gitlab_tracker(client)
    assert tracker.read_labeled_event(30, "issue", LABEL) is None


def test_labeled_event_none_without_history() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = []
    tracker = make_gitlab_tracker(client)
    assert tracker.read_labeled_event(30, "issue", LABEL) is None


def test_labeled_event_bot_actor_type_from_lookup() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = [_event(1, "add", BOT_ID, "2026-09-01T00:00:00Z")]
    tracker = make_gitlab_tracker(client)
    event = tracker.read_labeled_event(30, "issue", LABEL)
    assert event is not None
    assert event.actor_type == "Bot"
    assert event.actor_id == BOT_ID


def test_labeled_event_missing_user_gives_no_event() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = [_event(1, "add", 9999, "2026-09-01T00:00:00Z")]
    tracker = make_gitlab_tracker(client)
    assert tracker.read_labeled_event(30, "issue", LABEL) is None


def test_labeled_event_missing_bot_field_gives_no_event() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = [_event(1, "add", 555, "2026-09-01T00:00:00Z")]
    tracker = make_gitlab_tracker(client)
    assert tracker.read_labeled_event(30, "issue", LABEL) is None


def test_labeled_event_of_a_deleted_account_gives_no_event() -> None:
    """GitLab moves a deleted human's or bot's events to the Ghost User (#950)."""
    client = seeded_gitlab_client()
    client.label_events[30] = [_event(1, "add", GHOST_ID, "2026-09-01T00:00:00Z")]
    tracker = make_gitlab_tracker(client)
    assert tracker.read_labeled_event(30, "issue", LABEL) is None


def test_labeled_event_failed_internal_account_check_raises() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = [_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")]
    client.forced[("GET", "/users?")] = (500, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(HostFailure):
        tracker.read_labeled_event(30, "issue", LABEL)


def test_labeled_event_failed_lookup_raises_a_provider_failure() -> None:
    client = seeded_gitlab_client()
    client.label_events[30] = [_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")]
    client.forced[("GET", "/users/7")] = (500, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(HostFailure):
        tracker.read_labeled_event(30, "issue", LABEL)


def test_labeled_event_other_labels_do_not_revoke() -> None:
    client = seeded_gitlab_client()
    other = _event(2, "remove", HUMAN_ID, "2026-09-02T00:00:00Z")
    other["label"] = {"name": "other-label"}
    client.label_events[30] = [
        _event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
        other,
    ]
    tracker = make_gitlab_tracker(client)
    event = tracker.read_labeled_event(30, "issue", LABEL)
    assert event is not None
    assert event.actor_type == "User"


@pytest.mark.parametrize(
    ("dropped", "expected"),
    [
        pytest.param(0, (3, "User", "2027-01-01T12:38:28.545Z"), id="human-re-adds"),
        pytest.param(1, None, id="human-removes"),
        pytest.param(2, (6, "Bot", "2027-01-01T12:38:28.347Z"), id="bot-re-adds"),
    ],
)
def test_recorded_label_history_is_decided_by_its_second_page(
    dropped: int, expected: tuple[int, str, str] | None
) -> None:
    """The live CE recording (#884), cut after each step of its second page."""
    recording = json.loads(
        (FIXTURES / "issue_label_events_two_pages_200.json").read_text()
    )
    first, second = (page["body"] for page in recording["pages"])
    client = seeded_gitlab_client()
    client.users.update(
        {int(user_id): user for user_id, user in recording["users"].items()}
    )
    client.label_events[30] = [*first, *second[: len(second) - dropped]]

    event = make_gitlab_tracker(client).read_labeled_event(30, "issue", LABEL)

    actual = event and (event.actor_id, event.actor_type, event.created_at)
    assert actual == expected
    assert any("page=2" in call for call in client.calls)


# -- labeled events on merge requests (§5.1, #944) -----------------------


def _mr_client() -> Any:
    client = seeded_gitlab_client()
    client.merge_requests[31]["labels"] = [LABEL]
    client.mr_label_events[31] = []
    return client


def _mr_event(
    event_id: int, action: str, user_id: int, created_at: str
) -> dict[str, Any]:
    return _event(event_id, action, user_id, created_at)


def test_mr_labeled_event_human_add_via_code_host() -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_type == "User"
    assert event.actor_id == HUMAN_ID
    assert event.created_at == "2026-09-01T00:00:00Z"
    assert any(
        "/merge_requests/31/resource_label_events" in call for call in client.calls
    )


def test_mr_labeled_event_tracker_generalises_by_input_type() -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    ]
    tracker = make_gitlab_tracker(client)
    event = tracker.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID


def test_mr_labeled_event_readd_after_removal_spanning_pages() -> None:
    client = _mr_client()
    filler: list[dict[str, Any]] = []
    for index in range(100):
        other = _mr_event(index + 1, "remove", HUMAN_ID, "2026-08-01T00:00:00Z")
        other["label"] = {"name": "other-label"}
        filler.append(other)
    client.mr_label_events[31] = [
        *filler,
        _mr_event(101, "add", BOT_ID, "2026-09-01T00:00:00Z"),
        _mr_event(102, "remove", HUMAN_ID, "2026-09-02T00:00:00Z"),
        _mr_event(103, "add", HUMAN_ID, "2026-09-03T00:00:00Z"),
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_type == "User"
    assert event.actor_id == HUMAN_ID
    assert event.created_at == "2026-09-03T00:00:00Z"


def test_mr_labeled_event_trailing_removal_revokes() -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
        _mr_event(2, "remove", HUMAN_ID, "2026-09-02T00:00:00Z"),
    ]
    host = make_gitlab_code_host(client)
    assert host.read_labeled_event(31, "pull-request", LABEL) is None


def test_mr_labeled_event_bot_actor_type_from_lookup() -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", BOT_ID, "2026-09-01T00:00:00Z")
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_type == "Bot"
    assert event.actor_id == BOT_ID


def test_mr_labeled_event_agent_actor_is_resolved_for_the_caller_to_refuse() -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", AGENT_ID, "2026-09-01T00:00:00Z")
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == AGENT_ID


@pytest.mark.parametrize(
    "user_id",
    [9999, 555, GHOST_ID],
    ids=["unknown-user", "missing-bot-field", "deleted-account"],
)
def test_mr_labeled_event_unverifiable_actor_gives_no_event(user_id: int) -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", user_id, "2026-09-01T00:00:00Z")
    ]
    host = make_gitlab_code_host(client)
    assert host.read_labeled_event(31, "pull-request", LABEL) is None


def test_mr_labeled_event_actor_without_numeric_id_gives_no_event() -> None:
    client = _mr_client()
    event_payload = _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    event_payload["user"] = {"username": "human"}
    client.mr_label_events[31] = [event_payload]
    host = make_gitlab_code_host(client)
    assert host.read_labeled_event(31, "pull-request", LABEL) is None


@pytest.mark.parametrize(
    "lookup",
    [
        {"id": 999, "username": "human", "bot": False},
        {"username": "human", "bot": False},
        {"id": "7", "username": "human", "bot": False},
    ],
    ids=["mismatched-id", "missing-id", "non-numeric-id"],
)
def test_mr_labeled_event_lookup_id_mismatch_gives_no_event(
    lookup: dict[str, Any],
) -> None:
    client = _mr_client()
    client.users[HUMAN_ID] = lookup
    client.mr_label_events[31] = [
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    ]
    host = make_gitlab_code_host(client)
    assert host.read_labeled_event(31, "pull-request", LABEL) is None


def test_mr_labeled_event_failed_lookup_raises_a_provider_failure() -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    ]
    client.forced[("GET", "/users/7")] = (500, {})
    host = make_gitlab_code_host(client)
    with pytest.raises(HostFailure):
        host.read_labeled_event(31, "pull-request", LABEL)


def test_mr_labeled_event_malformed_page_raises() -> None:
    client = _mr_client()
    client.malformed_prefixes = {
        "/projects/77/merge_requests/31/resource_label_events"
    }
    host = make_gitlab_code_host(client)
    with pytest.raises(StepTrackerError):
        host.read_labeled_event(31, "pull-request", LABEL)


def test_mr_labeled_event_non_object_entry_raises() -> None:
    client = _mr_client()
    client.mr_label_events[31] = ["not-an-object"]
    host = make_gitlab_code_host(client)
    with pytest.raises(StepTrackerError):
        host.read_labeled_event(31, "pull-request", LABEL)


def _ambiguous_mr_event(kind: str) -> dict[str, Any]:
    event = _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    if kind == "bad-action":
        event["action"] = "frobnicate"
    elif kind == "missing-action":
        del event["action"]
    elif kind == "missing-created-at":
        del event["created_at"]
    elif kind == "invalid-created-at":
        event["created_at"] = "not-a-date"
    elif kind == "non-string-created-at":
        event["created_at"] = 12345
    elif kind == "missing-id":
        del event["id"]
    elif kind == "non-integer-id":
        event["id"] = "1"
    elif kind == "unreadable-label-empty":
        event["label"] = {}
    elif kind == "unreadable-label-missing":
        del event["label"]
    elif kind == "unreadable-label-non-string":
        event["label"] = {"name": 123}
    return event


@pytest.mark.parametrize(
    "kind",
    [
        "bad-action",
        "missing-action",
        "missing-created-at",
        "invalid-created-at",
        "non-string-created-at",
        "missing-id",
        "non-integer-id",
        "unreadable-label-empty",
        "unreadable-label-missing",
        "unreadable-label-non-string",
    ],
)
def test_mr_labeled_event_ambiguous_matching_event_raises(
    kind: str,
) -> None:
    client = _mr_client()
    client.mr_label_events[31] = [_ambiguous_mr_event(kind)]
    host = make_gitlab_code_host(client)
    with pytest.raises(StepTrackerError) as excinfo:
        host.read_labeled_event(31, "pull-request", LABEL)
    assert excinfo.value.failure_class == "gitlab"
    assert excinfo.value.method == "GET"
    assert "/merge_requests/31/resource_label_events" in excinfo.value.path
    assert str(excinfo.value)


def test_mr_labeled_event_malformed_other_label_event_is_ignored() -> None:
    client = _mr_client()
    other = _mr_event(2, "remove", HUMAN_ID, "2026-09-02T00:00:00Z")
    other["label"] = {"name": "other-label"}
    other["id"] = "bogus"
    other["created_at"] = "not-a-date"
    client.mr_label_events[31] = [
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
        other,
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_type == "User"


def test_mr_labeled_event_fallback_action_shapes_still_work() -> None:
    client = _mr_client()
    event_payload = _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    del event_payload["action"]
    event_payload["event"] = "labeled"
    client.mr_label_events[31] = [event_payload]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID


# -- deleted-label events (#970) ------------------------------------------


def _deleted_label_event(event_id: int = 50) -> dict[str, Any]:
    return {
        "id": event_id,
        "action": "remove",
        "label": None,
        "user": {"id": HUMAN_ID, "username": "human"},
        "created_at": "2026-09-01T12:00:00Z",
    }


@pytest.mark.parametrize("deleted_first", [True, False], ids=["before", "after"])
def test_deleted_label_event_does_not_block_mr_authorisation(
    deleted_first: bool,
) -> None:
    client = _mr_client()
    valid = _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    deleted = _deleted_label_event()
    client.mr_label_events[31] = [deleted, valid] if deleted_first else [valid, deleted]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID
    assert event.actor_type == "User"
    assert event.created_at == "2026-09-01T00:00:00Z"


@pytest.mark.parametrize("deleted_first", [True, False], ids=["before", "after"])
def test_deleted_label_event_does_not_block_issue_authorisation(
    deleted_first: bool,
) -> None:
    client = seeded_gitlab_client()
    valid = _event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    deleted = _deleted_label_event()
    client.label_events[30] = [deleted, valid] if deleted_first else [valid, deleted]
    tracker = make_gitlab_tracker(client)
    event = tracker.read_labeled_event(30, "issue", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID


def test_deleted_label_event_with_fallback_action_shape_is_skipped() -> None:
    client = _mr_client()
    deleted = _deleted_label_event()
    del deleted["action"]
    deleted["event"] = "unlabeled"
    client.mr_label_events[31] = [
        deleted,
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID


def test_null_label_with_selection_label_name_fallback_is_matching() -> None:
    client = _mr_client()
    event_payload = _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    event_payload["label"] = None
    event_payload["label_name"] = LABEL
    client.mr_label_events[31] = [event_payload]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID


def test_null_label_with_other_fallback_name_does_not_block() -> None:
    client = _mr_client()
    other = _deleted_label_event()
    other["label_name"] = "other-label"
    client.mr_label_events[31] = [
        other,
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
    ]
    host = make_gitlab_code_host(client)
    event = host.read_labeled_event(31, "pull-request", LABEL)
    assert event is not None
    assert event.actor_id == HUMAN_ID


def _malformed_deleted_event(kind: str) -> dict[str, Any]:
    event_payload = _deleted_label_event(event_id=51)
    if kind == "bad-id":
        event_payload["id"] = "51"
    elif kind == "bool-id":
        event_payload["id"] = True
    elif kind == "missing-id":
        del event_payload["id"]
    elif kind == "bad-created-at":
        event_payload["created_at"] = "not-a-date"
    elif kind == "missing-created-at":
        del event_payload["created_at"]
    elif kind == "bad-action":
        event_payload["action"] = "frobnicate"
    elif kind == "missing-action":
        del event_payload["action"]
    elif kind == "non-string-fallback":
        event_payload["label_name"] = 123
    return event_payload


@pytest.mark.parametrize(
    "kind",
    [
        "bad-id",
        "bool-id",
        "missing-id",
        "bad-created-at",
        "missing-created-at",
        "bad-action",
        "missing-action",
        "non-string-fallback",
    ],
)
def test_malformed_deleted_or_null_label_event_raises(kind: str) -> None:
    client = _mr_client()
    client.mr_label_events[31] = [
        _malformed_deleted_event(kind),
        _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z"),
    ]
    host = make_gitlab_code_host(client)
    with pytest.raises(StepTrackerError) as excinfo:
        host.read_labeled_event(31, "pull-request", LABEL)
    assert excinfo.value.failure_class == "gitlab"
    assert excinfo.value.method == "GET"
    assert "/merge_requests/31/resource_label_events" in excinfo.value.path
    assert str(excinfo.value)


def test_non_string_label_name_fallback_without_null_label_raises() -> None:
    client = _mr_client()
    event_payload = _mr_event(1, "add", HUMAN_ID, "2026-09-01T00:00:00Z")
    del event_payload["label"]
    event_payload["label_name"] = 123
    client.mr_label_events[31] = [event_payload]
    host = make_gitlab_code_host(client)
    with pytest.raises(StepTrackerError) as excinfo:
        host.read_labeled_event(31, "pull-request", LABEL)
    assert excinfo.value.failure_class == "gitlab"


# -- closing issue references (#970) --------------------------------------


def test_closing_reference_same_project_reports_target_repo() -> None:
    client = _mr_client()
    client.closing_issues[31] = [{"iid": 42, "project_id": client.project_id}]
    host = make_gitlab_code_host(client)
    references = host.list_closing_issue_references(31)
    assert [(r.number, r.repository) for r in references] == [
        (42, "group/project")
    ]


def test_closing_reference_foreign_project_is_distinguished() -> None:
    client = _mr_client()
    client.closing_issues[31] = [{"iid": 42, "project_id": 999}]
    host = make_gitlab_code_host(client)
    references = host.list_closing_issue_references(31)
    assert [(r.number, r.repository) for r in references] == [
        (42, "group/project#gitlab-project:999")
    ]


def test_closing_references_same_and_foreign_together() -> None:
    client = _mr_client()
    client.closing_issues[31] = [
        {"iid": 42, "project_id": client.project_id},
        {"iid": 43, "project_id": 999},
    ]
    host = make_gitlab_code_host(client)
    references = host.list_closing_issue_references(31)
    assert [(r.number, r.repository) for r in references] == [
        (42, "group/project"),
        (43, "group/project#gitlab-project:999"),
    ]


@pytest.mark.parametrize(
    "entry",
    [
        {"iid": 42},
        {"iid": 42, "project_id": None},
        {"iid": 42, "project_id": "77"},
        {"iid": 42, "project_id": True},
        {"iid": 42, "project_id": 0},
        {"iid": 42, "project_id": -1},
        "not-an-object",
        {"project_id": 77},
        {"iid": "42", "project_id": 77},
        {"iid": True, "project_id": 77},
        {"iid": 0, "project_id": 77},
        {"iid": -5, "project_id": 77},
    ],
    ids=[
        "missing-project-id",
        "null-project-id",
        "string-project-id",
        "bool-project-id",
        "zero-project-id",
        "negative-project-id",
        "non-dict-entry",
        "missing-iid",
        "string-iid",
        "bool-iid",
        "zero-iid",
        "negative-iid",
    ],
)
def test_closing_reference_malformed_entry_raises(entry: Any) -> None:
    client = _mr_client()
    client.closing_issues[31] = [entry]
    host = make_gitlab_code_host(client)
    with pytest.raises(StepTrackerError) as excinfo:
        host.list_closing_issue_references(31)
    assert excinfo.value.failure_class == "gitlab"


def _add_local_issue_42(client: Any) -> Any:
    local42 = dict(client.issues[30])
    local42["iid"] = 42
    client.issues[42] = local42
    return client


def _resolve_with_gitlab(client: Any) -> Any:
    from coding_agent.inputs.linked_issue import resolve_linked_issue

    host = make_gitlab_code_host(client)
    tracker = make_gitlab_tracker(client)
    return resolve_linked_issue(
        tracker=tracker,
        code_host=host,
        pull_request_number=31,
        pull_request_body="",
        pull_request_author_id=HUMAN_ID,
        agent_id=AGENT_ID,
        issue_workflow_ids=frozenset({"implement"}),
        relay_issue_number=None,
    )


def test_resolver_pins_same_project_closing_issue() -> None:
    client = _add_local_issue_42(_mr_client())
    client.closing_issues[31] = [{"iid": 42, "project_id": client.project_id}]
    pin = _resolve_with_gitlab(client)
    assert pin.present
    assert pin.issue_number == 42
    assert pin.source == "closing-reference"


def test_resolver_foreign_closing_issue_is_another_repository() -> None:
    client = _add_local_issue_42(_mr_client())
    client.closing_issues[31] = [{"iid": 42, "project_id": 999}]
    pin = _resolve_with_gitlab(client)
    assert not pin.present
    assert pin.absent_reason == "another-repository"
    assert not any("/issues/42" in call for call in client.calls)


def test_resolver_same_and_foreign_closing_issues_are_several() -> None:
    client = _add_local_issue_42(_mr_client())
    client.closing_issues[31] = [
        {"iid": 42, "project_id": client.project_id},
        {"iid": 42, "project_id": 999},
    ]
    pin = _resolve_with_gitlab(client)
    assert not pin.present
    assert pin.absent_reason == "several"
    assert not any("/issues/42" in call for call in client.calls)


def test_resolver_malformed_closing_entry_is_unreadable() -> None:
    client = _mr_client()
    client.closing_issues[31] = [{"iid": 42}]
    pin = _resolve_with_gitlab(client)
    assert not pin.present
    assert pin.absent_reason == "unreadable"


# -- blockers (§5.2) ----------------------------------------------------


def _link(link_type: str, state: str) -> dict[str, Any]:
    # The flat shape GET /projects/:id/issues/:iid/links really returns:
    # ``iid``/``project_id``/``state`` belong to the other linked issue.
    return {
        "id": 84,
        "iid": 40,
        "issue_link_id": 1,
        "project_id": 77,
        "title": "Issues with auth",
        "state": state,
        "link_type": link_type,
    }


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        ([_link("is_blocked_by", "opened")], True),
        ([_link("is_blocked_by", "closed")], False),
        ([_link("blocks", "opened")], False),
        ([_link("relates_to", "opened")], False),
        ([], False),
    ],
)
def test_has_open_blocker_counts_only_open_is_blocked_by(
    links: list[dict[str, Any]], expected: bool
) -> None:
    client = seeded_gitlab_client()
    client.links[30] = links
    tracker = make_gitlab_tracker(client)
    assert tracker.has_open_blocker(30, "issue") is expected


def test_blocker_links_are_read_in_one_unpaginated_get() -> None:
    # The links endpoint is not paginated: GitLab returns every link in
    # one response, so 150 links still take exactly one GET, with no
    # ``page``/``per_page`` parameters, and the last entry counts.
    client = seeded_gitlab_client()
    client.links[30] = [_link("relates_to", "opened")] * 149 + [
        _link("is_blocked_by", "opened")
    ]
    client.calls.clear()
    tracker = make_gitlab_tracker(client)
    assert tracker.has_open_blocker(30, "issue") is True
    link_calls = [call for call in client.calls if "/issues/30/links" in call]
    assert len(link_calls) == 1
    assert "page=" not in link_calls[0]
    assert "per_page=" not in link_calls[0]


@pytest.mark.parametrize(
    "links",
    [
        ["not-an-object"],
        [{"state": "opened"}],
        [{"link_type": 123, "state": "opened"}],
        [{"link_type": "is_blocked_by"}],
        [{"link_type": "is_blocked_by", "state": 123}],
        [_link("is_blocked_by", "opened"), {"state": "opened"}],
    ],
    ids=[
        "entry-not-an-object",
        "missing-link_type",
        "non-string-link_type",
        "blocked-by-missing-state",
        "blocked-by-non-string-state",
        "malformed-after-open-blocker",
    ],
)
def test_malformed_blocker_links_raise_gitlab_tracker_error(
    links: list[Any],
) -> None:
    client = seeded_gitlab_client()
    client.links[30] = links
    tracker = make_gitlab_tracker(client)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(30, "issue")
    assert excinfo.value.failure_class == "gitlab"


def test_blocker_links_non_200_raises_gitlab_tracker_error() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues/30/links")] = (404, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(30, "issue")
    assert excinfo.value.failure_class == "gitlab"


def test_blocker_links_body_not_a_list_raises_gitlab_tracker_error() -> None:
    client = seeded_gitlab_client()
    client.malformed_prefixes.add("/projects/77/issues/30/links")
    tracker = make_gitlab_tracker(client)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(30, "issue")
    assert excinfo.value.failure_class == "gitlab"


# -- assignment (§6) ----------------------------------------------------


def test_unassign_leaves_an_issue_assigned_to_someone_else_unchanged() -> None:
    client = seeded_gitlab_client()
    client.issues[30]["assignees"] = [{"id": HUMAN_ID, "username": "human"}]
    client.calls.clear()
    tracker = make_gitlab_tracker(client)
    tracker.unassign_input(30, "issue")
    assert client.issues[30]["assignees"] == [{"id": HUMAN_ID, "username": "human"}]
    assert not any(call.startswith("PUT") for call in client.calls)


def test_assign_and_release_touch_only_the_agent_identity() -> None:
    client = seeded_gitlab_client()
    tracker = make_gitlab_tracker(client)
    tracker.unassign_input(30, "issue")
    assert tracker.fetch_input(30, "issue").assignees == ("human",)
    tracker.assign_input(30, "issue")
    assert tracker.fetch_input(30, "issue").assignees == ("human", AGENT_LOGIN)


# -- notes (§6, §14) ----------------------------------------------------


def test_notes_carry_author_id_and_system_notes_are_not_comments() -> None:
    tracker = make_gitlab_tracker(seeded_gitlab_client())
    comments = tracker.list_comments(30, "issue")
    assert [comment.comment_id for comment in comments] == [500, 501]
    assert comments[1].author_id == AGENT_ID


def test_marker_copied_by_another_account_never_matches() -> None:
    tracker = make_gitlab_tracker(seeded_gitlab_client())
    found = tracker.find_comment_by_marker(30, "issue", _marker())
    assert found is not None
    assert found.comment_id == 501
    assert found.author_id == AGENT_ID


def test_posted_comment_is_found_and_deleted_idempotently() -> None:
    tracker = make_gitlab_tracker(seeded_gitlab_client())
    marker = AttemptMarker(
        attempt="implement#30/7", kind="claim", step="", execution_number=0, ordinal=0
    )
    posted = tracker.post_claim_comment(
        30, "issue", format_attempt_marker(marker), marker
    )
    found = tracker.find_comment_by_marker(30, "issue", marker)
    assert found is not None
    assert found.comment_id == posted.comment_id
    tracker.delete_comment(30, "issue", posted.comment_id)
    tracker.delete_comment(30, "issue", posted.comment_id)
    assert tracker.find_comment_by_marker(30, "issue", marker) is None


def test_delete_absent_comment_is_idempotent() -> None:
    """§6.2: deleting an absent note on a named issue is a no-op success (#945)."""
    tracker = make_gitlab_tracker(seeded_gitlab_client())
    tracker.delete_comment(30, "issue", 424242)
    tracker.delete_comment(30, "issue", 424242)


def test_notes_follow_pagination_to_the_end() -> None:
    client = seeded_gitlab_client()
    client.notes[30] = [
        {
            "id": 600 + index,
            "body": "note",
            "author": {"id": HUMAN_ID, "username": "human"},
            "system": False,
            "created_at": "2026-10-01T00:00:00Z",
        }
        for index in range(105)
    ]
    tracker = make_gitlab_tracker(client)
    assert len(tracker.list_comments(30, "issue")) == 105


def test_notes_are_oldest_first_across_pages() -> None:
    """§14: GitLab defaults to newest first; the tracker asks for
    ``sort=asc`` so 105 notes come back oldest first over two pages."""
    client = seeded_gitlab_client()
    client.notes[30] = [
        {
            "id": 600 + index,
            "body": "note",
            "author": {"id": HUMAN_ID, "username": "human"},
            "system": False,
            "created_at": f"2026-10-01T{index // 60:02d}:{index % 60:02d}:00Z",
            "updated_at": f"2026-10-01T{index // 60:02d}:{index % 60:02d}:00Z",
        }
        for index in range(105)
    ]
    tracker = make_gitlab_tracker(client)
    comments = tracker.list_comments(30, "issue")
    assert [comment.comment_id for comment in comments] == list(range(600, 705))
    assert any("page=2" in call for call in client.calls)
    assert all("sort=asc" in call for call in client.calls if "/notes?" in call)
    assert all(
        "order_by=created_at" in call for call in client.calls if "/notes?" in call
    )


# -- labels (§15.3) -----------------------------------------------------


def test_label_writes_change_only_the_named_labels() -> None:
    client = seeded_gitlab_client()
    client.issues[30]["labels"] = ["keep", "drop", LABEL]
    tracker = make_gitlab_tracker(client)
    tracker.remove_label(30, "issue", "drop")
    assert tracker.fetch_input(30, "issue").labels == ("keep", LABEL)
    tracker.add_labels(30, "issue", ("done",))
    assert tracker.fetch_input(30, "issue").labels == ("keep", LABEL, "done")


def test_removing_an_absent_label_succeeds() -> None:
    tracker = make_gitlab_tracker(seeded_gitlab_client())
    tracker.remove_label(30, "issue", "no-such-label")
    assert tracker.fetch_input(30, "issue").labels == (LABEL,)


def test_add_labels_sends_only_add_labels_without_reading_the_issue() -> None:
    client = seeded_gitlab_client()
    client.issues[30]["labels"] = [LABEL, "keep"]
    tracker = make_gitlab_tracker(client)
    bodies: list[Any] = []
    calls: list[tuple[str, str]] = []
    original_request = client.request

    def recording_request(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((method, path))
        if method == "PUT":
            bodies.append(kwargs.get("json"))
        return original_request(method, path, **kwargs)

    client.request = recording_request  # type: ignore[method-assign]
    try:
        tracker.add_labels(30, "issue", ())
        assert bodies == []
        assert calls == []
        tracker.add_labels(30, "issue", ("done", "review"))
    finally:
        client.request = original_request  # type: ignore[method-assign]
    assert bodies == [{"add_labels": "done,review"}]
    assert [method for method, _path in calls] == ["PUT"]


def test_remove_label_sends_only_remove_labels() -> None:
    client = seeded_gitlab_client()
    client.issues[30]["labels"] = [LABEL, "keep"]
    tracker = make_gitlab_tracker(client)
    bodies: list[Any] = []
    original_request = client.request

    def recording_request(method: str, path: str, **kwargs: Any) -> Any:
        if method == "PUT":
            bodies.append(kwargs.get("json"))
        return original_request(method, path, **kwargs)

    client.request = recording_request  # type: ignore[method-assign]
    try:
        tracker.remove_label(30, "issue", "no-such-label")
        assert bodies == []
        tracker.remove_label(30, "issue", LABEL)
    finally:
        client.request = original_request  # type: ignore[method-assign]
    assert bodies == [{"remove_labels": LABEL}]
    assert tracker.fetch_input(30, "issue").labels == ("keep",)


def test_add_labels_preserves_a_concurrent_human_change() -> None:
    client = seeded_gitlab_client()
    client.issues[30]["labels"] = [LABEL, "keep"]
    tracker = make_gitlab_tracker(client)
    original_request = client.request

    def human_then_put(method: str, path: str, **kwargs: Any) -> Any:
        if method == "PUT":
            client.issues[30]["labels"] = ["keep", "human-added"]
        return original_request(method, path, **kwargs)

    client.request = human_then_put  # type: ignore[method-assign]
    try:
        tracker.add_labels(30, "issue", ("done",))
    finally:
        client.request = original_request  # type: ignore[method-assign]
    assert tracker.fetch_input(30, "issue").labels == (
        "keep",
        "human-added",
        "done",
    )


def test_remove_label_preserves_a_concurrent_human_change() -> None:
    client = seeded_gitlab_client()
    client.issues[30]["labels"] = [LABEL, "keep"]
    tracker = make_gitlab_tracker(client)
    original_request = client.request

    def human_then_put(method: str, path: str, **kwargs: Any) -> Any:
        if method == "PUT":
            client.issues[30]["labels"] = ["human-added"]
        return original_request(method, path, **kwargs)

    client.request = human_then_put  # type: ignore[method-assign]
    try:
        tracker.remove_label(30, "issue", LABEL)
    finally:
        client.request = original_request  # type: ignore[method-assign]
    assert tracker.fetch_input(30, "issue").labels == ("human-added",)


# -- failure mapping (§14.4) --------------------------------------------


def test_confirmed_401_is_a_credential_failure() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues/30")] = (401, {})
    client.forced[("GET", "/user")] = (401, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(CredentialFailure):
        tracker.fetch_input(30, "issue")


def test_unconfirmed_401_is_infrastructure_class_gitlab() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues/30")] = (401, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(HostFailure) as excinfo:
        tracker.fetch_input(30, "issue")
    assert not isinstance(excinfo.value, CredentialFailure)
    assert excinfo.value.failure_class == "gitlab"


def test_403_is_a_permission_refusal() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues/30")] = (403, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(PermissionRefusal):
        tracker.fetch_input(30, "issue")


def test_429_exhaustion_is_rate_limit_exhausted_gitlab() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues/30")] = (429, {"Retry-After": "0"})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(RateLimitExhausted) as excinfo:
        tracker.fetch_input(30, "issue")
    assert excinfo.value.failure_class == "gitlab"


def test_5xx_on_a_comment_post_is_transient_gitlab() -> None:
    client = seeded_gitlab_client()
    client.forced[("POST", "/projects/77/issues/30/notes")] = (503, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.post_claim_comment(30, "issue", "body", _marker())
    assert excinfo.value.transient is True
    assert excinfo.value.failure_class == "gitlab"
    assert excinfo.value.status_code == 503


def test_error_text_never_carries_the_response_body() -> None:
    client = seeded_gitlab_client()
    client.forced[("GET", "/projects/77/issues/30")] = (403, {})
    tracker = make_gitlab_tracker(client)
    with pytest.raises(PermissionRefusal) as excinfo:
        tracker.fetch_input(30, "issue")
    assert "forced" not in str(excinfo.value)


# -- Code Host error mapping and the transient rule ----------------------


def test_code_host_maps_failures_to_the_same_neutral_types() -> None:
    client = seeded_gitlab_client()
    host = make_gitlab_code_host(client)
    client.forced[("GET", "/projects/77/merge_requests/31")] = (403, {})
    with pytest.raises(PermissionRefusal):
        host.fetch_input(31, "pull-request")


def test_code_host_5xx_write_is_transient_gitlab() -> None:
    client = seeded_gitlab_client()
    host = make_gitlab_code_host(client)
    client.forced[("POST", "/projects/77/merge_requests")] = (500, {})
    with pytest.raises(HostFailure) as excinfo:
        host.open_pull_request(
            title="a title",
            head_branch="agent/implement/30/1-x",
            base_branch="main",
            body="body",
            marker=_marker(),
        )
    assert excinfo.value.transient is True
    assert excinfo.value.failure_class == "gitlab"
    assert excinfo.value.status_code == 500


def test_code_host_serves_issues_through_the_tracker() -> None:
    host = make_gitlab_code_host(seeded_gitlab_client())
    fetched = host.fetch_input(30, "issue")
    assert fetched.number == 30
    assert fetched.labels == (LABEL,)
    assert [c.number for c in host.list_issue_candidates(LABEL)] == [30]


def test_gitlab_5xx_follows_the_transient_rule() -> None:
    error = HostFailure(
        "POST", "/projects/77/issues/30/notes", 503,
        reason="tracker-error", failure_class="gitlab",
    )
    assert _is_transient_perform_error(error) is True
    exhausted = _transient_exhaustion_error("post-comment", _ctx(), error)
    assert exhausted.failure_class == "gitlab"


def _ctx() -> Any:
    from coding_agent.runtime.effects.driver import EffectContext

    return EffectContext(number=30, input_type="issue")


def test_gitlab_failures_keep_their_class_in_halt_records() -> None:
    error = HostFailure(
        "GET", "/projects/77/issues/30", 500,
        reason="infrastructure-failure", failure_class="gitlab",
    )
    assert _failure_class(error) == "gitlab"
    assert _failure_class(
        HostFailure(
            "GET", "/x", 500, reason="infrastructure-failure", failure_class="jira"
        )
    ) == "jira"
