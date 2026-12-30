"""Trusted Comments on a pull request's linked issue (ADR 0050).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.5
(declared inputs), §3 (static validation), §7.2 (pinned at the Claim
read-back, outside the Fingerprint) and §7.4 (the comments reach a
step only as declared data, framed and trusted exactly as
``input.comments`` under ADR 0035). The linked issue itself is
resolved by the ADR 0046 rules: Relay record, trusted marker, then
the sole closing reference.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text
from support.workflow_config import load_config

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    attempt_claim,
    pin_claim_linked_issue_comments,
    sweep_and_claim,
)
from coding_agent.inputs.github import format_attempt_marker
from coding_agent.inputs.linked_issue import (
    LinkedIssueCommentsPin,
    linked_issue_comments_summary,
    pin_linked_issue_comments,
    render_linked_issue_comments_block,
)
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    CiActionsJob,
    ClosingIssueReference,
    InputComment,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.relay import RelayConfig
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.fingerprint import compute_fingerprint
from coding_agent.runtime.graph.agent_step import (
    StepAttemptFacts,
    linked_issue_block_for,
    linked_issue_comments_block_for,
)
from coding_agent.runtime.graph.step_opening import resolve_step_inputs
from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    render_relay_section,
)
from coding_agent.runtime.step_finalisation import render_terminal_comment
from coding_agent.workflow.schema import (
    INPUT_LINKED_ISSUE_COMMENTS_REF,
    Agent,
    InputRef,
    WorkflowStep,
)

AGENT_ID = 1001
HUMAN_ID = 7
OWNER_ID = 999
THIRD_PARTY_ID = 44
ISSUE = 42
PULL = 101
SELECTION_LABEL = "agent:review"
RELAY_LABEL = "relay:merge"
HEAD = "a" * 40

PUBLICATION_MARKER = format_attempt_marker(
    AttemptMarker(
        attempt="triage#42/1",
        kind="post-comment",
        step="brief",
        execution_number=2,
        ordinal=0,
    )
)
CLAIM_MARKER = format_attempt_marker(
    AttemptMarker(
        attempt="triage#42/1", kind="claim", step="", execution_number=0, ordinal=1
    )
)
TERMINAL_MARKER = format_attempt_marker(
    AttemptMarker(
        attempt="triage#42/1",
        kind="terminal",
        step="",
        execution_number=0,
        ordinal=0,
    )
)
PUBLICATION_BODY = (
    "## Agent Brief\n\nDo the thing.\n\n"
    "---\n"
    "Attempt: triage#42/1\n"
    "Workflow: triage\n"
    "Step: brief\n"
    "Configuration: abc123\n"
    f"{PUBLICATION_MARKER}"
)


def _tracker() -> FakeStepTracker:
    return FakeStepTracker(owner_id=OWNER_ID)


def _issue(number: int = ISSUE, *, title: str = "Add a greeting") -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=title,
        body="## Acceptance criteria\n- [ ] greet works\n",
        is_open=True,
        labels=(),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=HUMAN_ID,
    )


def _pull(
    *,
    number: int = PULL,
    body: str = "Agent summary, never the issue.",
    labels: tuple[str, ...] = (SELECTION_LABEL,),
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="pull-request",
        title="Implement the greeting",
        body=body,
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=HUMAN_ID,
        head_sha=HEAD,
        head_branch="agent/implement/42/1-add-a-greeting",
        head_repo="octocat/sandbox",
        base_branch="main",
    )


def _comment(
    comment_id: int,
    body: str,
    *,
    author_id: int | None,
    author_login: str = "someone",
    created_at: str = "2026-11-01T00:00:00Z",
    updated_at: str | None = None,
) -> InputComment:
    return InputComment(
        comment_id=comment_id,
        body=body,
        author_login=author_login,
        author_id=author_id,
        marker_present="attempt=" in body,
        created_at=created_at,
        updated_at=updated_at,
    )


def _publication(comment_id: int = 9001) -> InputComment:
    return _comment(
        comment_id,
        PUBLICATION_BODY,
        author_id=AGENT_ID,
        author_login="coding-agent",
        created_at="2026-11-02T00:00:00Z",
    )


def _seed_issue_comments(tracker: FakeStepTracker) -> None:
    """Seed the linked issue's discussion per-input (never global)."""
    tracker.seed_input_comments(
        ISSUE,
        "issue",
        [
            _comment(9000, "The traceback is attached.", author_id=HUMAN_ID),
            _publication(),
            _comment(9002, "Untrusted rallying.", author_id=THIRD_PARTY_ID),
            _comment(
                9003,
                f"coding-agent claims triage#42/1.\n\n{CLAIM_MARKER}\n",
                author_id=AGENT_ID,
                author_login="coding-agent",
            ),
            _comment(
                9004,
                f"coding-agent triage#42/1: completed\n\n{TERMINAL_MARKER}\n",
                author_id=AGENT_ID,
                author_login="coding-agent",
            ),
            _comment(9005, "Owner clarification.", author_id=OWNER_ID),
            _comment(
                9006,
                "A hand-written agent note.",
                author_id=AGENT_ID,
                author_login="coding-agent",
            ),
        ],
    )


