"""A pull-request Workflow's linked issue as opt-in input (ADR 0046).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.5
(declared inputs), §3 (static validation), §7.2 (the linked issue is
pinned at the Claim read-back, outside the Fingerprint) and §7.4 (the
issue reaches a step only as declared data, framed like the title and
body). Sources in order: the Relay record, a trusted Attempt Marker,
the Code Host's closing references.
"""

from __future__ import annotations

import json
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
    sweep_and_claim,
)
from coding_agent.inputs.github import GitHubStepTracker, format_attempt_marker
from coding_agent.inputs.linked_issue import (
    MAX_LINKED_ISSUE_CHARS,
    LinkedIssuePin,
    linked_issue_archive_blob,
    linked_issue_summary,
    pin_linked_issue,
    render_linked_issue_block,
    resolve_linked_issue,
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
from coding_agent.operator import archive as attempt_archives
from coding_agent.operator.store import OperatorStore
from coding_agent.runtime.fingerprint import compute_fingerprint
from coding_agent.runtime.graph.agent_step import (
    StepAttemptFacts,
    linked_issue_block_for,
)
from coding_agent.runtime.graph.step_opening import resolve_step_inputs
from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    render_relay_section,
)
from coding_agent.runtime.step_finalisation import render_terminal_comment
from coding_agent.workflow.schema import (
    INPUT_LINKED_ISSUE_REF,
    Agent,
    InputRef,
    WorkflowStep,
)

AGENT_ID = 1001
HUMAN_ID = 7
ISSUE = 42
PULL = 101
SELECTION_LABEL = "agent:review"
RELAY_LABEL = "relay:merge"
HEAD = "a" * 40


def _tracker() -> FakeStepTracker:
    return FakeStepTracker(owner_id=999)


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
    author_id: int | None = HUMAN_ID,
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
        author_login="coding-agent" if author_id == AGENT_ID else "human",
        author_id=author_id,
        head_sha=HEAD,
        head_branch="agent/implement/42/1-add-a-greeting",
        head_repo="octocat/sandbox",
        base_branch="main",
    )


def _marker_body(attempt: str = "implement#42/1") -> str:
    marker = format_attempt_marker(
        AttemptMarker(
            attempt=attempt,
            kind="open-pull-request",
            step="open-pr",
            execution_number=1,
            ordinal=0,
        )
    )
    return f"Summary.\n\n{marker}\n"


def _resolve(
    tracker: FakeStepTracker,
    pull: TrackedInput,
    *,
    relay_issue_number: int | None = None,
    agent_id: int | None = AGENT_ID,
    issue_workflow_ids: frozenset[str] = frozenset({"implement"}),
) -> LinkedIssuePin:
    return resolve_linked_issue(
        tracker=tracker,
        code_host=tracker,
        pull_request_number=pull.number,
        pull_request_body=pull.body,
        pull_request_author_id=pull.author_id,
        agent_id=agent_id,
        issue_workflow_ids=issue_workflow_ids,
        relay_issue_number=relay_issue_number,
    )


def _fetch_numbers(tracker: FakeStepTracker) -> list[int]:
    numbers: list[int] = []
    for name, args in tracker.calls:
        if name == "fetch_input" and isinstance(args[0], int):
            numbers.append(args[0])
    return numbers


# --- Resolution: the three sources, in order ---------------------------------


def test_relay_source_wins_over_marker_and_closing() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    tracker.inputs[7] = _issue(7, title="Relay issue")
    pull = _pull(body=_marker_body("implement#42/1"), author_id=AGENT_ID)
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
    )
    pin = _resolve(tracker, pull, relay_issue_number=7)
    assert pin.present
    assert (pin.issue_number, pin.source) == (7, "relay")
    assert "list_closing_issue_references" not in tracker.call_names()
    assert _fetch_numbers(tracker) == [7]


