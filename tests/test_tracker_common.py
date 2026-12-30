"""Shared tracker rules: once in ``tracker_common``, used by both adapters.

Seam: ``coding_agent.inputs.tracker_common`` — the paginated sweep, the
receipt lookup, the Agent Identity rule over port records and the
idempotent-absent status — exercised directly, then through each adapter's
port over mocked HTTP: GitHub (numbered pages, body-substring markers,
numeric id with login fallback) and Jira (``startAt`` offsets with a
reported total, the comment-property marker read only for the Agent's own
comments, read-before-write labels). Neither adapter gains a port method;
Jira implements no code-host port.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from coding_agent.github.client import GitHubClient
from coding_agent.inputs.claim import (
    claim_comment_body,
    claim_marker_for,
    recover_unconfirmed_claim,
)
from coding_agent.inputs.errors import RateLimitExhausted
from coding_agent.inputs.github import GitHubStepTracker
from coding_agent.inputs.jira import JiraTracker, marker_property_value
from coding_agent.inputs.tracker_common import (
    OFFSETS,
    PAGE_NUMBERS,
    Page,
    authored_by_agent,
    collect_pages,
    first_match,
    is_idempotent_missing,
)
from coding_agent.jira.client import JiraClient
from coding_agent.ledger.store import RunLedger, step_effect_key

GITHUB_BASE_URL = "https://api.github.test"
JIRA_BASE_URL = "https://jira.test"
AGENT_LOGIN = "coding-agent"
AGENT_ID = 1001
AGENT_ACCOUNT = "agent-acct-1"


# -- the shared rules -------------------------------------------------------


def test_numbered_pages_stop_at_the_first_short_page() -> None:
    """A skipped non-object entry still counts toward its page's length."""
    requested: list[int] = []
    pages: dict[int, list[Any]] = {
        1: [{"n": 1}, {"n": 2}],
        2: [{"n": 3}, "not-an-object"],
        3: [{"n": 4}],
    }

    def _read(page: int) -> Page:
        requested.append(page)
        return Page(entries=pages[page])

    found = collect_pages(_read, lambda entry: entry["n"], paging=PAGE_NUMBERS, page_size=2)

    assert found == [1, 2, 3, 4]
    assert requested == [1, 2, 3]


def test_offset_pages_stop_at_the_reported_total() -> None:
    requested: list[int] = []

    def _read(start_at: int) -> Page:
        requested.append(start_at)
        return Page(entries=[{"at": start_at}, {"at": start_at + 1}], total=4)

    found = collect_pages(_read, lambda entry: entry["at"], paging=OFFSETS, page_size=2)

    assert found == [0, 1, 2, 3]
    assert requested == [0, 2]


def test_each_page_converts_before_the_next_is_read() -> None:
    events: list[str] = []

    def _read(page: int) -> Page:
        events.append(f"read {page}")
        return Page(entries=[{"page": page}] if page == 1 else [])

    def _convert(entry: dict[str, Any]) -> int:
        events.append(f"convert {entry['page']}")
        return int(entry["page"])

    collect_pages(_read, _convert, paging=PAGE_NUMBERS, page_size=1)

    assert events == ["read 1", "convert 1", "read 2"]


def test_first_match_runs_checks_in_order_and_stops_early() -> None:
    calls: list[tuple[str, int]] = []

    def _cheap(item: int) -> bool:
        calls.append(("cheap", item))
        return item % 2 == 0

    def _costly(item: int) -> bool:
        calls.append(("costly", item))
        return item > 2

    assert first_match([1, 2, 3, 4], _cheap, _costly) == 4
    assert calls == [
        ("cheap", 1),
        ("cheap", 2),
        ("costly", 2),
        ("cheap", 3),
        ("cheap", 4),
        ("costly", 4),
    ]
    assert first_match([1, 3], _cheap) is None


@dataclass(frozen=True)
class _Record:
    author_id: int | None
    author_login: str


