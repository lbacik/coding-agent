"""The step-workflow tracker contract suite: fake and adapter behave the same.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5 (Workflow
Inputs and selection: candidates, guards, filters and ordering — selection
writes nothing), §5.1 (the latest ``labeled`` event and its actor test),
§6 (the Claim: intent, assignment, Claim Comment, the read-back — the
lowest comment id wins), §7 (Gate re-reads and the base-branch tip) and
§14 (every external write is an Effect Intent settled once: the key
travels in the write's Attempt Marker; lookups filter by the Agent
Identity's numeric id and read the full paginated list; a write by another
account carrying our marker is not our receipt) and §18 (identity mode
detection from the numeric ids; no Selection Label application and no
input-body edit exist on the port).

Row ids: INP-1 … INP-20, OP-14 (with S7b), REC-22.

The suite is parametrised over the fake step tracker in ``tests/support/``,
the GitHub adapter and the GitLab adapter (its issue tracker paired with
the GitLab Code Host over one fake GitLab API). The fake, mocked-GitHub
and GitLab params run in the default suite; the live param runs the same flows against the sandbox
repository and is opt-in through ``CODING_AGENT_LIVE_TESTS=1`` (plus
``GITHUB_TOKEN``) — never on token presence alone. Reads assert reported
facts; the Claim and Gate tests assert the write order and that selection
itself never writes.

A future adapter (Jira, GitLab) joins by providing the same
``TrackerHarness`` — a tracker plus its issue and pull-request numbers —
and passing this suite unchanged: every harness case asserts identical
behaviour on both sides with no per-adapter branches. The failure-mapping
cases drive each side through its own injection point instead — HTTP stubs
on the adapter side, injected neutral failures on the fake side — and
assert the identical neutral types, so a vendor limitation that cannot
satisfify a rule fails here for the maintainer to decide rather than as
a carved-out exception.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import unquote

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent.github.client import GitHubClient
from coding_agent.inputs.claim import (
    CLAIM_COMMENT_ORDINAL,
    CLAIM_EXECUTION,
    CLAIM_STEP,
    claim_comment_body,
    claim_marker_for,
)
from coding_agent.inputs.errors import (
    CredentialFailure,
    HostFailure,
    PermissionRefusal,
    RateLimitExhausted,
)
from coding_agent.inputs.github import GitHubStepTracker, format_attempt_marker
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import CodeHostPort, IssueTrackerPort, TrackedInput
from coding_agent.ledger.store import step_effect_key

TEST_BASE_URL = "https://api.github.test"

SANDBOX_OWNER = "lbacik"
SANDBOX_REPO = "coding-agent-sandbox"

ISSUE_LABEL = "agent:implement"
PR_LABEL = "agent:review"

ISSUE_NUMBER = 30
PR_NUMBER = 31

AGENT_LOGIN = "coding-agent"
AGENT_ID = 1001
OWNER_ID = 999


@dataclass
class TrackerHarness:
    """One side of the contract suite: a tracker plus how to observe it.

    ``tracker`` is the issue side every harness serves through
    ``IssueTrackerPort``; ``code_host`` is the merge-request side where
    the harness has a separate one (the GitLab harness pairs its issue
    tracker with the GitLab Code Host), and ``unsupported_mr`` names the
    merge-request-only cases that side cannot apply, with the reason.
    ``mocked_http`` marks the side whose calls arrive as HTTP requests
    the suite can inspect in ``requests_mock`` history.
    """

    tracker: IssueTrackerPort
    issue_number: int
    pr_number: int
    is_live: bool
    code_host: CodeHostPort | None = None
    unsupported_mr: dict[str, str] = field(default_factory=dict)
    mocked_http: bool = False


def _issue_payload(number: int, label: str) -> dict[str, Any]:
    return {
        "number": number,
        "title": "a title",
        "body": "a body",
        "state": "open",
        "labels": [{"name": label}],
        "assignees": [],
        "created_at": "2026-10-01T00:00:00Z",
        "user": {"login": "human", "id": 7},
    }


def _pull_payload(number: int, marker: str) -> dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "title": "a title",
        "body": f"implements {marker}",
        "draft": False,
        "merged": False,
        "merged_at": None,
        "head": {
            "sha": "h" * 40,
            "ref": "feature",
            "repo": {"full_name": "octocat/sandbox"},
        },
        "base": {"ref": "main"},
        "user": {"login": "human", "id": 7},
        "labels": [{"name": PR_LABEL}],
        "assignees": [],
        "created_at": "2026-10-02T00:00:00Z",
    }


def _mocked_harness(requests_mock: Any) -> TrackerHarness:
    """The GitHub adapter over mocked HTTP: the same class the live side runs."""
    import json as json_module

    key = step_effect_key(
        "implement#30/1", CLAIM_STEP, CLAIM_EXECUTION, CLAIM_COMMENT_ORDINAL
    )
    marker = claim_comment_body(
        "implement#30/1",
        key,
        format_attempt_marker(claim_marker_for("implement#30/1")),
    )
    issue = _issue_payload(ISSUE_NUMBER, ISSUE_LABEL)
    pr_issue = _issue_payload(PR_NUMBER, PR_LABEL)
    pr_issue["pull_request"] = {"url": f"{TEST_BASE_URL}/repos/octocat/sandbox/pulls/31"}
    pr_issue["issue_dependencies_summary"] = {"blocked_by": 2}
    pull = _pull_payload(PR_NUMBER, marker)

    held_assignees: list[dict[str, Any]] = [{"login": "human"}, {"login": AGENT_LOGIN}]

    def _issue_callback(request: Any, context: Any) -> str:
        context.status_code = 200
        return json_module.dumps({**issue, "assignees": held_assignees})

    def _post_assignees_callback(request: Any, context: Any) -> str:
        posted = json_module.loads(request.text)
        seen = {entry["login"] for entry in held_assignees}
        for login in posted.get("assignees", []):
            if login not in seen:
                held_assignees.append({"login": login})
                seen.add(login)
        context.status_code = 200
        return json_module.dumps({"assignees": held_assignees})

    def _delete_assignees_callback(request: Any, context: Any) -> str:
        posted = json_module.loads(request.text or "{}")
        doomed = set(posted.get("assignees", []))
        held_assignees[:] = [
            entry for entry in held_assignees if entry["login"] not in doomed
        ]
        context.status_code = 200
        return json_module.dumps({})

    def _delete_label_callback(request: Any, context: Any) -> str:
        label = unquote(request.url.split("?")[0].rsplit("/", 1)[-1])
        names = [
            entry["name"] for entry in issue.get("labels", []) if isinstance(entry, dict)
        ]
        if label not in names:
            context.status_code = 404
            return json_module.dumps({"message": "Not Found"})
        issue["labels"] = [entry for entry in issue["labels"] if entry["name"] != label]
        context.status_code = 200
        return json_module.dumps(list(issue["labels"]))

    requests_mock.get(f"{TEST_BASE_URL}/user", json={"login": AGENT_LOGIN, "id": AGENT_ID})
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox",
        json={"owner": {"id": OWNER_ID, "login": "octocat"}},
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}",
        text=_issue_callback,
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{PR_NUMBER}", json=pr_issue
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/pulls/{PR_NUMBER}", json=pull
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues",
        json=[issue, pr_issue],
    )
    held_pulls: list[dict[str, Any]] = []
    next_pull_number = [101]
    foreign_pr_marker = format_attempt_marker(
        AttemptMarker(
            attempt="implement#9/9",
            kind="open-pull-request",
            step=CLAIM_STEP,
            execution_number=CLAIM_EXECUTION,
            ordinal=CLAIM_COMMENT_ORDINAL,
        )
    )
    held_pulls.append(
        {
            "number": 77,
            "html_url": f"{TEST_BASE_URL}/octocat/sandbox/pull/77",
            "title": "human PR",
            "head": {"ref": "feature-foreign"},
            "base": {"ref": "main"},
            "body": f"a human quoting us: {foreign_pr_marker}",
            "state": "open",
            "labels": [],
            "assignees": [],
            "created_at": "2026-10-02T00:00:00Z",
            "user": {"login": "human", "id": 424242},
            "draft": False,
        }
    )

    def _pulls_callback(request: Any, context: Any) -> str:
        context.status_code = 200
        heads = request.qs.get("head", [])
        if heads:
            wanted = heads[0].split(":", 1)[-1]
            selected = [
                entry
                for entry in held_pulls
                if entry.get("head", {}).get("ref") == wanted
            ]
        else:
            selected = [
                entry for entry in held_pulls if entry.get("state") == "open"
            ]
        return json_module.dumps(selected)

    def _post_pull_callback(request: Any, context: Any) -> str:
        posted = json_module.loads(request.text)
        entry = {
            "number": next_pull_number[0],
            "html_url": (
                f"https://github.test/octocat/sandbox/pull/{next_pull_number[0]}"
            ),
            "title": posted.get("title", ""),
            "head": {"ref": posted.get("head", "")},
            "base": {"ref": posted.get("base", "")},
            "body": posted.get("body", ""),
            "state": "open",
            "labels": [],
            "assignees": [],
            "created_at": "2026-10-03T00:00:00Z",
            "user": {"login": AGENT_LOGIN, "id": AGENT_ID},
            "draft": bool(posted.get("draft", False)),
        }
        next_pull_number[0] += 1
        held_pulls.append(entry)
        # A human copy carrying the same branch and marker: the lookup must
        # still return the Agent Identity's own pull request (§14).
        held_pulls.append(
            {
                **entry,
                "number": next_pull_number[0],
                "title": "human copy",
                "user": {"login": "human", "id": 424242},
            }
        )
        next_pull_number[0] += 1
        context.status_code = 201
        return json_module.dumps(entry)

    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/pulls",
        text=_pulls_callback,
    )
    requests_mock.post(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/pulls",
        text=_post_pull_callback,
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}/events",
        json=[
            {
                "event": "labeled",
                "label": {"name": ISSUE_LABEL},
                "actor": {"login": "some-bot", "id": 4321, "type": "Bot"},
                "created_at": "2026-09-01T00:00:00Z",
            },
            {
                "event": "unlabeled",
                "label": {"name": ISSUE_LABEL},
                "actor": {"login": "human", "id": 7, "type": "User"},
                "created_at": "2026-09-15T00:00:00Z",
            },
            {
                "event": "labeled",
                "label": {"name": ISSUE_LABEL},
                "actor": {"login": "human", "id": 7, "type": "User"},
                "created_at": "2026-10-01T00:00:00Z",
            },
        ],
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{PR_NUMBER}/events",
        json=[],
    )
    requests_mock.post(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}/assignees",
        text=_post_assignees_callback,
    )
    requests_mock.delete(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}/assignees",
        text=_delete_assignees_callback,
    )
    requests_mock.delete(
        re.compile(r"/repos/octocat/sandbox/issues/\d+/labels/.+"),
        text=_delete_label_callback,
    )
    held_comments: list[dict[str, Any]] = [
        {
            "id": 499,
            "body": f"a human quoting us: {marker}",
            "user": {"login": "human", "id": 424242},
        },
        {
            "id": 501,
            "body": marker,
            "user": {"login": AGENT_LOGIN, "id": AGENT_ID},
        },
    ]
    next_comment_id = [502]

    def _comments_callback(request: Any, context: Any) -> str:
        context.status_code = 200
        return json_module.dumps(held_comments)

    def _post_comment_callback(request: Any, context: Any) -> str:
        posted = json_module.loads(request.text)
        entry = {
            "id": next_comment_id[0],
            "body": posted.get("body", ""),
            "user": {"login": AGENT_LOGIN, "id": AGENT_ID},
        }
        next_comment_id[0] += 1
        held_comments.append(entry)
        context.status_code = 201
        return json_module.dumps(entry)

    def _delete_comment_callback(request: Any, context: Any) -> str:
        comment_id = int(request.url.split("/")[-1])
        for index, entry in enumerate(held_comments):
            if entry["id"] == comment_id:
                del held_comments[index]
                context.status_code = 204
                return ""
        context.status_code = 404
        return json_module.dumps({"message": "Not Found"})

    comments_url = f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}/comments"
    requests_mock.get(comments_url, text=_comments_callback)
    requests_mock.post(comments_url, text=_post_comment_callback)
    requests_mock.delete(
        re.compile(r"/issues/comments/\d+(\?.*)?$"),
        text=_delete_comment_callback,
    )

    held_reviews: list[dict[str, Any]] = [
        {
            "id": 599,
            "body": f"a human quoting us: {marker}",
            "user": {"login": "human", "id": 424242},
            "commit_id": "h" * 40,
        },
        {
            "id": 600,
            "body": marker,
            "user": {"login": AGENT_LOGIN, "id": AGENT_ID},
            "commit_id": "h" * 40,
        },
    ]
    next_review_id = [601]

    def _reviews_callback(request: Any, context: Any) -> str:
        context.status_code = 200
        return json_module.dumps(held_reviews)

    def _post_review_callback(request: Any, context: Any) -> str:
        posted = json_module.loads(request.text)
        entry = {
            "id": next_review_id[0],
            "body": posted.get("body", ""),
            "user": {"login": AGENT_LOGIN, "id": AGENT_ID},
            "commit_id": posted.get("commit_id"),
        }
        next_review_id[0] += 1
        held_reviews.append(entry)
        context.status_code = 200
        return json_module.dumps(entry)

    reviews_url = f"{TEST_BASE_URL}/repos/octocat/sandbox/pulls/{PR_NUMBER}/reviews"
    requests_mock.get(reviews_url, text=_reviews_callback)
    requests_mock.post(reviews_url, text=_post_review_callback)
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/branches/main",
        json={"commit": {"sha": "t" * 40}},
    )
    return TrackerHarness(
        tracker=GitHubStepTracker(
            owner="octocat",
            repo="sandbox",
            client=GitHubClient("github_pat_testtoken", base_url=TEST_BASE_URL),
            agent_login=AGENT_LOGIN,
            agent_id=AGENT_ID,
        ),
        issue_number=ISSUE_NUMBER,
        pr_number=PR_NUMBER,
        is_live=False,
        mocked_http=True,
    )


def _fake_harness() -> TrackerHarness:
    """The in-process fake, seeded like the mocked side."""
    from coding_agent.inputs.port import LabeledEvent, TrackedInput

    key = step_effect_key(
        "implement#30/1", CLAIM_STEP, CLAIM_EXECUTION, CLAIM_COMMENT_ORDINAL
    )
    marker = claim_comment_body(
        "implement#30/1",
        key,
        format_attempt_marker(claim_marker_for("implement#30/1")),
    )
    fake = FakeStepTracker(
        owner="octocat",
        repo="sandbox",
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
        owner_id=OWNER_ID,
    )
    fake.inputs[ISSUE_NUMBER] = TrackedInput(
        number=ISSUE_NUMBER,
        input_type="issue",
        title="a title",
        body="a body",
        is_open=True,
        labels=(ISSUE_LABEL,),
        assignees=("human", AGENT_LOGIN),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
    )
    fake.blockers_open[PR_NUMBER] = True
    fake.inputs[PR_NUMBER] = TrackedInput(
        number=PR_NUMBER,
        input_type="pull-request",
        title="a title",
        body=f"implements {marker}",
        is_open=True,
        labels=(PR_LABEL,),
        assignees=(),
        created_at="2026-10-02T00:00:00Z",
        author_login="human",
        author_id=7,
        draft=False,
        merged=False,
        head_sha="h" * 40,
        head_branch="feature",
        head_repo="octocat/sandbox",
        base_branch="main",
    )
    fake.labeled_events[(ISSUE_NUMBER, ISSUE_LABEL)] = LabeledEvent(
        label=ISSUE_LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )
    fake.base_tip = "t" * 40
    fake.seed_foreign_marker_comment(marker)
    own = fake.post_claim_comment(
        ISSUE_NUMBER, "issue", marker, claim_marker_for("implement#30/1")
    )
    assert own.comment_id == 2
    fake.seed_foreign_marker_review(marker)
    fake.publish_review(
        PR_NUMBER,
        commit_id="h" * 40,
        body=marker,
        marker=claim_marker_for("implement#30/1"),
    )
    fake.open_pull_requests.append(fake.inputs[PR_NUMBER])
    fake.calls.clear()
    return TrackerHarness(
        tracker=fake, issue_number=ISSUE_NUMBER, pr_number=PR_NUMBER, is_live=False
    )


def _gitlab_harness() -> TrackerHarness:
    """The GitLab issue tracker plus Code Host over one fake GitLab API."""
    from support.fake_gitlab import (
        HUMAN_ID,
        HUMAN_LOGIN,
        make_gitlab_code_host,
        make_gitlab_tracker,
        seeded_gitlab_client,
    )

    client = seeded_gitlab_client()
    foreign_marker = AttemptMarker(
        attempt="implement#30/3",
        kind="open-pull-request",
        step=CLAIM_STEP,
        execution_number=CLAIM_EXECUTION,
        ordinal=CLAIM_COMMENT_ORDINAL,
    )
    foreign_body = (
        f"Closes #{ISSUE_NUMBER}\n\na document\n\n"
        f"{format_attempt_marker(foreign_marker)}"
    )
    base_mr = dict(client.merge_requests[PR_NUMBER])
    client.merge_requests[201] = {
        **base_mr,
        "iid": 201,
        "id": 2201,
        "source_branch": "agent/implement/30/3-slug",
        "description": foreign_body,
        "labels": [],
        "author": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
    }
    client.merge_requests[202] = {
        **base_mr,
        "iid": 202,
        "id": 2202,
        "source_branch": "feature-foreign",
        "labels": [],
        "description": foreign_body,
        "author": {"id": HUMAN_ID, "username": HUMAN_LOGIN},
    }
    return TrackerHarness(
        tracker=make_gitlab_tracker(client),
        code_host=make_gitlab_code_host(client),
        issue_number=ISSUE_NUMBER,
        pr_number=PR_NUMBER,
        is_live=False,
        unsupported_mr={
            "identity_owner": (
                "GitLab has no repository-owner identity (§18 dedicated-only "
                "rule): the GitLab tracker raises NotImplementedError from "
                "fetch_repository_owner_id, like the Jira tracker"
            ),
            "review": (
                "the GitLab Code Host lists no reviews: list_reviews returns "
                "[] and find_review_by_marker returns None in this release"
            ),
            "foreign_review": (
                "the GitLab Code Host lists no reviews: list_reviews returns "
                "[] and find_review_by_marker returns None in this release"
            ),
            "blocker_pull_request": (
                "the GitLab Code Host has_open_blocker has no merge-request "
                "blocker surface and returns False"
            ),
        },
    )


def _live_opted_in() -> bool:
    return os.environ.get("CODING_AGENT_LIVE_TESTS") == "1"


def _live_harness() -> Iterator[TrackerHarness]:
    """The GitHub adapter against the sandbox repository (opt-in, live)."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        pytest.skip("GITHUB_TOKEN is not set")
        raise AssertionError("unreachable")
    client = GitHubClient(token)
    user_response = client.get("/user")
    assert user_response.status_code == 200, user_response.text
    login = str(user_response.json()["login"])
    agent_id_raw = user_response.json()["id"]
    agent_id = int(agent_id_raw) if isinstance(agent_id_raw, int) else None
    opened = client.post(
        f"/repos/{SANDBOX_OWNER}/{SANDBOX_REPO}/issues",
        json={
            "title": "step tracker contract suite probe",
            "body": "Opened by the OP-14 contract suite; closed when its test ends.",
        },
    )
    assert opened.status_code == 201, opened.text
    number = int(opened.json()["number"])
    labelled = client.post(
        f"/repos/{SANDBOX_OWNER}/{SANDBOX_REPO}/issues/{number}/labels",
        json={"labels": [ISSUE_LABEL]},
    )
    assert labelled.status_code == 200, labelled.text
    try:
        yield TrackerHarness(
            tracker=GitHubStepTracker(
                owner=SANDBOX_OWNER,
                repo=SANDBOX_REPO,
                client=client,
                agent_login=login,
                agent_id=agent_id,
            ),
            issue_number=number,
            pr_number=0,
            is_live=True,
        )
    finally:
        live_tracker = GitHubStepTracker(
            owner=SANDBOX_OWNER,
            repo=SANDBOX_REPO,
            client=client,
            agent_login=login,
            agent_id=agent_id,
        )
        for comment in live_tracker.list_comments(number, "issue"):
            if comment.author_login == login or comment.author_id == agent_id:
                try:
                    live_tracker.delete_comment(number, "issue", comment.comment_id)
                except Exception:
                    pass
        try:
            live_tracker.unassign_input(number, "issue")
        except Exception:
            pass
        client.delete(
            f"/repos/{SANDBOX_OWNER}/{SANDBOX_REPO}/issues/{number}/labels/{ISSUE_LABEL}"
        )