def _claim_tracker(*, closing: bool = True) -> FakeStepTracker:
    tracker = _tracker()
    tracker.inputs[PULL] = _pull()
    tracker.inputs[ISSUE] = _issue()
    tracker.labeled_events[(PULL, SELECTION_LABEL)] = LabeledEvent(
        label=SELECTION_LABEL,
        actor_login="human",
        actor_id=HUMAN_ID,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )
    if closing:
        tracker.closing_issue_references[PULL] = (
            ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
        )
    return tracker


def _claim_config(
    tracker: FakeStepTracker,
    *,
    linked: bool = False,
    comments: bool = True,
) -> ClaimConfig:
    effective: Mapping[str, object] = {"workflow": "review"}
    return ClaimConfig(
        workflow_id="review",
        input_type="pull-request",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration=effective,
        linked_issue_declared=linked,
        linked_issue_comments_declared=comments,
        issue_workflow_ids=frozenset({"implement"}),
    )


def _claim(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    *,
    linked: bool = False,
    comments: bool = True,
) -> ConfirmedClaim:
    claimed = attempt_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker, linked=linked, comments=comments),
        tracker.inputs[PULL],
        identity_mode="dedicated",
        merge_base_resolver=lambda head, tip: "m" * 40,
    )
    assert isinstance(claimed, ConfirmedClaim)
    return claimed


def _issue_comment_reads(tracker: FakeStepTracker) -> list[tuple[object, ...]]:
    return [
        args
        for name, args in tracker.calls
        if name == "list_comments" and args == (ISSUE, "issue")
    ]


def _facts(claimed: ConfirmedClaim) -> StepAttemptFacts:
    return StepAttemptFacts(
        attempt_id=claimed.attempt_id,
        workflow_id="review",
        input_type="pull-request",
        input_number=PULL,
        title=claimed.pin.title,
        body=claimed.pin.body,
        base_revision=claimed.pin.base_revision,
        current_revision=HEAD,
        linked_issue=claimed.linked_issue,
        linked_issue_comments=claimed.linked_issue_comments,
    )


def _declaring_step() -> WorkflowStep:
    return WorkflowStep(
        id="work",
        agent=Agent(
            inputs=(
                InputRef(reference="input.linked-issue", optional=True),
                InputRef(reference=INPUT_LINKED_ISSUE_COMMENTS_REF, optional=True),
            )
        ),
    )


def test_linked_issue_comments_render_honours_overridden_limit() -> None:
    from coding_agent.inputs.comments import PinnedComment

    body = "q" * 12000
    pinned = PinnedComment(
        comment_id=1,
        role="issue-author",
        author_id=HUMAN_ID,
        created_at="2026-01-01T00:00:00Z",
        updated_at=None,
        edited=False,
        body=body,
        digest="d" * 64,
    )
    pin = pin_linked_issue_comments([pinned], issue_number=ISSUE)
    block = render_linked_issue_comments_block(
        pin, max_comment_chars=12000, max_comments_chars=96000
    )
    assert body in block
    assert "truncated" not in block


# --- Regression: triage publication through a PR Claim -------------------------