def test_numeric_id_decides_where_bound_else_login() -> None:
    same_login_other_id = _Record(author_id=7, author_login=AGENT_LOGIN)
    assert not authored_by_agent(
        same_login_other_id, agent_id=AGENT_ID, agent_login=AGENT_LOGIN
    )
    assert authored_by_agent(
        _Record(author_id=AGENT_ID, author_login="renamed"),
        agent_id=AGENT_ID,
        agent_login=AGENT_LOGIN,
    )
    assert authored_by_agent(
        same_login_other_id, agent_id=None, agent_login=AGENT_LOGIN
    )


def test_only_404_is_the_idempotent_absent_case() -> None:
    assert is_idempotent_missing(404)
    assert not is_idempotent_missing(410)
    assert not is_idempotent_missing(204)


# -- through the GitHub port ------------------------------------------------


def _github(agent_id: int | None = AGENT_ID) -> GitHubStepTracker:
    return GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient("github_pat_testtoken", base_url=GITHUB_BASE_URL),
        agent_login=AGENT_LOGIN,
        agent_id=agent_id,
    )


def _github_comment(comment_id: int, body: str, login: str, user_id: int) -> dict[str, Any]:
    return {
        "id": comment_id,
        "body": body,
        "user": {"login": login, "id": user_id},
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:00Z",
    }


def test_github_comments_read_every_numbered_page(requests_mock: Any) -> None:
    path = f"{GITHUB_BASE_URL}/repos/octocat/sandbox/issues/30/comments"
    first = [_github_comment(n, "note", "human", 7) for n in range(1, 101)]
    second = [_github_comment(101, "last", "human", 7)]
    requests_mock.get(
        path,
        [{"json": first}, {"json": second}],
    )

    comments = _github().list_comments(30, "issue")

    assert [comment.comment_id for comment in comments] == list(range(1, 102))
    pages = [entry.qs["page"] for entry in requests_mock.request_history]
    assert pages == [["1"], ["2"]]


def test_github_marker_lookup_matches_body_text_then_author(requests_mock: Any) -> None:
    marker = claim_marker_for("implement#30/1")
    tracker = _github(agent_id=None)
    rendered = tracker.format_marker(marker)
    requests_mock.get(
        f"{GITHUB_BASE_URL}/repos/octocat/sandbox/issues/30/comments",
        json=[
            _github_comment(1, f"copied {rendered}", "someone-else", 7),
            _github_comment(2, "no marker", AGENT_LOGIN, 8),
            _github_comment(3, f"ours {rendered}", AGENT_LOGIN, 9),
        ],
    )

    found = tracker.find_comment_by_marker(30, "issue", marker)

    assert found is not None
    assert found.comment_id == 3


def test_github_absent_label_and_comment_are_idempotent(requests_mock: Any) -> None:
    requests_mock.delete(
        f"{GITHUB_BASE_URL}/repos/octocat/sandbox/issues/30/labels/stale",
        status_code=404,
        json={"message": "Label does not exist"},
    )
    requests_mock.delete(
        f"{GITHUB_BASE_URL}/repos/octocat/sandbox/issues/comments/5",
        status_code=404,
        json={"message": "Not Found"},
    )
    tracker = _github()

    tracker.remove_label(30, "issue", "stale")
    tracker.delete_comment(30, "issue", 5)
    tracker.add_labels(30, "issue", ())

    assert [entry.method for entry in requests_mock.request_history] == [
        "DELETE",
        "DELETE",
    ]


def test_github_post_comment_returns_the_receipt_without_timestamps(
    requests_mock: Any,
) -> None:
    requests_mock.post(
        f"{GITHUB_BASE_URL}/repos/octocat/sandbox/issues/30/comments",
        status_code=201,
        json=_github_comment(11, "a document", AGENT_LOGIN, AGENT_ID),
    )

    posted = _github().post_comment(
        30, "issue", "a document", claim_marker_for("implement#30/1")
    )

    assert posted.comment_id == 11
    assert posted.created_at == ""
    assert posted.updated_at is None


