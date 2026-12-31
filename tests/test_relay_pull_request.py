"""Relay from an issue Workflow to a pull-request Workflow (#780, §22).

An `issue` Workflow whose Terminal Outcome declares `relay` to a
`pull-request` Workflow hands over its delivery pull request: the sender
writes the receiver's Relay Label plus a Relay record naming the delivery
pull request on that pull request (with an audit copy of the record on the
source issue), and the receiver claims the pull request under its Relay
lane, gated by its `input.ci-status` like Selection. A human-applied Relay
Label still authorises nothing; only the Agent Identity's trusted record
does.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from support.workflow_config import load_config

from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    parse_relay_block,
    render_relay_block,
    render_relay_section,
)
from coding_agent.workflow.effective import (
    effective_relay_target_entry,
)

ISSUE = 7
PULL = 101
RELAY_LABEL = "relay:merge"


def _origin() -> OriginAuthorisation:
    return OriginAuthorisation(
        actor="alice",
        actor_id=42,
        actor_type="User",
        actor_at="2026-11-01T00:00:00Z",
    )


def _record(**overrides: object) -> RelayRecord:
    fields: dict[str, object] = {
        "source_attempt": "implement#7/1",
        "source_workflow": "implement",
        "target_workflow": "merge",
        "issue": ISSUE,
        "outcome": "completed",
        "relay_label": RELAY_LABEL,
        "origin": _origin(),
        "identity_mode": "dedicated",
    }
    fields.update(overrides)
    return RelayRecord(**fields)  # type: ignore[arg-type]


# --- The record names the delivery pull request -------------------------------


def test_pr_record_round_trips_with_delivery_pull_request() -> None:
    """§22: a pull-request Relay renders and parses with its delivery PR."""
    record = _record(pull_request=PULL)

    assert parse_relay_block(render_relay_block(record)) == record
    assert parse_relay_block(render_relay_section(record)) == record


def test_pr_record_headline_names_the_delivery_pull_request() -> None:
    """§22: the operator-visible headline pins the pull request handed over."""
    section = render_relay_section(_record(pull_request=PULL))

    assert f"pull request #{PULL}" in section
    assert f"issue #{ISSUE}" in section


def test_issue_record_headline_names_the_target_issue() -> None:
    """§22: an issue Relay (no delivery PR) keeps the issue headline."""
    section = render_relay_section(_record())

    assert f"passes #{ISSUE} to" in section
    assert "pull request" not in section


def test_pr_record_rejects_a_non_positive_pull_request() -> None:
    """§22: a forged pull-request field reads as absent, never as a guess."""
    assert (
        parse_relay_block(
            render_relay_block(_record(pull_request=PULL)).replace(
                f"pull_request: {PULL}", "pull_request: 0"
            )
        )
        is None
    )
    assert (
        parse_relay_block(
            render_relay_block(_record(pull_request=PULL)).replace(
                f"pull_request: {PULL}", "pull_request: seven"
            )
        )
        is None
    )


# --- Configuration: the issue -> pull-request edge ----------------------------

VALID_PR_RELAY = """\
version: 4
target: {kind: github, repository: OWNER/REPO, base-branch: main, token-env: GITHUB_TOKEN}
models:
  sonnet: {provider: anthropic, model: claude-sonnet-5, endpoint: messages, effort: medium, api-key-env: ANTHROPIC_API_KEY,
           prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2, cache-write: 2.5}, context-window-tokens: 1000000, context-threshold-tokens: 80000, output-cap-tokens: 32000}
workflows:
  implement:
    model: sonnet
    input: {type: issue, label: ready-for-agent}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      completed: {labels: [agent-pr-open], relay: merge}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        routes: {done: open-pr}
      open-pr:
        operation: open-pull-request
        with: {body: work.done.summary}
        routes: {opened: {end: completed}, already-open: {end: completed}, unavailable-revision: {end: failed}}
  merge:
    model: sonnet
    input: {type: pull-request, label: agent:merge, relay-label: relay:merge, ci-status: [red, none]}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        operation: read-ci-status
        routes: {red: {end: completed}, green: {end: completed}, pending: {end: unfinished}, none: {end: completed}}
