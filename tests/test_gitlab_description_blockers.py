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
    INSTANCE_URL,
    PROJECT_PATH,
    FakeGitLabClient,
    make_gitlab_tracker,
    seeded_gitlab_client,
)

from coding_agent.inputs.claim import ClaimConfig, sweep_and_claim
from coding_agent.inputs.errors import StepTrackerError
from coding_agent.inputs.gitlab_tracker import declared_blockers_in_description
from coding_agent.inputs.queue import list_eligible_inputs
from coding_agent.ledger.store import RunLedger
from coding_agent.workflow.effective import _workflow_record, sha256_effective_core
from coding_agent.workflow.schema import (
    AttemptCeiling,
    InputDecl,
    TargetRepository,
    WorkerSettings,
    Workflow,
    WorkflowConfiguration,
)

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
    # #967: an unsupported reference is logged generically (candidate
    # only), never with its project path, URL or the description.
    assert "group/other#12" not in caplog.text
    assert "not an issue of this project" in caplog.text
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


# -- CommonMark parsing and reference classification (#967) --------------------


@pytest.mark.parametrize(
    ("description", "instance_url", "local", "foreign"),
    [
        ("Blocked by: other#12", INSTANCE_URL, (), ("project-path",)),
        ("Blocked by: project#12", INSTANCE_URL, (), ("project-path",)),
        ("Blocked by: group/project#12", INSTANCE_URL, (12,), ()),
        ("## Blocked by\n\n1. #12\n---\n", INSTANCE_URL, (12,), ()),
        ("## Blocked by\n\n---\n\n- #12\n", INSTANCE_URL, (12,), ()),
        ("## Blocked by\n\n- #12\n\n---\n\n- #15\n", INSTANCE_URL, (12, 15), ()),
        (
            "Blocked by: https://elsewhere.example/group/project/-/issues/12",
            INSTANCE_URL,
            (),
            ("issue-url",),
        ),
        (
            "Blocked by: https://gitlab.example.test/group/project/-/issues/12",
            INSTANCE_URL,
            (12,),
            (),
        ),
        (
            "Blocked by: https://gitlab.example.test/group/project/issues/12",
            INSTANCE_URL,
            (12,),
            (),
        ),
        (
            "Blocked by: https://gitlab.example.test/group/project/-/issues/12",
            "",
            (),
            ("issue-url",),
        ),
        (
            "Blocked by: https://gitlab.example.test/gitlab/group/project/-/issues/12",
            "https://gitlab.example.test/gitlab",
            (12,),
            (),
        ),
        (
            "Blocked by: https://gitlab.example.test/group/project/-/issues/12",
            "https://gitlab.example.test/gitlab",
            (),
            ("issue-url",),
        ),
        ("```\nBlocked by: #12\n", INSTANCE_URL, (), ()),
    ],
    ids=[
        "single-segment-other",
        "single-segment-last-only",
        "bound-project-path",
        "ordered-item-then-thematic-break",
        "thematic-break-then-list-item",
        "thematic-break-between-items",
        "foreign-instance-url",
        "same-instance-url",
        "same-instance-url-without-dash",
        "url-with-empty-instance",
        "same-instance-with-prefix",
        "url-missing-instance-prefix",
        "unclosed-fence",
    ],
)
def test_parser_table_rows(
    description: str,
    instance_url: str,
    local: tuple[int, ...],
    foreign: tuple[str, ...],
) -> None:
    """#967: every table row parses to local iids plus safe foreign kinds."""
    parsed = declared_blockers_in_description(
        description, PROJECT_PATH, instance_url=instance_url
    )
    assert parsed.local == local
    assert parsed.foreign == foreign