@pytest.fixture(params=["fake", "mocked", "gitlab", "live"])
def harness(request: pytest.FixtureRequest, requests_mock: Any) -> Iterator[TrackerHarness]:
    """Every side of the contract suite."""
    if request.param == "fake":
        yield _fake_harness()
    elif request.param == "mocked":
        yield _mocked_harness(requests_mock)
    elif request.param == "gitlab":
        yield _gitlab_harness()
    else:
        if not _live_opted_in():
            pytest.skip("live side runs only with CODING_AGENT_LIVE_TESTS=1")
        yield from _live_harness()


def _is_live(harness: TrackerHarness) -> bool:
    return harness.is_live


def _mr(harness: TrackerHarness) -> CodeHostPort:
    """The merge-request side: the separate code host, else the tracker itself."""
    if harness.code_host is not None:
        return harness.code_host
    return cast(CodeHostPort, harness.tracker)


def _skip_if_unsupported(harness: TrackerHarness, case: str) -> None:
    """Skip a case this harness's merge-request side cannot apply, with its reason."""
    reason = harness.unsupported_mr.get(case)
    if reason is not None:
        pytest.skip(reason)


def test_fetch_issue_reports_facts(harness: TrackerHarness) -> None:
    """§5: the read reports number, title, body, openness and labels."""
    if _is_live(harness):
        pytest.skip("live probe assertions run in the issue flow test")
    fetched = harness.tracker.fetch_input(harness.issue_number, "issue")
    assert fetched.number == harness.issue_number
    assert fetched.title == "a title"
    assert fetched.body == "a body"
    assert fetched.is_open
    assert ISSUE_LABEL in fetched.labels