"""


def test_issue_to_pull_request_relay_validates(tmp_path: Path) -> None:
    """§3: `implement -> merge` (issue -> pull-request) is a valid Relay."""
    path = tmp_path / "workflows.yaml"
    path.write_text(VALID_PR_RELAY, encoding="utf-8")

    config, faults = load_config(path)

    assert faults == []
    assert config is not None
    assert config.workflows["implement"].relays == {"completed": "merge"}


def test_effective_record_carries_the_receiver_input_type(tmp_path: Path) -> None:
    """§22: the pinned record routes a pull-request Relay to the delivery PR."""
    from coding_agent.workflow.effective import _workflow_record

    path = tmp_path / "workflows.yaml"
    path.write_text(VALID_PR_RELAY, encoding="utf-8")
    config, faults = load_config(path)
    assert faults == [] and config is not None

    sender = {"workflow": _workflow_record(config.workflows["implement"], config)}

    entry = effective_relay_target_entry(sender, "completed")
    assert entry is not None
    assert (entry.workflow, entry.label) == ("merge", RELAY_LABEL)
    assert entry.input_type == "pull-request"


def test_legacy_relay_entry_without_input_type_reads_as_issue() -> None:
    """§22: a record pinned before #780 relays to the Target Issue itself."""
    from support.effective_config import make_test_record

    record = make_test_record(
        relays={"completed": {"workflow": "implement", "label": "triaged"}},
    )

    entry = effective_relay_target_entry(record, "completed")
    assert entry is not None
    assert entry.input_type == "issue"


# --- Sender: the Relay Label and record land on the delivery pull request ------

from support.effective_config import full_effective_configuration

from coding_agent.ledger.store import AttemptPin
from coding_agent.runtime.relay import parse_relay_block as _parse_relay_block
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
)
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)


def _sender_workflow() -> Workflow:
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label="ready-for-agent"),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        outcomes={"completed": ("agent-pr-open",)},
        relays={"completed": "merge"},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )


def _merge_workflow() -> Workflow:
    return Workflow(
        id="merge",
        model="sonnet",
        input=InputDecl(
            type="pull-request",
            label="agent:merge",
            relay_label=RELAY_LABEL,
            ci_status=("red", "none"),
        ),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )


def _issue(number: int = ISSUE, *labels: str) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title="t",
        body="b",
        is_open=True,
        labels=labels,
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )


def _open_sender(
    ledger: RunLedger,
    sender: Workflow,
    receiver: Workflow,
    *,
    delivery_pull: int | None = PULL,
    issue_number: int = ISSUE,
) -> None:
    ledger.open_attempt(
        f"implement#{issue_number}/1",
        effective_configuration=full_effective_configuration(
            sender, other_workflows=(receiver,)
        ),
    )
    ledger.record_attempt_pin(
        AttemptPin(
            attempt_id=f"implement#{issue_number}/1",
            workflow_id="implement",
            input_type="issue",
            input_number=issue_number,
            title="t",
            body="b",
            fingerprint="f",
            base_revision="a" * 40,
            selection_actor="alice",
            selection_actor_id=42,
            selection_actor_type="User",
            selection_actor_at="2026-11-28T10:00:00Z",
            identity_mode="dedicated",
        )
    )
    if delivery_pull is not None:
        ledger.record_step_effect_intent(
            f"implement#{issue_number}/1",
            "open-pr",
            1,
            0,
            rendered_payload=f"open-pull-request implement#{issue_number}/1",
            expected_target={"operation": "open-pull-request"},
        )
        ledger.record_step_effect_receipt(
            f"implement#{issue_number}/1",
            "open-pr",
            1,
            0,
            remote_id=str(delivery_pull),
        )


def _finish_sender(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    sender: Workflow,
    *,
    code_host: FakeStepTracker | None = None,
    issue_number: int = ISSUE,
) -> None:
    finish_attempt(
        inputs=tracker,
        code_host=code_host or tracker,
        ledger=ledger,
        attempt_id=f"implement#{issue_number}/1",
        target=FinalisationTarget(
            number=issue_number,
            input_type="issue",
            selection_label="ready-for-agent",
        ),
        decision=WorkflowEnded(
            category="completed",
            reason="ended at end completed after result done of step work",
            ending_step="work",
            step_result="done",
            workflow_end="completed",
        ),
        end_labels_for={},
    )