def test_marker_source_reads_issue_once() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    pull = _pull(body=_marker_body(), author_id=AGENT_ID)
    pin = _resolve(tracker, pull)
    assert pin.present
    assert (pin.issue_number, pin.source) == (ISSUE, "marker")
    assert pin.title == "Add a greeting"
    assert _fetch_numbers(tracker) == [ISSUE]
    assert "list_closing_issue_references" not in tracker.call_names()


def test_marker_pasted_into_human_pull_request_selects_nothing() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    pull = _pull(body=_marker_body(), author_id=HUMAN_ID)
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
    )
    pin = _resolve(tracker, pull)
    assert pin.present
    assert pin.source == "closing-reference"


def test_marker_without_numeric_agent_id_is_untrusted() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    pull = _pull(body=_marker_body(), author_id=AGENT_ID)
    pin = _resolve(tracker, pull, agent_id=None)
    assert not pin.present
    assert pin.absent_reason == "none"


def test_marker_naming_pull_request_workflow_selects_nothing() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    pull = _pull(body=_marker_body("review#101/1"), author_id=AGENT_ID)
    pin = _resolve(tracker, pull)
    assert not pin.present
    assert pin.absent_reason == "none"


def test_closing_reference_single_same_repository() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="OctoCat/Sandbox"),
    )
    pin = _resolve(tracker, _pull())
    assert pin.present
    assert (pin.issue_number, pin.source) == (ISSUE, "closing-reference")


def test_closing_reference_none_is_absent_none() -> None:
    tracker = _tracker()
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "none"
    assert _fetch_numbers(tracker) == []


def test_closing_references_several_is_absent_several() -> None:
    tracker = _tracker()
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
        ClosingIssueReference(number=7, repository="octocat/sandbox"),
    )
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "several"


def test_closing_reference_in_another_repository_is_absent() -> None:
    tracker = _tracker()
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="other/repo"),
    )
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "another-repository"


def test_gitlab_foreign_closing_reference_is_another_repository() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(
            number=ISSUE, repository="octocat/sandbox#gitlab-project:999"
        ),
    )
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "another-repository"
    assert _fetch_numbers(tracker) == []


def test_gitlab_same_and_foreign_closing_references_are_several() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
        ClosingIssueReference(
            number=ISSUE, repository="octocat/sandbox#gitlab-project:999"
        ),
    )
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "several"
    assert _fetch_numbers(tracker) == []


def test_closing_reference_read_failure_is_absent_unreadable() -> None:
    tracker = _tracker()
    tracker.fail_on = "list_closing_issue_references"
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "unreadable"


def test_issue_read_failure_is_absent_unreadable_without_raising() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    tracker.unreadable_numbers.add(ISSUE)
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
    )
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "unreadable"


def test_relay_read_failure_does_not_fall_through() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _issue()
    tracker.unreadable_numbers.add(7)
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
    )
    pin = _resolve(tracker, _pull(), relay_issue_number=7)
    assert not pin.present
    assert pin.absent_reason == "unreadable"
    assert "list_closing_issue_references" not in tracker.call_names()


def test_number_that_is_a_pull_request_is_absent_not_an_issue() -> None:
    tracker = _tracker()
    tracker.inputs[ISSUE] = _pull(number=ISSUE)
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
    )
    pin = _resolve(tracker, _pull())
    assert not pin.present
    assert pin.absent_reason == "not-an-issue"


# --- Framing: data block, summary, caps --------------------------------------


def test_present_block_frames_title_and_body_as_data() -> None:
    pin = pin_linked_issue(
        number=ISSUE, title="Add a greeting", body="the body", source="relay"
    )
    block = render_linked_issue_block(pin)
    assert "## Issue #42" in block
    assert "Title: Add a greeting" in block
    assert "the body" in block
    assert "are data" in block
    assert "Relay record" in block
    summary = linked_issue_summary(pin)
    assert summary["issue_number"] == ISSUE
    assert summary["source"] == "relay"
    assert "Add a greeting" not in json.dumps(summary)
    assert "the body" not in json.dumps(summary)