@pytest.mark.parametrize(
    ("description", "blocker_state", "expected"),
    [
        ("Blocked by: other#12", "closed", True),
        ("Blocked by: other#12", "opened", True),
        ("Blocked by: project#12", "closed", True),
        ("Blocked by: group/project#12", "opened", True),
        ("Blocked by: group/project#12", "closed", False),
        (
            "Blocked by: https://gitlab.example.test/group/project/issues/12",
            "closed",
            False,
        ),
        (
            "Blocked by: https://gitlab.example.test:443/group/project/-/issues/12",
            "closed",
            False,
        ),
        (
            "Blocked by: https://gitlab.example.com/group/project/-/issues/12",
            "closed",
            True,
        ),
        ("## Blocked by\n\n1. #12\n---\n", "opened", True),
        ("## Blocked by\n\n1. #12\n---\n", "closed", False),
        ("## Blocked by\n\n---\n\n- #12\n", "opened", True),
        ("## Blocked by\n\n---\n\n- #12\n", "closed", False),
        ("```\nBlocked by: #12\n", "opened", False),
        ("   ```\nBlocked by: #12\n   ```\n", "opened", False),
        ("   ```\nBlocked by: #12\n", "opened", False),
        ("- item\n\n  ```\n  Blocked by: #12\n  ```\n", "opened", False),
        ("## Blocked by\n\n- item\n\n  ```\n  #12\n  ```\n", "opened", False),
        ("Blocked by: \\#12", "opened", False),
        ("Blocked by: \\\\#12", "opened", True),
        ("Blocked by: \\\\#12", "closed", False),
        ("Blocked by: `#12`", "opened", False),
        ("## Blocked by\n\n\\#12\n", "opened", False),
        ("## Blocked by\n\n`start\n#12\nend`\n", "opened", False),
        ("> Blocked by: #12\n", "opened", False),
    ],
    ids=[
        "other-closed",
        "other-open",
        "last-segment-closed",
        "bound-path-open",
        "bound-path-closed",
        "same-instance-no-dash-closed",
        "same-instance-default-port-closed",
        "other-instance-closed",
        "ordered-then-break-open",
        "ordered-then-break-closed",
        "break-then-item-open",
        "break-then-item-closed",
        "unclosed-fence",
        "indented-fence",
        "indented-unclosed-fence",
        "fence-in-list-item",
        "fence-in-list-in-section",
        "escaped-hash",
        "even-backslashes-open",
        "even-backslashes-closed",
        "inline-code-span",
        "escaped-hash-in-section",
        "multi-line-code-span-in-section",
        "blockquote-line-form",
    ],
)
def test_commonmark_declared_forms(
    description: str, blocker_state: str, expected: bool
) -> None:
    """#967: CommonMark block structure decides what declares a blocker."""
    client = _client_with(description, blocker_state=blocker_state)
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is expected


@pytest.mark.parametrize(
    "description",
    [
        "Blocked by: #12\n---\n",
        "Blocked by: #12\n===\n",
        "Intro\nBlocked by: #12\n---\n",
        "## Blocked by\n\n<div>\n- #12\n</div>\n",
        "## Blocked by\n\n<details>\n<summary>List</summary>\n- #12\n</details>\n",
        "<div>\nBlocked by: #12\n</div>\n",
    ],
    ids=[
        "setext-dash",
        "setext-equals",
        "setext-second-line",
        "html-div-in-section",
        "html-details-in-section",
        "html-div-line-form",
    ],
)
def test_restored_forms_declare_open_blocker(description: str) -> None:
    """#981: setext heading text and HTML blocks declare again."""
    client = _client_with(description, blocker_state="opened")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is True


def test_restored_form_with_closed_blocker_is_free() -> None:
    """#981: a restored HTML-block declaration reads the blocker state."""
    client = _client_with("## Blocked by\n\n<div>\n- #12\n</div>\n", blocker_state="closed")
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is False


@pytest.mark.parametrize(
    ("description", "blocker_state", "expected"),
    [
        (
            "## Blocked by\n\n[x]: https://gitlab.example.test/group/project/-/issues/12\n",
            "opened",
            True,
        ),
        (
            "## Blocked by\n\n[x]: https://gitlab.example.test/group/project/-/issues/12\n",
            "closed",
            False,
        ),
    ],
    ids=["refdef-open", "refdef-closed"],
)
def test_refdef_destination_declares_through_has_open_blocker(
    description: str, blocker_state: str, expected: bool
) -> None:
    """#981: an in-section link reference definition destination declares."""
    client = _client_with(description, blocker_state=blocker_state)
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is expected