def _issue_terminal_body(tracker: FakeStepTracker) -> str:
    bodies = [
        c.body
        for c in tracker.comments
        if "kind=terminal" in c.body and "pull request" not in c.body.splitlines()[0]
        or "kind=terminal" in c.body
        and "Relay: implement#7/1 passes #" in c.body
    ]
    assert bodies, "no issue terminal comment found"
    return bodies[0]


def test_pr_target_writes_label_and_record_to_delivery_pr(tmp_path: Path) -> None:
    """§22: the delivery PR gets the Relay Label; the issue keeps an audit copy."""
    from coding_agent.inputs.claim import terminal_marker_for

    sender, receiver = _sender_workflow(), _merge_workflow()
    tracker = FakeStepTracker()
    pr_tracker = FakeStepTracker()
    tracker.inputs[ISSUE] = _issue(ISSUE, "ready-for-agent")
    pr_tracker.inputs[PULL] = _pr()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(ledger, sender, receiver)

    _finish_sender(tracker, ledger, sender, code_host=pr_tracker)

    # The Relay Label rides the delivery pull request, never the issue.
    assert RELAY_LABEL in pr_tracker.inputs[PULL].labels
    assert RELAY_LABEL not in tracker.inputs[ISSUE].labels
    assert "ready-for-agent" not in tracker.inputs[ISSUE].labels
    # The delivery PR carries the trusted record plus the source marker.
    pr_bodies = [c.body for c in pr_tracker.comments]
    record = next(
        (_parse_relay_block(body) for body in pr_bodies if _parse_relay_block(body)),
        None,
    )
    assert record is not None
    assert (record.pull_request, record.issue) == (PULL, ISSUE)
    assert (record.source_attempt, record.source_workflow) == (
        "implement#7/1",
        "implement",
    )
    assert (record.target_workflow, record.relay_label) == ("merge", RELAY_LABEL)
    assert (record.origin.actor, record.origin.actor_id) == ("alice", 42)
    assert (
        pr_tracker.format_marker(terminal_marker_for("implement#7/1"))
        in next(b for b in pr_bodies if _parse_relay_block(b))
    )
    # The issue terminal comment carries the audit copy of the same record.
    issue_bodies = [c.body for c in tracker.comments]
    issue_records = [
        _parse_relay_block(body)
        for body in issue_bodies
        if "passes pull request" in body and _parse_relay_block(body) is not None
    ]
    assert any(r == record for r in issue_records)


def test_pr_target_without_delivery_pr_records_a_diagnostic(
    tmp_path: Path,
) -> None:
    """§22: no delivery PR means no Relay, only a `missing-delivery-pr` line."""
    sender, receiver = _sender_workflow(), _merge_workflow()
    tracker = FakeStepTracker()
    tracker.inputs[ISSUE] = _issue(ISSUE, "ready-for-agent")
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(ledger, sender, receiver, delivery_pull=None)

    _finish_sender(tracker, ledger, sender)

    assert RELAY_LABEL not in tracker.inputs[ISSUE].labels
    body = _issue_terminal_body(tracker)
    assert "no relay (missing-delivery-pr)" in body
    assert _parse_relay_block(body) is None


def test_pr_terminal_replay_never_duplicates_the_pr_writes(
    tmp_path: Path,
) -> None:
    """§16/§22: recovery replays the delivery-PR writes exactly once."""
    sender, receiver = _sender_workflow(), _merge_workflow()
    tracker = FakeStepTracker()
    pr_tracker = FakeStepTracker()
    tracker.inputs[ISSUE] = _issue(ISSUE, "ready-for-agent")
    pr_tracker.inputs[PULL] = _pr()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(ledger, sender, receiver)

    _finish_sender(tracker, ledger, sender, code_host=pr_tracker)
    _finish_sender(tracker, ledger, sender, code_host=pr_tracker)

    assert pr_tracker.inputs[PULL].labels.count(RELAY_LABEL) == 1
    relay_comments = [
        c.body for c in pr_tracker.comments if _parse_relay_block(c.body) is not None
    ]
    pr_relays = [
        body
        for body in relay_comments
        if _parse_relay_block(body) is not None
        and _parse_relay_block(body).pull_request == PULL  # type: ignore[union-attr]
    ]
    assert len(pr_relays) == 1