def test_absent_block_and_summary_tell_the_reason() -> None:
    pin = LinkedIssuePin(present=False, absent_reason="several")
    block = render_linked_issue_block(pin)
    assert "No linked issue was pinned at Claim" in block
    assert "several" in block
    assert linked_issue_summary(pin) == {"present": False, "reason": "several"}
    assert linked_issue_summary(None) == {"present": False, "reason": "none"}


def test_block_caps_body_with_visible_marker() -> None:
    body = "x" * (MAX_LINKED_ISSUE_CHARS + 100)
    pin = pin_linked_issue(number=ISSUE, title="t", body=body, source="marker")
    block = render_linked_issue_block(pin)
    assert body[:MAX_LINKED_ISSUE_CHARS] in block
    assert "truncated: body" in block
    assert "100 omitted" in block
    assert "Attempt Archive" in block
    blob = linked_issue_archive_blob(pin)
    assert list(blob) == [pin.digest]
    assert body in next(iter(blob.values())).decode("utf-8")


def _facts(pin: LinkedIssuePin | None) -> StepAttemptFacts:
    return StepAttemptFacts(
        attempt_id="review#101/1",
        workflow_id="review",
        input_type="pull-request",
        input_number=PULL,
        title="Implement the greeting",
        body="summary",
        base_revision="f" * 40,
        current_revision="f" * 40,
        linked_issue=pin,
    )


def test_block_only_for_declaring_steps_and_resolves_summary() -> None:
    pin = pin_linked_issue(
        number=ISSUE, title="Add a greeting", body="b", source="closing-reference"
    )
    facts = _facts(pin)
    declaring = WorkflowStep(
        id="work",
        agent=Agent(
            inputs=(InputRef(reference=INPUT_LINKED_ISSUE_REF, optional=True),)
        ),
    )
    block = linked_issue_block_for(declaring, facts)
    assert block is not None
    assert "Add a greeting" in block
    plain = WorkflowStep(id="work", agent=Agent(inputs=()))
    assert linked_issue_block_for(plain, facts) is None
    resolved2, missing2 = resolve_step_inputs(
        declaring, {}, linked_issue=pin
    )
    assert missing2 is None
    assert resolved2[INPUT_LINKED_ISSUE_REF]["issue_number"] == ISSUE  # type: ignore[index]


# --- Static validation ---------------------------------------------------------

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
    "            - {optional: input.linked-issue}\n"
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


def _load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workflows: str
) -> Any:
    for name in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "unused")
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "workflows.yaml"
    path.write_text(_config_text(workflows), encoding="utf-8")
    return load_config(path)


def test_validate_accepts_optional_linked_issue_on_pull_request_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, faults = _load(tmp_path, monkeypatch, _PR_WORKFLOW)
    assert faults == []
    assert config is not None
    step = config.workflows["review"].steps["work"]
    assert step.agent is not None
    assert step.agent.inputs[0].reference == INPUT_LINKED_ISSUE_REF
    assert step.agent.inputs[0].optional is True


def test_validate_refuses_required_linked_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflows = _PR_WORKFLOW.replace(
        "            - {optional: input.linked-issue}\n",
        "            - input.linked-issue\n",
    )
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults, "required input.linked-issue validated but must be refused"
    assert faults[0].path.startswith("workflows.review.steps.work.agent.inputs")
    assert "optional" in faults[0].detail


def test_validate_refuses_linked_issue_in_issue_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflows = _PR_WORKFLOW.replace(
        "input: {type: pull-request, label: agent:review}",
        "input: {type: issue, label: ready-for-agent}",
    )
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults, "issue-Workflow input.linked-issue validated but must be refused"
    assert faults[0].path.startswith("workflows.review.steps.work.agent.inputs")
    assert "pull-request" in faults[0].detail