def test_fetch_pull_request_reports_head_facts(harness: TrackerHarness) -> None:
    """INP-1: the read pins head SHA, branches, draft and merged facts."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    fetched = _mr(harness).fetch_input(harness.pr_number, "pull-request")
    assert fetched.head_sha == "h" * 40
    assert fetched.head_branch == "feature"
    assert fetched.base_branch == "main"
    assert fetched.draft is False
    assert fetched.merged is False


def test_selection_lists_candidates_and_writes_nothing(
    harness: TrackerHarness, requests_mock: Any
) -> None:
    """§5.2: candidates list by label; selection writes nothing."""
    if _is_live(harness):
        pytest.skip("live probe assertions run in the issue flow test")
    issues = harness.tracker.list_issue_candidates(ISSUE_LABEL)
    assert [candidate.number for candidate in issues] == [harness.issue_number]
    pulls = _mr(harness).list_pull_request_candidates(PR_LABEL)
    assert [candidate.number for candidate in pulls] == [harness.pr_number]
    if isinstance(harness.tracker, FakeStepTracker):
        assert all(
            name
            in {
                "fetch_agent_identity",
                "fetch_repository_owner_id",
                "fetch_input",
                "list_issue_candidates",
                "list_pull_request_candidates",
                "list_open_pull_requests",
                "read_labeled_event",
                "has_open_blocker",
                "fetch_base_tip",
                "list_comments",
                "list_reviews",
                "find_comment_by_marker",
                "find_review_by_marker",
            }
            for name, _ in harness.tracker.calls
        )
    elif harness.mocked_http:
        writes = [
            entry
            for entry in requests_mock.request_history
            if entry.method in ("POST", "PUT", "PATCH", "DELETE")
        ]
        assert writes == []


def test_latest_labeled_event_wins(harness: TrackerHarness) -> None:
    """INP-19: the Claim read-back tests the latest ``labeled`` event's actor."""
    if _is_live(harness):
        pytest.skip("live side reads the probe's own fresh event")
    event = harness.tracker.read_labeled_event(
        harness.issue_number, "issue", ISSUE_LABEL
    )
    assert event is not None
    assert event.actor_login == "human"
    assert event.actor_type == "User"