def test_same_number_sender_writes_only_to_mr_facet_and_replays_once(
    tmp_path: Path,
) -> None:
    """#997: issue #12 handing over MR !12 writes to the MR facet only."""
    from dataclasses import replace as dataclass_replace

    sender, receiver = _sender_workflow(), _merge_workflow()
    issue_tracker = FakeStepTracker()
    pr_tracker = FakeStepTracker()
    same = 12
    issue_tracker.inputs[same] = _issue(same, "ready-for-agent")
    pr_tracker.inputs[same] = dataclass_replace(_pr("keep-me"), number=same)
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(
        ledger, sender, receiver, delivery_pull=same, issue_number=same
    )

    _finish_sender(
        issue_tracker, ledger, sender, code_host=pr_tracker, issue_number=same
    )
    # Recovery replay (stored outcome) repeats no external PR-relay write.
    _finish_sender(
        issue_tracker, ledger, sender, code_host=pr_tracker, issue_number=same
    )

    assert RELAY_LABEL in pr_tracker.inputs[same].labels
    assert "keep-me" in pr_tracker.inputs[same].labels
    assert RELAY_LABEL not in issue_tracker.inputs[same].labels
    pr_records = [
        _parse_relay_block(c.body) for c in pr_tracker.comments
    ]
    pr_records = [r for r in pr_records if r is not None]
    assert len(pr_records) == 1
    only_record = pr_records[0]
    assert only_record is not None
    assert (only_record.issue, only_record.pull_request) == (same, same)
    assert only_record.version == 1
    # No pull-request-typed write ever reached the issue tracker port.
    assert not any(
        name in {"post_comment", "add_labels"}
        and args[0] == same
        and args[1] == "pull-request"
        for name, args in issue_tracker.calls
    )
    assert any(
        name == "post_comment" and args[1] == "pull-request"
        for name, args in pr_tracker.calls
    )


def test_consumed_relay_label_is_not_reapplied_on_recovery(
    tmp_path: Path,
) -> None:
    """#997: an already-recorded Relay returns with no writes on replay."""
    from dataclasses import replace as dataclass_replace

    sender, receiver = _sender_workflow(), _merge_workflow()
    issue_tracker = FakeStepTracker()
    pr_tracker = FakeStepTracker()
    issue_tracker.inputs[ISSUE] = _issue(ISSUE, "ready-for-agent")
    pr_tracker.inputs[PULL] = _pr()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(ledger, sender, receiver)
    _finish_sender(issue_tracker, ledger, sender, code_host=pr_tracker)
    # The receiver's Claim consumed the Relay Label.
    held = pr_tracker.inputs[PULL]
    pr_tracker.inputs[PULL] = dataclass_replace(
        held, labels=tuple(l for l in held.labels if l != RELAY_LABEL)
    )

    _finish_sender(issue_tracker, ledger, sender, code_host=pr_tracker)

    assert RELAY_LABEL not in pr_tracker.inputs[PULL].labels
    records = [
        r
        for r in (_parse_relay_block(c.body) for c in pr_tracker.comments)
        if r is not None
    ]
    assert len(records) == 1


def test_superseded_relay_writes_nothing_on_the_mr(tmp_path: Path) -> None:
    """#997: a newer trusted terminal on the MR supersedes the Relay."""
    sender, receiver = _sender_workflow(), _merge_workflow()
    issue_tracker = FakeStepTracker()
    pr_tracker = FakeStepTracker()
    issue_tracker.inputs[ISSUE] = _issue(ISSUE, "ready-for-agent")
    pr_tracker.inputs[PULL] = _pr()
    _post_pr_comment(pr_tracker, _pr_terminal(None))
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(ledger, sender, receiver)

    _finish_sender(issue_tracker, ledger, sender, code_host=pr_tracker)

    assert RELAY_LABEL not in pr_tracker.inputs[PULL].labels
    assert len(pr_tracker.comments) == 1