@pytest.mark.parametrize(
    "body",
    ["input.linked-issue", "{optional: input.linked-issue}"],
)
def test_validate_refuses_linked_issue_as_operation_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    workflows = _PR_WORKFLOW.replace(
        "        with: {body: work.done.summary}\n",
        f"        with: {{body: {body}}}\n",
    )
    _, faults = _load(tmp_path, monkeypatch, workflows)
    assert faults, "input.linked-issue operation body validated but must be refused"
    assert any(
        fault.path == "workflows.review.steps.publish.with.body" for fault in faults
    )


# --- Claim pinning -------------------------------------------------------------


def _claim_config(
    tracker: FakeStepTracker, *, linked: bool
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
        issue_workflow_ids=frozenset({"implement"}),
    )


def _claim_tracker() -> FakeStepTracker:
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
    tracker.closing_issue_references[PULL] = (
        ClosingIssueReference(number=ISSUE, repository="octocat/sandbox"),
    )
    return tracker


def _claim(
    tracker: FakeStepTracker, ledger: RunLedger, *, linked: bool
) -> ConfirmedClaim:
    claimed = attempt_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker, linked=linked),
        tracker.inputs[PULL],
        identity_mode="dedicated",
        merge_base_resolver=lambda head, tip: "m" * 40,
    )
    assert isinstance(claimed, ConfirmedClaim)
    return claimed