@pytest.mark.parametrize(
    ("description", "local", "foreign"),
    [
        ("Blocked by: #12\n---\n", (12,), ()),
        ("Blocked by: #12\n===\n", (12,), ()),
        ("Intro\nBlocked by: #12\n---\n", (12,), ()),
        ("## Blocked by\n\nNeeds #12\nand #13\n---\n", (12, 13), ()),
        ("## Blocked by\n\n#12\n---\n\n#13\n", (12,), ()),
        ("## Blocked by\n\n## Notes #12\n\n#13\n", (12,), ()),
        ("## Blocked by: #12\n", (), ()),
        ("Blocked by:\n#12\n---\n", (), ()),
        ("<div>\n## Blocked by\n#12\n</div>\n", (), ()),
        ("## Blocked by\n\n> ## Notes #12\n> #13\n", (12, 13), ()),
        ("## Blocked by\n\n- <div>\n  #12\n  </div>\n", (12,), ()),
        (
            "## Blocked by\n\n[x]: https://gitlab.example.test/group/project/-/issues/12\n",
            (12,),
            (),
        ),
        (
            "## Blocked by\n\n[x]: https://elsewhere.example/group/project/-/issues/12\n",
            (),
            ("issue-url",),
        ),
        (
            "## Blocked by\n\n[x]: https://gitlab.example.test/group/project/-/issues/12 \"title #99\"\n",
            (12,),
            (),
        ),
        (
            "## Blocked by\n\n[#99]: https://gitlab.example.test/group/project/-/issues/12\n",
            (12,),
            (),
        ),
        (
            (
                "## Blocked by\n\n[x]: https://gitlab.example.test/group/project/-/issues/12\n"
                "[x]: https://gitlab.example.test/group/project/-/issues/13\n"
            ),
            (12, 13),
            (),
        ),
        (
            "## Blocked by\n\n[x]:\n https://gitlab.example.test/group/project/-/issues/12\n \"title #99\"\n",
            (12,),
            (),
        ),
        (
            "[x]: https://gitlab.example.test/group/project/-/issues/12\n",
            (),
            (),
        ),
        (
            "Blocked by: [x]\n\n[x]: https://gitlab.example.test/group/project/-/issues/12\n",
            (),
            (),
        ),
        (
            "## Blocked by\n\n[x]: https://gitlab.example.test/group/project/-/issues/12 \"#99\"\npara #14\n",
            (12, 14),
            (),
        ),
        (
            "## Blocked by\n\npara [x]: https://gitlab.example.test/group/project/-/issues/12\n",
            (12,),
            (),
        ),
        (
            "## Blocked by\n\n- [x]: https://gitlab.example.test/group/project/-/issues/12\n",
            (12,),
            (),
        ),
        (
            "## Blocked by\n\n> [x]: https://gitlab.example.test/group/project/-/issues/12\n",
            (12,),
            (),
        ),
        ("<!-- Blocked by: #12 -->", (), ()),
        ("## Blocked by\n\n<!--\n#12\n-->\n", (), ()),
        ("## Blocked by\n\n<!-- #12\n#13\n", (), ()),
        ("## Blocked by\n\n<div>\n<!-- #12 -->\n</div>\n", (), ()),
        ("<div>\n<!-- Blocked by: #12 -->\n</div>\n", (), ()),
        ("Blocked by: #12 <!-- #99 -->", (12,), ()),
        ("Blocked by: #12 <!-- #13 --> #14", (12, 14), ()),
        ("Blocked by: `<!--` #12", (12,), ()),
        ("Blocked by: \\<!-- #99 --> #12", (99, 12), ()),
        ("<!-- -->Blocked by: #12", (), ()),
        ("<!--\n-->Blocked by: #12", (), ()),
        ("## Blocked by\n\n<!-- #99 --> #12\n", (12,), ()),
        ("Blocked by: #12 <!-- unclosed #99\n#13\n", (12,), ()),
        ("Blocked by: <!--> #12", (12,), ()),
        ("Blocked by: <!---> #12", (12,), ()),
        ("## Blocked by\n\nsee <!---> #12\n", (12,), ()),
        ("## Blocked by\n\nsee <!--> x\n#12\n", (12,), ()),
        ("## Blocked by\n\n<!--> #12\n", (12,), ()),
        ("Blocked by: <!----> #12", (12,), ()),
    ],
    ids=[
        "setext-dash",
        "setext-equals",
        "setext-second-line",
        "in-section-setext-needs",
        "in-section-setext-ends-section",
        "closing-atx-heading-declares-then-ends",
        "atx-blocked-by-colon-outside-section",
        "blocked-by-colon-then-setext-ref",
        "heading-like-text-in-html-not-heading",
        "blockquote-heading-in-section",
        "html-block-in-list-item",
        "refdef-local",
        "refdef-other-instance",
        "refdef-title-declares-nothing",
        "refdef-label-declares-nothing",
        "refdef-duplicate-labels-both-count",
        "refdef-multiline-destination-title",
        "refdef-out-of-section",
        "shortcut-ref-not-resolved",
        "paragraph-leading-refdef-destination-only",
        "mid-paragraph-refdef-text-is-ordinary",
        "refdef-in-list-item",
        "refdef-in-blockquote-in-section",
        "comment-line-form",
        "comment-multiline-in-section",
        "comment-unclosed-in-section",
        "comment-inside-div",
        "comment-line-form-inside-div",
        "comment-after-ref",
        "refs-around-closed-comment",
        "comment-marker-in-code-span",
        "escaped-comment-marker-is-text",
        "closed-comment-before-line-form",
        "multiline-closed-comment-before-line-form",
        "ref-after-closed-comment-in-section",
        "unclosed-comment-to-segment-end",
        "empty-comment-gt-after-line-form",
        "empty-comment-gt-arrow-after-line-form",
        "empty-comment-gt-arrow-in-section",
        "empty-comment-gt-then-ref-next-line-in-section",
        "empty-comment-gt-in-section",
        "four-dash-comment-after-line-form",
    ],
)
def test_981_parser_rows(
    description: str, local: tuple[int, ...], foreign: tuple[str, ...]
) -> None:
    """#981: heading text, HTML blocks, refdefs and comments follow §5.3."""
    parsed = declared_blockers_in_description(
        description, PROJECT_PATH, instance_url=INSTANCE_URL
    )
    assert parsed.local == local
    assert parsed.foreign == foreign


