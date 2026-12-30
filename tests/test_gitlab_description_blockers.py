"""Blockers declared in a GitLab issue description (issue #939).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5.2 (the
open-blocker guard) and §5.3 (``input.description-blockers`` narrows like
the other filters, never authorises). With the setting on, the two forms
the contract names — a ``Blocked by:`` line and a ``Blocked by`` heading
section — count like a native ``is_blocked_by`` link, in every lane that
reads ``has_open_blocker``; with it off or absent, nothing changes and no
extra request is made.

The seam is the real ``GitLabTracker`` over the stateful fake GitLab
client (``tests/support/fake_gitlab.py``), plus a full Selection sweep
through ``sweep_and_claim`` proving an excluded candidate is left
untouched.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from support.fake_gitlab import (
    HUMAN_ID,
    HUMAN_LOGIN,
    FakeGitLabClient,
    make_gitlab_tracker,
    seeded_gitlab_client,
)

from coding_agent.inputs.claim import ClaimConfig, sweep_and_claim
from coding_agent.inputs.errors import StepTrackerError
from coding_agent.ledger.store import RunLedger

NUMBER = 30
BLOCKER = 12
LABEL = "agent:implement"


def _issue(
    client: FakeGitLabClient, iid: int, *, description: str, state: str = "opened"
) -> dict[str, Any]:
    """One extra issue in the seeded project."""
    issue = dict(client.issues[NUMBER])
    issue.update({"iid": iid, "id": 3000 + iid, "description": description, "state": state})
    client.issues[iid] = issue
    return issue


def _client_with(description: str, *, blocker_state: str = "opened") -> FakeGitLabClient:
    client = seeded_gitlab_client()
    client.issues[NUMBER]["description"] = description
    _issue(client, BLOCKER, description="the prerequisite", state=blocker_state)
    client.links[NUMBER] = []
    client.calls.clear()
    return client


def _native_open_link() -> dict[str, Any]:
    return {
        "id": 84,
        "iid": 40,
        "issue_link_id": 1,
        "project_id": 77,
        "title": "Issues with auth",
        "state": "opened",
        "link_type": "is_blocked_by",
    }


# -- the setting off: behaviour and requests unchanged -----------------------


def test_off_by_default_declared_blocker_does_not_exclude_and_is_not_read() -> None:
    """§5.2/§5.3: absent setting, a declared blocker is invisible."""
    client = _client_with("Blocked by: #12")
    tracker = make_gitlab_tracker(client)
    assert tracker.has_open_blocker(NUMBER, "issue") is False
    assert client.calls == ["GET /projects/77/issues/30/links"]


def test_explicit_false_overrides_a_tracker_enabled_by_construction() -> None:
    """An explicit per-Workflow ``false`` wins over the tracker default."""
    client = _client_with("Blocked by: #12")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue", description_blockers=False) is False
    assert not any("/issues/12" in call for call in client.calls)


def test_native_link_counts_whatever_the_setting() -> None:
    """§5.2: a native ``is_blocked_by`` link counts with the setting off."""
    client = _client_with("no declaration here")
    client.links[NUMBER] = [_native_open_link()]
    tracker = make_gitlab_tracker(client)
    assert tracker.has_open_blocker(NUMBER, "issue") is True
    assert tracker.has_open_blocker(NUMBER, "issue", description_blockers=True) is True


# -- the two declared forms ----------------------------------------------------


@pytest.mark.parametrize(
    ("description", "blocker_state", "expected"),
    [
        ("Blocked by: #12", "opened", True),
        ("Blocked by: #12", "closed", False),
        ("blocked by: #12, #99", "opened", True),
        ("Some work.\n\nBlocked by: #12", "opened", True),
        ("## Blocked by\n\n- #12\n- #15\n", "opened", True),
        ("# Blocked by\n#12 is still open\n", "opened", True),
        ("## BLOCKED BY\n\n#12\n\n## Notes\nsee #99\n", "opened", True),
        ("Blocked by\n---\n\n- #12\n", "opened", True),
        ("## Blocked by\n\n- #12\n---\n", "opened", True),
        ("## Blocked by\n\nNone - can start immediately\n", "opened", False),
        ("Blocked by: None\n", "opened", False),
        ("Depends on #12 after the auth work\n", "opened", False),
        ("after #12\n", "opened", False),
        ("See #12 for context\n", "opened", False),
        ("Blocked by: none\n- #12 on the next line is not declared\n", "opened", False),
        (
            "```\nBlocked by: #12\n```\n",
            "opened",
            False,
        ),
        (
            "## Blocked by\n\n```\n- #12\n```\n",
            "opened",
            False,
        ),
        (
            "~~~\n## Blocked by\n- #12\n~~~\n",
            "opened",
            False,
        ),
    ],
    ids=[
        "line-open",
        "line-closed",
        "line-case-insensitive-multiple",
        "line-after-prose",
        "heading-list",
        "heading-level-one",
        "heading-uppercase-section-ends",
        "setext-heading",
        "thematic-break-after-list-item",
        "heading-none",
        "line-none",
        "depends-on-is-nothing",
        "after-is-nothing",
        "prose-reference-is-nothing",
        "line-form-reads-one-line-only",
        "fenced-line",
        "fenced-ref-in-section",
        "fenced-heading",
    ],
)
def test_declared_forms(
    description: str, blocker_state: str, expected: bool
) -> None:
    """§5.2/§5.3: only the line and heading forms declare a blocker."""
    client = _client_with(description, blocker_state=blocker_state)
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is expected


def test_all_declared_blockers_closed_stops_excluding() -> None:
    """§5.3: once every declared blocker is closed the issue is free."""
    client = _client_with("Blocked by: #12, #15", blocker_state="closed")
    _issue(client, 15, description="also done", state="closed")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is False


def test_one_open_declared_blocker_among_closed_excludes() -> None:
    """§5.3: at least one open declared blocker excludes."""
    client = _client_with("## Blocked by\n\n- #12\n- #15\n", blocker_state="closed")
    _issue(client, 15, description="still open", state="opened")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is True


def test_self_reference_stays_excluded() -> None:
    """§5.3: an issue naming itself simply stays excluded."""
    client = _client_with(f"Blocked by: #{NUMBER}")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is True


def test_cycle_is_not_resolved_recursively() -> None:
    """§5.3: a cycle stays excluded; the Worker does not walk the graph."""
    client = _client_with(f"Blocked by: #{BLOCKER}")
    _issue(client, BLOCKER, description=f"Blocked by: #{NUMBER}")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is True


# -- missing, cross-project and failed reads -----------------------------------


def test_missing_blocker_excludes_and_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """§5.3: a 404 declared blocker counts as open and is logged."""
    client = seeded_gitlab_client()
    client.issues[NUMBER]["description"] = "Blocked by: #12"
    client.links[NUMBER] = []
    client.calls.clear()
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_tracker"):
        assert tracker.has_open_blocker(NUMBER, "issue") is True
    assert "#12" in caplog.text


def test_cross_project_reference_excludes_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """§5.3: another project's reference counts as open, never read locally."""
    client = _client_with("Blocked by: group/other#12", blocker_state="closed")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_tracker"):
        assert tracker.has_open_blocker(NUMBER, "issue") is True
    assert "group/other#12" in caplog.text
    assert not any("/issues/12" in call for call in client.calls)


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Blocked by: https://gitlab.example.com/group/other/-/issues/12", True),
        ("Blocked by: https://gitlab.example.test/group/project/-/issues/12", True),
    ],
    ids=["url-other-open-local-closed-is-irrelevant", "url-same-project-open"],
)
def test_full_url_references(description: str, expected: bool) -> None:
    """§5.3: a full URL names its project; the same project reads locally."""
    client = _client_with(description, blocker_state="opened")
    if "other" in description:
        client.issues[BLOCKER]["state"] = "closed"
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is expected