def test_closing_reference_claim_reaches_declaring_step(tmp_path: Path) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    _seed_issue_comments(tracker)
    try:
        claimed = _claim(tracker, ledger)
        pin = claimed.linked_issue_comments
        assert pin is not None and pin.present
        assert pin.issue_number == ISSUE
        assert pin.issue_author_id == HUMAN_ID
        assert [(c.comment_id, c.role) for c in pin.comments] == [
            (9000, "issue-author"),
            (9001, "worker-publication"),
            (9005, "repository-owner"),
            (9006, "agent-identity"),
        ]
        publication = pin.comments[1]
        assert publication.body == "## Agent Brief\n\nDo the thing."
        assert publication.workflow_id == "triage"
        assert "list_comments" in tracker.call_names()
        assert len(_issue_comment_reads(tracker)) == 1
        # Seeded per-input only: never through the legacy global list.
        assert all("Agent Brief" not in comment.body for comment in tracker.comments)
        assert ledger.get_pinned_linked_issue_comments(claimed.attempt_id) == pin
        assert claimed.pin.fingerprint == compute_fingerprint(
            claimed.pin.title, claimed.pin.body
        )

        facts = _facts(claimed)
        block = linked_issue_comments_block_for(_declaring_step(), facts)
        assert block is not None
        assert block.startswith(
            "# Trusted comments on the linked issue "
            "(declared input `input.linked-issue.comments`, oldest first)"
        )
        assert "role: worker-publication, workflow: triage" in block
        assert "## Agent Brief\n\nDo the thing." in block
        assert "Untrusted rallying." not in block
        assert "claims triage#42/1" not in block
        assert "completed" not in block.split("Agent Brief")[0][-200:]
        assert linked_issue_block_for(_declaring_step(), facts) is not None

        resolved, missing = resolve_step_inputs(
            _declaring_step(),
            {},
            linked_issue=claimed.linked_issue,
            linked_issue_comments=pin,
        )
        assert missing is None
        value = resolved[INPUT_LINKED_ISSUE_COMMENTS_REF]
        assert value == {
            "present": True,
            "issue_number": ISSUE,
            "comments": [
                {
                    "comment_id": 9000,
                    "created_at": "2026-11-01T00:00:00Z",
                    "edited": False,
                    "role": "issue-author",
                },
                {
                    "comment_id": 9001,
                    "created_at": "2026-11-02T00:00:00Z",
                    "edited": False,
                    "role": "worker-publication",
                },
                {
                    "comment_id": 9005,
                    "created_at": "2026-11-01T00:00:00Z",
                    "edited": False,
                    "role": "repository-owner",
                },
                {
                    "comment_id": 9006,
                    "created_at": "2026-11-01T00:00:00Z",
                    "edited": False,
                    "role": "agent-identity",
                },
            ],
        }
        assert linked_issue_comments_summary(pin) == value
    finally:
        ledger.close()


def _relay_record(**overrides: object) -> RelayRecord:
    fields: dict[str, object] = {
        "source_attempt": "implement#42/1",
        "source_workflow": "implement",
        "target_workflow": "merge",
        "issue": ISSUE,
        "outcome": "completed",
        "relay_label": RELAY_LABEL,
        "origin": OriginAuthorisation(
            actor="alice",
            actor_id=42,
            actor_type="User",
            actor_at="2026-11-01T00:00:00Z",
        ),
        "identity_mode": "dedicated",
        "pull_request": PULL,
    }
    fields.update(overrides)
    return RelayRecord(**fields)  # type: ignore[arg-type]


def _relay_tracker() -> FakeStepTracker:
    tracker = _tracker()
    tracker.ci_jobs = [
        CiActionsJob(
            job_id=1,
            run_id=10,
            workflow_name="check",
            job_name="lint",
            status="completed",
            conclusion="failure",
            head_sha=HEAD,
            details_url="https://example.test/lint",
        )
    ]
    tracker.inputs[PULL] = _pull(labels=(RELAY_LABEL,))
    tracker.inputs[ISSUE] = _issue()
    body = render_terminal_comment(
        attempt_id="implement#42/1",
        outcome="completed",
        marker_text=terminal_marker_text("implement#42/1"),
        ending_step="open-pr",
        step_result="opened",
        workflow_end="completed",
        handoff_section=render_relay_section(_relay_record()),
    )
    tracker.comments.append(
        InputComment(
            comment_id=tracker._next_comment_id,
            body=body,
            author_login=tracker.agent_login,
            author_id=AGENT_ID,
        )
    )
    tracker._next_comment_id += 1
    return tracker