@pytest.mark.parametrize(
    "fail_on", ["post_comment", "list_comments", "fetch_input"]
)
def test_gitlab_ensure_failure_propagates_for_recovery(
    tmp_path: Path, fail_on: str
) -> None:
    """#997: on a GitLab host a failed MR relay read/write leaves replay."""
    from dataclasses import replace as dataclass_replace

    from coding_agent.inputs.profile import GITHUB_PROFILE

    sender, receiver = _sender_workflow(), _merge_workflow()
    issue_tracker = FakeStepTracker()
    pr_tracker = FakeStepTracker()
    pr_tracker.profile = dataclass_replace(GITHUB_PROFILE, host_label="GitLab")
    pr_tracker.fail_on = fail_on
    issue_tracker.inputs[ISSUE] = _issue(ISSUE, "ready-for-agent")
    pr_tracker.inputs[PULL] = _pr()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open_sender(ledger, sender, receiver)

    with pytest.raises(RuntimeError):
        _finish_sender(issue_tracker, ledger, sender, code_host=pr_tracker)
    # The outcome row is recorded, so restart recovery replays it once
    # the port is healthy, with no duplicate MR comment.
    assert ledger.get_outcome("implement#7/1") is not None
    pr_tracker.fail_on = None
    _finish_sender(issue_tracker, ledger, sender, code_host=pr_tracker)
    records = [
        r
        for r in (_parse_relay_block(c.body) for c in pr_tracker.comments)
        if r is not None
    ]
    assert len(records) == 1
    assert pr_tracker.inputs[PULL].labels.count(RELAY_LABEL) == 1


# --- Intake: the Relay lane claims the delivery pull request -------------------

from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text

from coding_agent.inputs.claim import (
    ClaimConfig,
    ConfirmedClaim,
    sweep_and_claim,
)
from coding_agent.inputs.port import (
    CiActionsJob,
    InputComment,
    TrackedInput,
)
from coding_agent.inputs.relay import RelayConfig, relay_exclusion_reason
from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.step_finalisation import render_terminal_comment

HEAD = "a" * 40
MERGE_WORKFLOW = "merge"
MERGE_SELECTION_LABEL = "agent:merge"
MERGE_EFFECTIVE: dict[str, object] = {
    "workflow": {
        "id": MERGE_WORKFLOW,
        "input": {"relay_label": RELAY_LABEL},
        "relay_sources": {"implement": ["completed"]},
    }
}


def _job(
    name: str,
    conclusion: str | None,
    head_sha: str = HEAD,
    status: str = "completed",
) -> CiActionsJob:
    return CiActionsJob(
        job_id=1,
        run_id=10,
        workflow_name="check",
        job_name=name,
        status=status,
        conclusion=conclusion,
        head_sha=head_sha,
        details_url=f"https://example.test/{name}",
    )


def _pr(*labels: str) -> TrackedInput:
    return TrackedInput(
        number=PULL,
        input_type="pull-request",
        title="Implement",
        body="body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=HEAD,
        base_branch="main",
        head_branch="implement",
    )


def _pr_terminal(record: object) -> str:
    from coding_agent.runtime.relay import render_relay_section

    assert isinstance(record, RelayRecord) or record is None
    return render_terminal_comment(
        attempt_id="implement#7/1",
        outcome="completed",
        marker_text=terminal_marker_text("implement#7/1"),
        ending_step="open-pr",
        step_result="opened",
        workflow_end="completed",
        handoff_section=render_relay_section(record) if record else "",
    )


def _post_pr_comment(tracker: FakeStepTracker, body: str) -> InputComment:
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _pr_claim_config(tracker: FakeStepTracker) -> ClaimConfig:
    return ClaimConfig(
        workflow_id=MERGE_WORKFLOW,
        input_type="pull-request",
        selection_label=MERGE_SELECTION_LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": MERGE_WORKFLOW},
        ci_status=("red", "none"),
    )


def _pr_relay_config(tracker: FakeStepTracker) -> RelayConfig:
    return RelayConfig(
        workflow_id=MERGE_WORKFLOW,
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=MERGE_EFFECTIVE,
    )


def _no_writes(tracker: FakeStepTracker) -> None:
    writes = {
        "assign_input",
        "post_claim_comment",
        "post_comment",
        "add_labels",
        "remove_label",
        "unassign_input",
        "delete_comment",
    }
    assert not writes & set(tracker.call_names())