@pytest.mark.parametrize(
    ("blocker_state", "expected"),
    [("opened", True), ("closed", False)],
    ids=["blocker-open", "blocker-closed"],
)
def test_empty_comment_blocker_counts_through_has_open_blocker(
    blocker_state: str, expected: bool
) -> None:
    """#986: a blocker after ``<!-->`` holds only while that blocker is open."""
    client = _client_with("Blocked by: <!--> #12", blocker_state=blocker_state)
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is expected


def test_foreign_refdef_warning_leaks_neither_url_nor_description(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#981: a foreign refdef destination holds, but leaks nothing to the log."""
    secret_url = "https://user:s3cr3tpass@elsewhere.example/group/project/-/issues/12"
    client = _client_with(
        f"## Blocked by\n\n[x]: {secret_url}\nSENTINELTEXT\n", blocker_state="closed"
    )
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_tracker"):
        assert tracker.has_open_blocker(NUMBER, "issue") is True
    for leaked in (secret_url, "s3cr3tpass", "elsewhere.example", "SENTINELTEXT"):
        assert leaked not in caplog.text
    assert not any("/issues/12" in call for call in client.calls)


def test_unsupported_url_with_credentials_is_held_and_never_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#967: a secret-bearing unsupported URL holds the issue, leaks nothing."""
    secret_url = (
        "https://user:s3cr3tpass@elsewhere.example/group/project/-/issues/12"
        "?token=QUERYSECRET"
    )
    client = _client_with(
        f"Blocked by: {secret_url} SENTINELTEXT", blocker_state="closed"
    )
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with caplog.at_level(logging.WARNING, logger="coding_agent.inputs.gitlab_tracker"):
        assert tracker.has_open_blocker(NUMBER, "issue") is True
    for leaked in (
        secret_url,
        "s3cr3tpass",
        "QUERYSECRET",
        "elsewhere.example",
        "SENTINELTEXT",
        "group/project/-/issues/12",
    ):
        assert leaked not in caplog.text
    assert not any("/issues/12" in call for call in client.calls)


# -- malformed description reads (#967) ----------------------------------------


def test_missing_description_key_raises_gitlab_error() -> None:
    """§5.3: a response without a ``description`` key is malformed, never empty."""
    client = _client_with("Blocked by: #12")
    del client.issues[NUMBER]["description"]
    tracker = make_gitlab_tracker(client, description_blockers=True)
    with pytest.raises(StepTrackerError) as excinfo:
        tracker.has_open_blocker(NUMBER, "issue")
    assert excinfo.value.failure_class == "gitlab"


@pytest.mark.parametrize("description", [None, ""], ids=["null", "empty"])
def test_null_or_empty_description_means_no_declaration(
    description: str | None,
) -> None:
    """§5.3: explicit ``null`` and ``""`` mean no declaration."""
    client = _client_with("Blocked by: #12")
    client.issues[NUMBER]["description"] = description
    tracker = make_gitlab_tracker(client, description_blockers=True)
    assert tracker.has_open_blocker(NUMBER, "issue") is False


# -- absent vs explicit false in the effective record (#967) -------------------


def _description_blockers_record(value: bool | None) -> dict[str, object]:
    """The workflow record of a minimal Workflow declaring ``value``."""
    workflow = Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(
            type="issue", label=LABEL, description_blockers=value
        ),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="preflight",
    )
    config = WorkflowConfiguration(
        version=4,
        target=TargetRepository(
            kind="github",
            repository="OWNER/REPO",
            base_branch="main",
            token_env="GITHUB_TOKEN",
        ),
        models={},
        worker=WorkerSettings(),
        workflows={workflow.id: workflow},
        skills=(),
        source=Path("workflows.yaml"),
    )
    return _workflow_record(workflow, config)