def test_relay_claim_reaches_declaring_step(tmp_path: Path) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _relay_tracker()
    _seed_issue_comments(tracker)
    claim_config = ClaimConfig(
        workflow_id="merge",
        input_type="pull-request",
        selection_label="agent:merge",
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": "merge"},
        ci_status=("red", "none"),
        linked_issue_comments_declared=True,
        issue_workflow_ids=frozenset({"implement"}),
    )
    relay = RelayConfig(
        workflow_id="merge",
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration={
            "workflow": {
                "id": "merge",
                "input": {"relay_label": RELAY_LABEL},
                "relay_sources": {"implement": ["completed"]},
            }
        },
    )
    try:
        claimed = sweep_and_claim(
            tracker,
            tracker,
            ledger,
            claim_config,
            relay=relay,
            merge_base_resolver=lambda head, tip: "m" * 40,
        )
        assert isinstance(claimed, ConfirmedClaim)
        assert claimed.linked_issue is not None
        assert claimed.linked_issue.source == "relay"
        pin = claimed.linked_issue_comments
        assert pin is not None and pin.present
        assert pin.issue_number == ISSUE
        publication = next(c for c in pin.comments if c.role == "worker-publication")
        assert publication.body == "## Agent Brief\n\nDo the thing."
        assert publication.workflow_id == "triage"
        block = linked_issue_comments_block_for(_declaring_step(), _facts(claimed))
        assert block is not None
        assert "workflow: triage" in block
        assert "## Agent Brief" in block
        assert ledger.get_pinned_linked_issue_comments(claimed.attempt_id) == pin
    finally:
        ledger.close()


# --- Snapshot stability ---------------------------------------------------------