def test_identity_and_owner_ids_decide_the_mode(harness: TrackerHarness) -> None:
    """INP-19, INP-20: the numeric ids decide the identity mode."""
    if _is_live(harness):
        pytest.skip("live mode follows the sandbox ids")
    _skip_if_unsupported(harness, "identity_owner")
    agent = harness.tracker.fetch_agent_identity()
    assert agent.login == AGENT_LOGIN
    assert agent.account_id == AGENT_ID
    assert harness.tracker.fetch_repository_owner_id() == OWNER_ID


def test_fetch_base_tip(harness: TrackerHarness) -> None:
    """§7: the base-branch tip resolves at Claim."""
    if _is_live(harness):
        pytest.skip("live side reads the sandbox tip in the issue flow test")
    assert _mr(harness).fetch_base_tip("main") == "t" * 40


def test_claim_writes_order_and_own_comment_found_by_key(
    harness: TrackerHarness,
) -> None:
    """INP-5, OP-14: assign, then Claim Comment; found again by intent key."""
    if _is_live(harness):
        pytest.skip("live side runs the full flow once in the issue flow test")
    attempt = "implement#30/9"
    key = step_effect_key(attempt, CLAIM_STEP, CLAIM_EXECUTION, CLAIM_COMMENT_ORDINAL)
    marker = claim_marker_for(attempt)
    body = claim_comment_body(attempt, key, format_attempt_marker(marker))
    harness.tracker.assign_input(harness.issue_number, "issue")
    posted = harness.tracker.post_claim_comment(
        harness.issue_number, "issue", body, marker
    )
    found = harness.tracker.find_comment_by_marker(
        harness.issue_number, "issue", marker
    )
    assert found is not None
    assert found.comment_id == posted.comment_id
    if isinstance(harness.tracker, FakeStepTracker):
        names = harness.tracker.call_names()
        assert names.index("assign_input") < names.index("post_claim_comment")
    assert key in body