def test_valid_pr_relay_is_claimed_when_ci_is_listed(tmp_path: Path) -> None:
    """§22: the delivery PR is claimed with no human action once CI is red."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_job("lint", "failure")]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    _post_pr_comment(tracker, _pr_terminal(_record(pull_request=PULL)))
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _pr_claim_config(tracker),
        relay=_pr_relay_config(tracker),
        merge_base_resolver=lambda head, tip: "m" * 40,
    )

    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.workflow_id == MERGE_WORKFLOW
    assert claimed.input_number == PULL


def test_pr_relay_waits_silently_while_ci_is_pending(tmp_path: Path) -> None:
    """§22: a pending head is skipped with no diagnosis and no write."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_job("lint", None, status="in_progress")]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    _post_pr_comment(tracker, _pr_terminal(_record(pull_request=PULL)))
    ledger = RunLedger(tmp_path / "ledger.db")
    diagnostics: list[tuple[int, str]] = []

    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _pr_claim_config(tracker),
        relay=_pr_relay_config(tracker),
        merge_base_resolver=lambda head, tip: "m" * 40,
        relay_diagnose=lambda number, reason: diagnostics.append((number, reason)),
    )

    assert claimed is None
    assert diagnostics == []
    _no_writes(tracker)


def test_pr_relay_label_without_a_record_authorises_nothing(
    tmp_path: Path,
) -> None:
    """§22: a human-applied Relay Label on the PR claims nothing."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_job("lint", "failure")]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    ledger = RunLedger(tmp_path / "ledger.db")
    diagnostics: list[tuple[int, str]] = []

    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _pr_claim_config(tracker),
        relay=_pr_relay_config(tracker),
        merge_base_resolver=lambda head, tip: "m" * 40,
        relay_diagnose=lambda number, reason: diagnostics.append((number, reason)),
    )

    assert claimed is None
    assert diagnostics == [(PULL, "relay-replaced")]
    _no_writes(tracker)


def test_pr_relay_undeclared_by_the_receiver_is_diagnosed(
    tmp_path: Path,
) -> None:
    """§22: a record the receiver's pin does not declare claims nothing."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_job("lint", "failure")]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    _post_pr_comment(tracker, _pr_terminal(_record(pull_request=PULL)))
    ledger = RunLedger(tmp_path / "ledger.db")
    diagnostics: list[tuple[int, str]] = []
    undeclared = RelayConfig(
        workflow_id=MERGE_WORKFLOW,
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration={
            "workflow": {"id": MERGE_WORKFLOW, "input": {"relay_label": RELAY_LABEL}}
        },
    )

    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _pr_claim_config(tracker),
        relay=undeclared,
        merge_base_resolver=lambda head, tip: "m" * 40,
        relay_diagnose=lambda number, reason: diagnostics.append((number, reason)),
    )

    assert claimed is None
    assert diagnostics == [(PULL, "relay-undeclared")]
    _no_writes(tracker)


def test_pr_exclusion_reason_gates_unlisted_ci_after_shared_guards() -> None:
    """§22: CI gating narrows but never authorises; shared guards run first."""
    record = _record(pull_request=PULL)
    base: dict[str, object] = {
        "record": record,
        "declared": True,
        "relay_label": RELAY_LABEL,
        "blocker_open": False,
        "claim_in_force": False,
        "ci_allowed": ("red", "none"),
    }

    assert (
        relay_exclusion_reason(
            _pr(RELAY_LABEL), ci_result="red", **base  # type: ignore[arg-type]
        )
        is None
    )
    assert (
        relay_exclusion_reason(
            _pr(RELAY_LABEL), ci_result="green", **base  # type: ignore[arg-type]
        )
        == "ci-status"
    )
    assert (
        relay_exclusion_reason(
            _pr(RELAY_LABEL),
            ci_result=None,
            ci_unavailable=True,
            **{k: v for k, v in base.items() if k != "ci_result"},  # type: ignore[arg-type]
        )
        == "ci-status-unavailable"
    )
    # The shared guards still run ahead of the CI gate.
    assert (
        relay_exclusion_reason(
            _pr(RELAY_LABEL),
            ci_result="green",
            claim_in_force=True,
            **{k: v for k, v in base.items() if k not in ("ci_result", "claim_in_force")},  # type: ignore[arg-type]
        )
        == "claim"
    )