def test_later_posts_and_edits_never_change_the_snapshot(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    _seed_issue_comments(tracker)
    try:
        claimed = _claim(tracker, ledger)
        pin = claimed.linked_issue_comments
        assert pin is not None and pin.present
        before = linked_issue_comments_block_for(_declaring_step(), _facts(claimed))
        fingerprint = claimed.pin.fingerprint

        bucket = tracker.comments_by_input[(ISSUE, "issue")]
        bucket[1] = replace(bucket[1], body="Edited brief: do another thing.")
        tracker.seed_input_comments(
            ISSUE,
            "issue",
            [_comment(9010, "Late clarification.", author_id=HUMAN_ID)],
        )

        stored = ledger.get_pinned_linked_issue_comments(claimed.attempt_id)
        assert stored == pin
        assert (
            claimed.pin.fingerprint
            == fingerprint
            == compute_fingerprint(claimed.pin.title, claimed.pin.body)
        )
        after = linked_issue_comments_block_for(_declaring_step(), _facts(claimed))
        assert after == before
        assert "Late clarification." not in (after or "")
        assert "Edited brief" not in (after or "")

        terminal = render_terminal_comment(
            attempt_id=claimed.attempt_id,
            outcome="completed",
            marker_text=terminal_marker_text(claimed.attempt_id),
            ending_step="work",
            step_result="done",
            workflow_end="completed",
        )
        assert "Agent Brief" not in terminal
        assert "Late clarification." not in terminal
        assert "linked issue" not in terminal.casefold()

        # Re-pinning the same Attempt returns the stored snapshot with
        # no re-read of the issue's comments.
        reads_before = len(_issue_comment_reads(tracker))
        again_pin, again_comments = pin_claim_linked_issue_comments(
            tracker,
            tracker,
            ledger,
            attempt=claimed.attempt_id,
            readback=tracker.inputs[PULL],
            agent_id=AGENT_ID,
            issue_workflow_ids=frozenset({"implement"}),
            relay_issue_number=None,
        )
        assert again_comments == pin
        assert again_pin == claimed.linked_issue
        assert len(_issue_comment_reads(tracker)) == reads_before
    finally:
        ledger.close()


def test_record_is_atomic_first_wins_as_a_whole_set(tmp_path: Path) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    try:
        first = pin_linked_issue_comments(
            (),
            issue_number=ISSUE,
            issue_author_id=HUMAN_ID,
            owner_id=OWNER_ID,
            agent_id=AGENT_ID,
        )
        stored_first = ledger.record_pinned_linked_issue_comments("review#101/1", first)
        assert stored_first == first
        later = LinkedIssueCommentsPin(
            present=False,
            absent_reason="comments-unreadable",
            issue_number=ISSUE,
        )
        stored_again = ledger.record_pinned_linked_issue_comments("review#101/1", later)
        assert stored_again == first
        assert ledger.get_pinned_linked_issue_comments("review#101/1") == first
        assert ledger.get_pinned_linked_issue_comments("review#101/2") is None
    finally:
        ledger.close()


# --- Availability ----------------------------------------------------------------


def test_resolved_issue_with_no_trusted_comments_yields_empty_list(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    tracker.seed_input_comments(
        ISSUE,
        "issue",
        [_comment(9002, "Untrusted rallying.", author_id=THIRD_PARTY_ID)],
    )
    try:
        claimed = _claim(tracker, ledger)
        pin = claimed.linked_issue_comments
        assert pin is not None and pin.present
        assert pin.comments == ()
        assert linked_issue_comments_summary(pin) == {
            "present": True,
            "issue_number": ISSUE,
            "comments": [],
        }
        block = render_linked_issue_comments_block(pin)
        assert "No Trusted Comments were pinned at Claim." in block
        assert ledger.get_pinned_linked_issue_comments(claimed.attempt_id) == pin
    finally:
        ledger.close()


def test_no_linked_issue_is_unavailable_with_the_propagated_reason(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker(closing=False)
    _seed_issue_comments(tracker)
    try:
        claimed = _claim(tracker, ledger)
        pin = claimed.linked_issue_comments
        assert pin is not None and not pin.present
        assert pin.absent_reason == "none"
        assert pin.issue_number is None
        assert linked_issue_comments_summary(pin) == {
            "present": False,
            "reason": "none",
        }
        block = render_linked_issue_comments_block(pin)
        assert "# Trusted comments on the linked issue" in block
        assert "no Relay record named a source issue" in block
        assert _issue_comment_reads(tracker) == []
        assert ledger.get_pinned_linked_issue_comments(claimed.attempt_id) == pin
    finally:
        ledger.close()


def test_unreadable_comment_list_never_fails_the_claim(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    _seed_issue_comments(tracker)
    original = FakeStepTracker.list_comments

    def flaky(number: int, input_type: str) -> list[InputComment]:
        if (number, input_type) == (ISSUE, "issue"):
            raise RuntimeError("comment list exploded")
        return original(tracker, number, input_type)  # type: ignore[arg-type]

    try:
        with patch.object(tracker, "list_comments", side_effect=flaky):
            claimed = _claim(tracker, ledger)
        pin = claimed.linked_issue_comments
        assert pin is not None and not pin.present
        assert pin.absent_reason == "comments-unreadable"
        assert pin.issue_number == ISSUE
        assert linked_issue_comments_summary(pin) == {
            "present": False,
            "reason": "comments-unreadable",
            "issue_number": ISSUE,
        }
        assert "comments could not be read" in render_linked_issue_comments_block(pin)
        assert ledger.get_pinned_linked_issue_comments(claimed.attempt_id) == pin
    finally:
        ledger.close()


def test_jira_tracker_reports_identity_unavailable(tmp_path: Path) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    _seed_issue_comments(tracker)
    tracker.account_id = "jira-account-1"
    try:
        _issue_pin, pin = pin_claim_linked_issue_comments(
            tracker,
            tracker,
            ledger,
            attempt="review#101/1",
            readback=tracker.inputs[PULL],
            agent_id=AGENT_ID,
            agent_login=tracker.agent_login,
            issue_workflow_ids=frozenset({"implement"}),
            relay_issue_number=None,
        )
        assert not pin.present
        assert pin.absent_reason == "identity-unavailable"
        assert pin.issue_number == ISSUE
        assert _issue_comment_reads(tracker) == []
        assert "could not be trusted by numeric identity" in (
            render_linked_issue_comments_block(pin)
        )
        assert ledger.get_pinned_linked_issue_comments("review#101/1") == pin
    finally:
        ledger.close()


def test_linked_only_and_undeclared_claims_read_no_comments(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    _seed_issue_comments(tracker)
    try:
        linked_only = _claim(tracker, ledger, linked=True, comments=False)
        assert linked_only.linked_issue is not None
        assert linked_only.linked_issue_comments is None
        assert ledger.get_pinned_linked_issue_comments(linked_only.attempt_id) is None
        assert _issue_comment_reads(tracker) == []
    finally:
        ledger.close()

    ledger2 = RunLedger(tmp_path / "ledger2.db")
    tracker2 = _claim_tracker()
    _seed_issue_comments(tracker2)
    try:
        plain = _claim(tracker2, ledger2, linked=False, comments=False)
        assert plain.linked_issue is None
        assert plain.linked_issue_comments is None
        assert ledger2.get_pinned_linked_issue_comments(plain.attempt_id) is None
        assert _issue_comment_reads(tracker2) == []
        assert ISSUE not in [
            args[0] for name, args in tracker2.calls if name == "fetch_input"
        ]
    finally:
        ledger2.close()


def test_block_only_for_declaring_steps() -> None:
    pin = pin_linked_issue_comments((), issue_number=ISSUE)
    facts = StepAttemptFacts(
        attempt_id="review#101/1",
        workflow_id="review",
        input_type="pull-request",
        input_number=PULL,
        title="t",
        body="b",
        base_revision=HEAD,
        current_revision=HEAD,
        linked_issue_comments=pin,
    )
    plain = WorkflowStep(id="work", agent=Agent(inputs=()))
    assert linked_issue_comments_block_for(plain, facts) is None
    assert linked_issue_comments_block_for(_declaring_step(), facts) is not None


# --- Static validation -------------------------------------------------------------

_PR_WORKFLOW = (
    "workflows:\n"
    "  review:\n"
    "    model: sonnet\n"
    "    input: {type: pull-request, label: agent:review}\n"
    "    limits: {cost-usd: 6, effective-tokens: 1500000,"
    " tool-calls: 300, wall-clock-minutes: 30}\n"
    "    start: work\n"
    "    defaults:\n"
    "      max-executions: 1\n"
    "      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}\n"
    "    steps:\n"
    "      work:\n"
    "        agent:\n"
    "          tools: [workspace-read]\n"
    "          inputs:\n"
    "            - {optional: input.linked-issue.comments}\n"
    "          results:\n"
    "            done: {summary: document}\n"
    "        routes: {done: publish}\n"
    "      publish:\n"
    "        operation: post-comment\n"
    "        with: {body: work.done.summary}\n"
    "        routes: {posted: {end: completed}}\n"
)


def _config_text(workflows: str) -> str:
    return (
        "version: 4\n"
        "target:\n"
        "  kind: github\n"
        "  repository: OWNER/REPO\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "models:\n"
        "  sonnet:\n"
        "    provider: anthropic\n"
        "    model: claude-sonnet-5\n"
        "    endpoint: messages\n"
        "    effort: medium\n"
        "    api-key-env: ANTHROPIC_API_KEY\n"
        "    prices-usd-per-mtok: {input: 2.00, output: 10.00,"
        " cache-read: 0.20, cache-write: 2.50}\n"
        "    context-window-tokens: 1000000\n"
        "    context-threshold-tokens: 80000\n"
        "    output-cap-tokens: 32000\n"
        f"{workflows}"
    )


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workflows: str) -> Any:
    for name in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "unused")
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "workflows.yaml"
    path.write_text(_config_text(workflows), encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "            - {optional: input.linked-issue}\n",
    ],
)
def test_validate_accepts_optional_linked_issue_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    workflows = _PR_WORKFLOW.replace(
        "            - {optional: input.linked-issue.comments}\n",
        "            - {optional: input.linked-issue.comments}\n" + extra,
    )
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults == []


def test_validate_refuses_required_linked_issue_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflows = _PR_WORKFLOW.replace(
        "{optional: input.linked-issue.comments}",
        "input.linked-issue.comments",
    )
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults, "required input.linked-issue.comments validated but must be refused"
    assert faults[0].path.startswith("workflows.review.steps.work.agent.inputs")
    assert "optional" in faults[0].detail


def test_validate_refuses_linked_issue_comments_in_issue_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflows = _PR_WORKFLOW.replace("type: pull-request", "type: issue")
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults, "issue-Workflow input.linked-issue.comments validated"
    assert faults[0].path.startswith("workflows.review.steps.work.agent.inputs")
    assert "pull-request" in faults[0].detail


@pytest.mark.parametrize(
    "body",
    [
        "input.linked-issue.comments",
        "{optional: input.linked-issue.comments}",
    ],
)
def test_validate_refuses_linked_issue_comments_as_operation_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    workflows = _PR_WORKFLOW.replace(
        "        with: {body: work.done.summary}\n",
        f"        with: {{body: {body}}}\n",
    )
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults, "operation body use validated but must be refused"
    assert any(
        fault.path == "workflows.review.steps.publish.with.body" for fault in faults
    )