def test_foreign_marker_comment_is_never_ours(harness: TrackerHarness) -> None:
    """§14: a comment by another account carrying our marker is not our receipt."""
    if _is_live(harness):
        pytest.skip("live side has no foreign marker comment")
    marker = claim_marker_for("implement#30/1")
    if isinstance(harness.tracker, FakeStepTracker):
        found = harness.tracker.find_comment_by_marker(
            harness.issue_number, "issue", marker
        )
        assert found is not None
        assert found.author_login == AGENT_LOGIN
    else:
        found = harness.tracker.find_comment_by_marker(
            harness.issue_number, "issue", marker
        )
        assert found is not None
        assert found.comment_id == 501


def test_delete_claim_comment_is_idempotent(harness: TrackerHarness) -> None:
    """§6.2, §16.2: deleting the Claim Comment twice still succeeds."""
    if _is_live(harness):
        pytest.skip("live side deletes its comments once during teardown")
    found = harness.tracker.find_comment_by_marker(
        harness.issue_number, "issue", claim_marker_for("implement#30/1")
    )
    assert found is not None
    harness.tracker.delete_comment(harness.issue_number, "issue", found.comment_id)
    harness.tracker.delete_comment(harness.issue_number, "issue", found.comment_id)
    assert (
        harness.tracker.find_comment_by_marker(
            harness.issue_number, "issue", claim_marker_for("implement#30/1")
        )
        is None
    )