# -- through the Jira port --------------------------------------------------


def _jira() -> JiraTracker:
    return JiraTracker(
        project="PROJ",
        client=JiraClient("jira-token-secret", base_url=JIRA_BASE_URL, email="a@b.test"),
        agent_login="Agent Display",
        account_id=AGENT_ACCOUNT,
        sleep=lambda _seconds: None,
        now=lambda: 0.0,
    )


def _jira_comment(comment_id: int, body: str, account: str) -> dict[str, Any]:
    return {
        "id": str(comment_id),
        "body": body,
        "author": {"accountId": account, "displayName": f"user {account}"},
        "created": f"2026-10-01T00:00:{comment_id % 60:02d}.000+0000",
        "updated": "2026-10-01T00:00:00.000+0000",
    }


def test_jira_comments_page_by_offset_until_the_total(requests_mock: Any) -> None:
    path = f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment"
    first = [_jira_comment(n, "note", "human-1") for n in range(1, 51)]
    second = [_jira_comment(n, "note", "human-1") for n in range(51, 101)]
    requests_mock.get(
        path,
        [
            {"json": {"startAt": 0, "total": 100, "comments": first}},
            {"json": {"startAt": 50, "total": 100, "comments": second}},
        ],
    )

    comments = _jira().list_comments(42, "issue")

    assert len(comments) == 100
    offsets = [entry.qs["startat"] for entry in requests_mock.request_history]
    assert offsets == [["0"], ["50"]]


def test_jira_marker_lookup_reads_the_property_only_for_own_comments(
    requests_mock: Any,
) -> None:
    marker = claim_marker_for("implement#42/1")
    requests_mock.get(
        f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment",
        json={
            "startAt": 0,
            "total": 3,
            "comments": [
                _jira_comment(1, "copied marker text", "human-1"),
                _jira_comment(2, "ours, unmarked", AGENT_ACCOUNT),
                _jira_comment(3, "ours", AGENT_ACCOUNT),
            ],
        },
    )
    requests_mock.get(
        f"{JIRA_BASE_URL}/rest/api/3/comment/2/properties/attempt-marker",
        status_code=404,
        json={},
    )
    requests_mock.get(
        f"{JIRA_BASE_URL}/rest/api/3/comment/3/properties/attempt-marker",
        json={"key": "attempt-marker", "value": marker_property_value(marker)},
    )

    found = _jira().find_comment_by_marker(42, "issue", marker)

    assert found is not None
    assert found.comment_id == 3
    property_reads = [
        entry.path for entry in requests_mock.request_history if "/properties/" in entry.path
    ]
    assert property_reads == [
        "/rest/api/3/comment/2/properties/attempt-marker",
        "/rest/api/3/comment/3/properties/attempt-marker",
    ]


def test_jira_label_removal_reads_before_it_writes(requests_mock: Any) -> None:
    issue = f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42"
    requests_mock.get(issue, json={"key": "PROJ-42", "fields": {"labels": ["stale"]}})
    requests_mock.put(issue, status_code=404, json={})

    _jira().remove_label(42, "issue", "stale")
    _jira().remove_label(42, "issue", "never-there")

    assert [entry.method for entry in requests_mock.request_history] == [
        "GET",
        "PUT",
        "GET",
    ]


# -- #966: plural body-marker lookup ----------------------------------------


def test_github_plural_body_marker_lookup_reads_every_page(
    requests_mock: Any,
) -> None:
    """#966: the Agent token note on page two is found; the foreign copy is not."""
    marker = claim_marker_for("implement#30/1")
    tracker = _github()
    rendered = tracker.format_marker(marker)
    body = claim_comment_body(
        "implement#30/1",
        step_effect_key("implement#30/1", "", 0, 1),
        rendered,
        claim_token="token-github-page",
    )
    first = [_github_comment(n, "note", AGENT_LOGIN, AGENT_ID) for n in range(1, 101)]
    second = [
        _github_comment(101, f"copied {rendered}", "someone-else", 7),
        _github_comment(102, body, AGENT_LOGIN, AGENT_ID),
    ]
    requests_mock.get(
        f"{GITHUB_BASE_URL}/repos/octocat/sandbox/issues/30/comments",
        [{"json": first}, {"json": second}],
    )

    found = tracker.find_comments_by_body_marker(30, "issue", marker)

    assert [comment.comment_id for comment in found] == [102]
    assert "token-github-page" in found[0].body