def test_failed_declared_blocker_read_raises_gitlab_error() -> None:
    """§5.3: a failed blocker read raises, never reads as no blocker."""
    client = _client_with("Blocked by: #12")
    client.forced[("GET", "/projects/77/issues/12")] = (400, {})
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(NUMBER, "issue")
    assert excinfo.value.failure_class == "gitlab"


def test_failed_read_raises_even_when_another_blocker_is_open() -> None:
    """§5.3: every declared blocker is read; a failure anywhere raises."""
    client = _client_with("Blocked by: #12, #13")
    _issue(client, 13, description="unreadable")
    client.forced[("GET", "/projects/77/issues/13")] = (400, {})
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(NUMBER, "issue")
    assert excinfo.value.failure_class == "gitlab"


def test_malformed_blocker_read_raises_gitlab_error() -> None:
    """§5.3: a malformed blocker body raises, never reads as no blocker."""
    client = _client_with("Blocked by: #12")
    client.issues[BLOCKER] = {"iid": BLOCKER}
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(NUMBER, "issue")
    assert excinfo.value.failure_class == "gitlab"


def test_malformed_description_raises_gitlab_error() -> None:
    """§5.3: a non-text description is a malformed read and raises."""
    client = _client_with("Blocked by: #12")
    client.issues[NUMBER]["description"] = 123
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(NUMBER, "issue")
    assert excinfo.value.failure_class == "gitlab"


# -- a full sweep writes nothing ------------------------------------------------


class _FakeCodeHost:
    """The base-tip read a Claim needs; no pull requests."""

    def fetch_base_tip(self, base_branch: str) -> str:
        _ = base_branch
        return "t" * 40

    def list_open_pull_requests(self) -> list[Any]:
        return []


def _claimable_client() -> FakeGitLabClient:
    """Issue 30 claimable in every way except its declared blocker."""
    client = _client_with("## Blocked by\n\n- #12\n")
    issue = client.issues[NUMBER]
    issue["assignees"] = []
    issue["labels"] = [LABEL]
    issue["author"] = {"id": HUMAN_ID, "username": HUMAN_LOGIN}
    client.notes[NUMBER] = []
    client.label_events[NUMBER] = [
        {
            "id": 1,
            "action": "add",
            "label": {"name": LABEL},
            "user": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
            "created_at": "2026-10-01T00:00:00Z",
        }
    ]
    client.calls.clear()
    return client


def _claim_config(tracker: Any, *, description_blockers: bool) -> ClaimConfig:
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": "implement"},
        description_blockers=description_blockers,
    )


def test_sweep_with_open_declared_blocker_claims_nothing_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """§5.2/§5.3: a full sweep over a blocked issue writes nothing."""
    client = _claimable_client()
    tracker = make_gitlab_tracker(client)
    ledger = RunLedger(tmp_path / "ledger.db")
    result = sweep_and_claim(
        tracker,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _claim_config(tracker, description_blockers=True),
    )
    assert result is None
    assert [call for call in client.calls if not call.startswith("GET ")] == []
    assert client.notes[NUMBER] == []
    assert client.issues[NUMBER]["assignees"] == []