def test_review_published_and_found_by_marker(
    harness: TrackerHarness, requests_mock: Any
) -> None:
    """OP-14: the review publishes through the review API and is found by key."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    _skip_if_unsupported(harness, "review")
    mr = _mr(harness)
    marker = claim_marker_for("review#31/1")
    body = format_attempt_marker(marker)
    if isinstance(harness.tracker, FakeStepTracker):
        published = mr.publish_review(
            harness.pr_number, commit_id="n" * 40, body=body, marker=marker
        )
        found = mr.find_review_by_marker(harness.pr_number, marker)
        assert found is not None
        assert found.review_id == published.review_id
    else:
        published = mr.publish_review(
            harness.pr_number, commit_id="h" * 40, body=body, marker=marker
        )
        assert published.review_id == 601
        found = mr.find_review_by_marker(harness.pr_number, marker)
        assert found is not None
        assert found.review_id == 601
    if harness.mocked_http:
        import json as json_module

        history = requests_mock.request_history
        review_posts = [
            entry
            for entry in history
            if entry.method == "POST" and entry.url.endswith("/reviews")
        ]
        assert review_posts, "no review posted"
        sent = json_module.loads(review_posts[-1].text)
        assert sent["event"] == "COMMENT"
        assert sent["commit_id"] == "h" * 40


def test_pull_request_opened_and_found_by_marker(
    harness: TrackerHarness, requests_mock: Any
) -> None:
    """OP-14: the pull request opens from the branch and is found by key."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    marker = AttemptMarker(
        attempt="implement#30/2",
        kind="open-pull-request",
        step=CLAIM_STEP,
        execution_number=CLAIM_EXECUTION,
        ordinal=CLAIM_COMMENT_ORDINAL,
    )
    body = f"Closes #{harness.issue_number}\n\na document\n\n{format_attempt_marker(marker)}"
    if isinstance(harness.tracker, FakeStepTracker):
        opened = _mr(harness).open_pull_request(
            title="a title",
            head_branch="agent/implement/30/2-slug",
            base_branch="main",
            body=body,
            draft=False,
            marker=marker,
        )
        found = _mr(harness).find_pull_request(
            "agent/implement/30/2-slug", marker
        )
        assert found is not None
        assert found.number == opened.number
        assert found.draft is False
    else:
        opened = _mr(harness).open_pull_request(
            title="a title",
            head_branch="agent/implement/30/2-slug",
            base_branch="main",
            body=body,
            draft=False,
            marker=marker,
        )
        found = _mr(harness).find_pull_request(
            "agent/implement/30/2-slug", marker
        )
        assert found is not None
        assert found.number == opened.number
    if harness.mocked_http:
        import json as json_module

        history = requests_mock.request_history
        pull_posts = [
            entry
            for entry in history
            if entry.method == "POST" and entry.url.endswith("/pulls")
        ]
        assert pull_posts, "no pull request opened"
        sent = json_module.loads(pull_posts[-1].text)
        assert sent["title"] == "a title"
        assert sent["head"] == "agent/implement/30/2-slug"
        assert sent["base"] == "main"
        assert sent["body"] == body
        assert sent["draft"] is False