def test_jira_plural_body_marker_lookup_pages_by_account_id(
    requests_mock: Any,
) -> None:
    """#966: Jira plural lookup pages by offset and filters by accountId."""
    marker = claim_marker_for("implement#42/1")
    tracker = _jira()
    rendered = tracker.format_marker(marker)
    body = claim_comment_body(
        "implement#42/1",
        step_effect_key("implement#42/1", "", 0, 1),
        rendered,
        claim_token="token-jira-page",
    )
    first = [_jira_comment(n, "note", "human-1") for n in range(1, 51)]
    second = [_jira_comment(n, "note", "human-1") for n in range(51, 100)]
    second.append(_jira_comment(100, body, AGENT_ACCOUNT))
    requests_mock.get(
        f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment",
        [
            {"json": {"startAt": 0, "total": 100, "comments": first}},
            {"json": {"startAt": 50, "total": 100, "comments": second}},
        ],
    )

    found = tracker.find_comments_by_body_marker(42, "issue", marker)

    assert [comment.comment_id for comment in found] == [100]
    assert "token-jira-page" in found[0].body


def test_jira_recovery_when_marker_property_put_was_interrupted(
    requests_mock: Any, tmp_path: Path
) -> None:
    """#966 Jira window: POST landed, property PUT lost; body+account+token wins."""
    tracker = _jira()
    attempt = "implement#42/1"
    marker = claim_marker_for(attempt)
    body = claim_comment_body(
        attempt,
        step_effect_key(attempt, "", 0, 1),
        tracker.format_marker(marker),
        claim_token="token-jira-window",
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        ledger.open_attempt_if_intake_open(
            attempt,
            effective_configuration={"workflow": "implement"},
            agent_identity_id=None,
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
        requests_mock.post(
            f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment",
            status_code=201,
            json=_jira_comment(9, body, AGENT_ACCOUNT),
        )
        requests_mock.put(
            f"{JIRA_BASE_URL}/rest/api/3/comment/9/properties/attempt-marker",
            status_code=500,
            json={},
        )
        with pytest.raises(RateLimitExhausted):
            tracker.post_claim_comment(42, "issue", body, marker)

        listed = {"startAt": 0, "total": 1, "comments": [_jira_comment(9, body, AGENT_ACCOUNT)]}
        requests_mock.get(
            f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment",
            [
                {"json": listed},
                {"json": listed},
                {"json": listed},
                {"json": {"startAt": 0, "total": 0, "comments": []}},
            ],
        )
        requests_mock.get(
            f"{JIRA_BASE_URL}/rest/api/3/comment/9/properties/attempt-marker",
            status_code=404,
            json={},
        )
        # The singular property-authoritative lookup sees nothing in the
        # window; recovery must not mistake that for absence (#966).
        assert tracker.find_comment_by_marker(42, "issue", marker) is None

        requests_mock.delete(
            f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/comment/9",
            status_code=204,
        )
        requests_mock.put(
            f"{JIRA_BASE_URL}/rest/api/3/issue/PROJ-42/assignee",
            status_code=204,
        )
        recover_unconfirmed_claim(tracker, ledger, attempt, 42, "issue")

        assert ledger.get_attempt(attempt).state == "released"
        methods_paths = [
            (entry.method, entry.path) for entry in requests_mock.request_history
        ]
        assert ("DELETE", "/rest/api/3/issue/proj-42/comment/9") in methods_paths
        assert ("PUT", "/rest/api/3/issue/proj-42/assignee") in methods_paths
    finally:
        ledger.close()