def test_absent_and_false_description_blockers_record_identically() -> None:
    """§5.3/#967: absent and explicit ``false`` pin the same record/digest."""
    absent = _description_blockers_record(None)
    explicit_false = _description_blockers_record(False)
    enabled = _description_blockers_record(True)

    assert absent == explicit_false
    assert sha256_effective_core({"workflow": absent}) == sha256_effective_core(
        {"workflow": explicit_false}
    )
    assert sha256_effective_core({"workflow": absent}) != sha256_effective_core(
        {"workflow": enabled}
    )
    enabled_input = enabled["input"]
    assert isinstance(enabled_input, dict)
    assert enabled_input["description_blockers"] is True


# -- Claim read-back race and queue listing (#967) -----------------------------


def test_blocker_added_before_readback_claims_nothing(tmp_path: Path) -> None:
    """§5.3: a blocker landing between Selection and Claim read-back holds."""
    client = _claimable_client()
    client.issues[NUMBER]["description"] = "Ready to implement\n"
    tracker = make_gitlab_tracker(client)
    original_has_open_blocker = tracker.has_open_blocker
    seen: list[int] = []

    def has_open_blocker_at_readback(
        number: int,
        input_type: Any,
        *,
        description_blockers: bool | None = None,
    ) -> bool:
        seen.append(number)
        result: bool = original_has_open_blocker(
            number, input_type, description_blockers=description_blockers
        )
        if len(seen) == 1:
            # Selection has judged the candidate; the Claim read-back
            # (next call) must see the newly declared blocker.
            client.issues[NUMBER]["description"] = "Blocked by: #12\n"
        return result

    tracker.has_open_blocker = has_open_blocker_at_readback
    ledger = RunLedger(tmp_path / "ledger.db")
    result = sweep_and_claim(
        tracker,
        _FakeCodeHost(),  # type: ignore[arg-type]
        ledger,
        _claim_config(tracker, description_blockers=True),
    )
    assert result is None
    assert len(seen) >= 2
    assert client.notes[NUMBER] == []
    assert client.issues[NUMBER]["assignees"] == []


def test_queue_list_omits_held_issue_until_blocker_closes(tmp_path: Path) -> None:
    """§5.3/#967: ``queue list`` (and so ``next issue``) skips a held issue."""
    client = _claimable_client()
    tracker = make_gitlab_tracker(client)
    ledger = RunLedger(tmp_path / "ledger.db")
    config = _claim_config(tracker, description_blockers=True)

    held = list_eligible_inputs(
        tracker, tracker, ledger, config, identity_mode="dedicated"
    )
    assert held.entries == ()
    assert held.count == 0
    assert held.complete is True

    client.issues[BLOCKER]["state"] = "closed"
    free = list_eligible_inputs(
        tracker, tracker, ledger, config, identity_mode="dedicated"
    )
    assert [entry.number for entry in free.entries] == [NUMBER]
    assert free.count == 1
    assert free.entries[0].number == NUMBER