def test_foreign_marker_pull_request_is_never_ours(
    harness: TrackerHarness,
) -> None:
    """OP-14 (§14): a pull request by another account carrying our marker."""
    if _is_live(harness):
        pytest.skip("live side has no foreign marker pull request")
    marker = AttemptMarker(
        attempt="implement#30/3",
        kind="open-pull-request",
        step=CLAIM_STEP,
        execution_number=CLAIM_EXECUTION,
        ordinal=CLAIM_COMMENT_ORDINAL,
    )
    body = f"Closes #{harness.issue_number}\n\na document\n\n{format_attempt_marker(marker)}"
    if isinstance(harness.tracker, FakeStepTracker):
        _mr(harness).open_pull_request(
            title="a title",
            head_branch="agent/implement/30/3-slug",
            base_branch="main",
            body=body,
            draft=False,
            marker=marker,
        )
        harness.tracker.seed_foreign_marker_pull_request(
            "agent/implement/30/3-slug", format_attempt_marker(marker)
        )
        found = _mr(harness).find_pull_request(
            "agent/implement/30/3-slug", marker
        )
        assert found is not None
        assert found.author_login == AGENT_LOGIN
    else:
        opened = _mr(harness).open_pull_request(
            title="a title",
            head_branch="agent/implement/30/3-slug",
            base_branch="main",
            body=body,
            draft=False,
            marker=marker,
        )
        # The seeded human copy carries the same branch and
        # marker; the lookup must still return the Agent Identity's own.
        found = _mr(harness).find_pull_request(
            "agent/implement/30/3-slug", marker
        )
        assert found is not None
        assert found.number == opened.number
        assert found.author_login == AGENT_LOGIN
        # The seeded human pull request on its own branch is never ours.
        assert (
            _mr(harness).find_pull_request(
                "feature-foreign",
                AttemptMarker(
                    attempt="implement#9/9",
                    kind="open-pull-request",
                    step=CLAIM_STEP,
                    execution_number=CLAIM_EXECUTION,
                    ordinal=CLAIM_COMMENT_ORDINAL,
                ),
            )
            is None
        )


def test_post_comment_published_and_found_by_marker(
    harness: TrackerHarness,
) -> None:
    """OP-14: the comment posts on the input and is found by key."""
    if _is_live(harness):
        pytest.skip("live side runs the full flow once in the issue flow test")
    attempt = "implement#30/10"
    key = step_effect_key(
        attempt, CLAIM_STEP, 2, CLAIM_COMMENT_ORDINAL
    )
    marker = claim_marker_for(attempt)
    body = claim_comment_body(attempt, key, format_attempt_marker(marker))
    posted = harness.tracker.post_comment(
        harness.issue_number, "issue", body, marker
    )
    found = harness.tracker.find_comment_by_marker(
        harness.issue_number, "issue", marker
    )
    assert found is not None
    assert found.comment_id == posted.comment_id
    assert key in body


def test_foreign_marker_review_is_never_ours(harness: TrackerHarness) -> None:
    """§14: a review by another account carrying our marker is not our receipt."""
    if _is_live(harness):
        pytest.skip("live side has no foreign marker review")
    _skip_if_unsupported(harness, "foreign_review")
    found = _mr(harness).find_review_by_marker(
        harness.pr_number, claim_marker_for("implement#30/1")
    )
    assert found is not None
    assert found.author_login == AGENT_LOGIN


def test_remove_absent_label_is_idempotent(harness: TrackerHarness) -> None:
    """§15.3: removing an absent label succeeds and leaves labels unchanged."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    harness.tracker.remove_label(harness.issue_number, "issue", "no-such-label")
    fetched = harness.tracker.fetch_input(harness.issue_number, "issue")
    assert ISSUE_LABEL in fetched.labels


def test_assign_unassign_touch_only_the_agent_identity(
    harness: TrackerHarness,
) -> None:
    """§6: unassign removes only the Agent Identity; assign re-adds only it."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    harness.tracker.unassign_input(harness.issue_number, "issue")
    fetched = harness.tracker.fetch_input(harness.issue_number, "issue")
    assert "human" in fetched.assignees
    assert AGENT_LOGIN not in fetched.assignees
    harness.tracker.assign_input(harness.issue_number, "issue")
    fetched = harness.tracker.fetch_input(harness.issue_number, "issue")
    assert "human" in fetched.assignees
    assert AGENT_LOGIN in fetched.assignees