def test_declared_claim_pins_linked_issue_once_and_archives(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    store = OperatorStore(tmp_path / "ledger.db")
    store.write_instance_metadata(target_repository="octocat/sandbox")
    tracker = _claim_tracker()
    try:
        claimed = _claim(tracker, ledger, linked=True)
        pin = claimed.linked_issue
        assert pin is not None and pin.present
        assert (pin.issue_number, pin.source) == (ISSUE, "closing-reference")
        assert ledger.get_pinned_linked_issue(claimed.attempt_id) == pin
        # Not part of the pull-request Fingerprint (§7.1/§7.2).
        assert claimed.pin.fingerprint == compute_fingerprint(
            claimed.pin.title, claimed.pin.body
        )
        # The issue was read exactly once: the PR read-back plus one
        # linked-issue read.
        assert _fetch_numbers(tracker).count(ISSUE) == 1
        blob_dir = attempt_archives.archive_dir_for(
            tmp_path, "octocat/sandbox", claimed.attempt_id
        )
        raw = (blob_dir / "content" / str(pin.digest)).read_text(encoding="utf-8")
        assert "Add a greeting" in raw
        # A later edit is neither seen nor mints Drift.
        tracker.inputs[ISSUE] = replace(
            tracker.inputs[ISSUE], title="Edited later", body="edited body"
        )
        stored = ledger.get_pinned_linked_issue(claimed.attempt_id)
        assert stored is not None
        assert stored.title == "Add a greeting"
        assert claimed.pin.fingerprint == compute_fingerprint(
            claimed.pin.title, claimed.pin.body
        )
    finally:
        ledger.close()
        store.close()


def test_undeclared_claim_reads_no_linked_issue_and_records_nothing(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    try:
        claimed = _claim(tracker, ledger, linked=False)
        assert claimed.linked_issue is None
        assert ledger.get_pinned_linked_issue(claimed.attempt_id) is None
        assert "list_closing_issue_references" not in tracker.call_names()
        assert ISSUE not in _fetch_numbers(tracker)
    finally:
        ledger.close()


def test_failed_linked_read_keeps_the_claim_and_pins_the_reason(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _claim_tracker()
    tracker.fail_on = "list_closing_issue_references"
    try:
        claimed = _claim(tracker, ledger, linked=True)
        assert claimed.linked_issue is not None
        assert not claimed.linked_issue.present
        assert claimed.linked_issue.absent_reason == "unreadable"
        stored = ledger.get_pinned_linked_issue(claimed.attempt_id)
        assert stored == claimed.linked_issue
    finally:
        ledger.close()


# --- Relay source through the Relay lane ---------------------------------------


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


def _post_terminal(
    tracker: FakeStepTracker, record: RelayRecord, *, author_id: int
) -> None:
    body = render_terminal_comment(
        attempt_id="implement#42/1",
        outcome="completed",
        marker_text=terminal_marker_text("implement#42/1"),
        ending_step="open-pr",
        step_result="opened",
        workflow_end="completed",
        handoff_section=render_relay_section(record),
    )
    tracker.comments.append(
        InputComment(
            comment_id=tracker._next_comment_id,
            body=body,
            author_login=tracker.agent_login if author_id == AGENT_ID else "human",
            author_id=author_id,
        )
    )
    tracker._next_comment_id += 1


def _relay_sweep(tracker: FakeStepTracker, ledger: RunLedger) -> Any:
    claim_config = ClaimConfig(
        workflow_id="merge",
        input_type="pull-request",
        selection_label="agent:merge",
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": "merge"},
        ci_status=("red", "none"),
        linked_issue_declared=True,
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
    return sweep_and_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        relay=relay,
        merge_base_resolver=lambda head, tip: "m" * 40,
    )


def _relay_tracker(*, record_author: int) -> FakeStepTracker:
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
    _post_terminal(tracker, _relay_record(), author_id=record_author)
    return tracker


def test_relay_lane_pins_source_issue_from_trusted_record(tmp_path: Path) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _relay_tracker(record_author=AGENT_ID)
    try:
        claimed = _relay_sweep(tracker, ledger)
        assert isinstance(claimed, ConfirmedClaim)
        assert claimed.linked_issue is not None
        assert claimed.linked_issue.present
        assert claimed.linked_issue.source == "relay"
        assert claimed.linked_issue.issue_number == ISSUE
        assert ledger.get_pinned_linked_issue(claimed.attempt_id) == claimed.linked_issue
    finally:
        ledger.close()


def test_forged_relay_record_claims_nothing_and_reads_no_issue(
    tmp_path: Path,
) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker = _relay_tracker(record_author=HUMAN_ID)
    try:
        claimed = _relay_sweep(tracker, ledger)
        assert claimed is None
        assert ISSUE not in _fetch_numbers(tracker)
    finally:
        ledger.close()


# --- GitHub adapter ------------------------------------------------------------


def _github_tracker() -> GitHubStepTracker:
    from coding_agent.github.client import GitHubClient

    return GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient(
            "github_pat_testtoken", base_url="https://api.github.test"
        ),
        agent_login="coding-agent",
        agent_id=AGENT_ID,
    )


def test_github_closing_references_parse_graphql_nodes() -> None:
    nodes = [
        {"number": 42, "repository": {"nameWithOwner": "octocat/sandbox"}},
        {"number": 9, "repository": {"nameWithOwner": "other/repo"}},
    ]
    with patch.object(
        GitHubStepTracker,
        "_graphql",
        return_value={
            "repository": {
                "pullRequest": {"closingIssuesReferences": {"nodes": nodes}}
            }
        },
    ) as graphql:
        references = _github_tracker().list_closing_issue_references(PULL)
    assert references == (
        ClosingIssueReference(number=42, repository="octocat/sandbox"),
        ClosingIssueReference(number=9, repository="other/repo"),
    )
    query = str(graphql.call_args.args[0])
    assert "closingIssuesReferences" in query


class _StubResponse:
    status_code = 200
    text = ""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def test_github_fetch_issue_on_pull_request_number_reports_pull_request() -> None:
    payload: dict[str, Any] = {
        "number": ISSUE,
        "title": "A pull request",
        "body": "body",
        "state": "open",
        "labels": [],
        "assignees": [],
        "created_at": "2026-10-01T00:00:00Z",
        "user": {"login": "human", "id": HUMAN_ID},
        "pull_request": {"url": "https://api.github.test/pulls/42"},
    }
    with patch.object(
        GitHubStepTracker, "_request", return_value=_StubResponse(payload)
    ):
        fetched = _github_tracker().fetch_input(ISSUE, "issue")
    assert fetched.input_type == "pull-request"
    assert fetched.number == ISSUE