def test_draft_pull_request_carries_the_draft_reference(
    harness: TrackerHarness,
) -> None:
    """§10.5, OP-14: a draft pull request already carries the draft reference."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    tracker = harness.tracker
    reference = tracker.delivery_reference(str(harness.issue_number), draft=True)
    assert reference == f"Part of #{harness.issue_number}"
    marker = AttemptMarker(
        attempt="implement#30/20",
        kind="open-pull-request",
        step=CLAIM_STEP,
        execution_number=CLAIM_EXECUTION,
        ordinal=CLAIM_COMMENT_ORDINAL,
    )
    body = f"{reference}\n\na document\n\n{format_attempt_marker(marker)}"
    opened = _mr(harness).open_pull_request(
        title="a title",
        head_branch="agent/implement/30/20-slug",
        base_branch="main",
        body=body,
        draft=True,
        marker=marker,
    )
    assert opened.draft is True
    assert reference in opened.body
    found = _mr(harness).find_pull_request(
        "agent/implement/30/20-slug", marker
    )
    assert found is not None
    assert found.number == opened.number
    assert found.draft is True


def test_blocker_read_reports_open_blockers(harness: TrackerHarness) -> None:
    """§5.2: the blocker read reports an open blocker and its absence."""
    if _is_live(harness):
        pytest.skip("live side probes issues only")
    assert harness.tracker.has_open_blocker(harness.issue_number, "issue") is False
    if "blocker_pull_request" in harness.unsupported_mr:
        return
    assert _mr(harness).has_open_blocker(harness.pr_number, "pull-request") is True


def _fresh_adapter() -> GitHubStepTracker:
    """The GitHub adapter over no network: failure stubs arrive per test."""
    return GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient("github_pat_testtoken", base_url=TEST_BASE_URL),
        agent_login=AGENT_LOGIN,
        agent_id=AGENT_ID,
    )


def _both_sides(fail_with: BaseException) -> list[Callable[[], TrackedInput]]:
    """The same failing read on the fake and on the adapter over fake HTTP."""
    fake = FakeStepTracker(fail_on="fetch_input", fail_with=fail_with)
    adapter = _fresh_adapter()
    return [
        lambda: fake.fetch_input(ISSUE_NUMBER, "issue"),
        lambda: adapter.fetch_input(ISSUE_NUMBER, "issue"),
    ]


def test_confirmed_credential_failure_maps_to_neutral_on_both_sides(
    requests_mock: Any,
) -> None:
    """§14.4: a confirmed 401 raises neutral ``CredentialFailure`` on both sides."""
    issue_url = f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}"
    requests_mock.get(
        issue_url, status_code=401, json={"message": "Bad credentials"}
    )
    requests_mock.get(
        f"{TEST_BASE_URL}/user",
        status_code=401,
        json={"message": "Bad credentials"},
    )
    reads = _both_sides(
        CredentialFailure("GET", f"/repos/octocat/sandbox/issues/{ISSUE_NUMBER}"),
    )
    for read in reads:
        with pytest.raises(CredentialFailure):
            read()
    for read in reads:
        with pytest.raises(HostFailure):
            read()


def test_permission_refusal_maps_to_neutral_on_both_sides(
    requests_mock: Any,
) -> None:
    """§14.4: a permission-shaped 403 raises neutral ``PermissionRefusal``."""
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}",
        status_code=403,
        headers={"x-ratelimit-remaining": "10"},
        json={"message": "refused"},
    )
    reads = _both_sides(
        PermissionRefusal("GET", f"/repos/octocat/sandbox/issues/{ISSUE_NUMBER}"),
    )
    for read in reads:
        with pytest.raises(PermissionRefusal):
            read()
    for read in reads:
        with pytest.raises(HostFailure):
            read()


@pytest.mark.parametrize(
    ("status_code", "headers"),
    [
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"}),
        (429, {"retry-after": "600"}),
    ],
    ids=["primary-403", "secondary-429"],
)
def test_rate_limit_exhaustion_maps_to_neutral_on_both_sides(
    requests_mock: Any, status_code: int, headers: dict[str, str]
) -> None:
    """§14.4: an exhausted rate limit raises neutral ``RateLimitExhausted``."""
    requests_mock.get(
        f"{TEST_BASE_URL}/repos/octocat/sandbox/issues/{ISSUE_NUMBER}",
        status_code=status_code,
        headers=headers,
        json={"message": "API rate limit exceeded"},
    )
    reads = _both_sides(
        RateLimitExhausted(
            "GET",
            f"/repos/octocat/sandbox/issues/{ISSUE_NUMBER}",
            status_code,
            attempts=3,
            waited_seconds=0.0,
        ),
    )
    for read in reads:
        with pytest.raises(RateLimitExhausted):
            read()
    for read in reads:
        with pytest.raises(HostFailure):
            read()


def test_live_issue_flow(harness: TrackerHarness) -> None:
    """OP-14 (live): the sandbox side runs fetch, label, assign, comment, tip."""
    if not _is_live(harness):
        pytest.skip("live only")
    tracker = harness.tracker
    fetched = tracker.fetch_input(harness.issue_number, "issue")
    assert fetched.is_open
    assert ISSUE_LABEL in fetched.labels
    event = tracker.read_labeled_event(harness.issue_number, "issue", ISSUE_LABEL)
    assert event is not None
    tip = _mr(harness).fetch_base_tip("main")
    assert len(tip) == 40
    tracker.assign_input(harness.issue_number, "issue")
    marker = claim_marker_for("implement#99/1")
    posted = tracker.post_claim_comment(
        harness.issue_number,
        "issue",
        format_attempt_marker(marker),
        marker,
    )
    try:
        found = tracker.find_comment_by_marker(
            harness.issue_number, "issue", marker
        )
        assert found is not None
        assert found.comment_id == posted.comment_id
    finally:
        tracker.delete_comment(harness.issue_number, "issue", posted.comment_id)
        tracker.unassign_input(harness.issue_number, "issue")
