"""Relay from a pull-request Workflow to a pull-request Workflow (#893, §22).

A `pull-request` Workflow whose Terminal Outcome declares `relay` to
another `pull-request` Workflow hands over its own input pull request:
the sender's single terminal comment on that pull request carries the
v2 Relay record (naming the source issue only where the chain started
from one, and the head the sending Attempt ended on), the receiver's
Relay Label rides the existing add-end-labels write, and the receiver
claims the pull request under its Relay lane — gated by its
`input.ci-status`, `drafts` and label filters, and `relay-replaced`
where the live head has moved. A ``pull-request`` sender to an
``issue`` receiver stays refused.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text
from support.workflow_config import load_config

from coding_agent.inputs.claim import ClaimConfig, ConfirmedClaim, sweep_and_claim
from coding_agent.inputs.port import CiActionsJob, InputComment, TrackedInput
from coding_agent.inputs.queue import list_eligible_inputs
from coding_agent.inputs.relay import (
    RelayConfig,
    newest_terminal_pr_relay,
    relay_exclusion_reason,
)
from coding_agent.ledger.store import AttemptPin, RunLedger
from coding_agent.operator.probe import _build_probe_lane_configs
from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    parse_relay_block,
    render_relay_block,
    render_relay_section,
)
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
    render_terminal_comment,
    terminal_writes_for_outcome,
)
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

ISSUE = 7
PULL = 101
HEAD = "a" * 40
PUSHED = "b" * 40
RELAY_LABEL = "relay:merge"
SENDER = "review#101/1"
HEAD_BRANCH = "feature-x"


def _origin() -> OriginAuthorisation:
    return OriginAuthorisation(
        actor="alice",
        actor_id=42,
        actor_type="User",
        actor_at="2026-11-01T00:00:00Z",
    )


def _record(**overrides: object) -> RelayRecord:
    fields: dict[str, object] = {
        "source_attempt": SENDER,
        "source_workflow": "review",
        "target_workflow": "merge",
        "issue": None,
        "outcome": "completed",
        "relay_label": RELAY_LABEL,
        "origin": _origin(),
        "identity_mode": "dedicated",
        "pull_request": PULL,
        "head_sha": HEAD,
    }
    fields.update(overrides)
    return RelayRecord(**fields)  # type: ignore[arg-type]


# --- The v2 record: round-trip, legacy reading, older readers ----------------


def test_pr_sender_record_round_trips_without_a_source_issue() -> None:
    """§22: a chain that started on the pull request omits `issue`."""
    record = _record()

    block = render_relay_block(record)

    assert block.startswith("<!-- relay-record v2\n")
    assert "\nissue:" not in block
    assert parse_relay_block(block) == record
    assert parse_relay_block(render_relay_section(record)) == record
    assert "from issue" not in render_relay_section(record)


def test_pr_sender_record_round_trips_with_a_source_issue() -> None:
    """§22: a chain that started from an issue names it in the record."""
    record = _record(issue=ISSUE)

    assert parse_relay_block(render_relay_block(record)) == record
    assert f"issue #{ISSUE}" in render_relay_section(record)


def test_legacy_v1_records_are_still_read() -> None:
    """§22: records written by earlier releases read unchanged."""
    legacy = RelayRecord(
        source_attempt="implement#7/1",
        source_workflow="implement",
        target_workflow="merge",
        issue=ISSUE,
        outcome="completed",
        relay_label=RELAY_LABEL,
        origin=_origin(),
        identity_mode="dedicated",
        pull_request=PULL,
    )

    block = render_relay_block(legacy)

    assert block.startswith("<!-- relay-record v1\n")
    assert parse_relay_block(block) == legacy


def test_an_older_release_reads_a_v2_record_as_absent() -> None:
    """§22: a v1-only reader finds no fence in a pull-request record."""

    def old_reader(body: str) -> RelayRecord | None:
        if "<!-- relay-record v1\n" not in body:
            return None
        return parse_relay_block(body)

    assert old_reader(render_relay_block(_record())) is None
    assert old_reader(render_relay_block(_record(issue=ISSUE))) is None


def test_a_v1_record_without_issue_reads_as_absent() -> None:
    """§22: only the v2 shape may omit the source issue."""
    block = render_relay_block(_record(issue=ISSUE)).replace("v2", "v1").replace(
        f"issue: {ISSUE}\n", ""
    )

    assert parse_relay_block(block) is None


# --- Trust: newest terminal, marker shape, human labels -----------------------


def _comment(tracker: FakeStepTracker, body: str) -> InputComment:
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _terminal(
    attempt: str,
    record: RelayRecord | None,
    *,
    author_id: int | None = None,
    comment_id: int = 1,
) -> InputComment:
    tracker = FakeStepTracker()
    body = render_terminal_comment(
        attempt_id=attempt,
        outcome="completed",
        marker_text=terminal_marker_text(attempt),
        ending_step="work",
        step_result="reviewed",
        workflow_end="completed",
        handoff_section=render_relay_section(record) if record is not None else "",
    )
    return InputComment(
        comment_id=comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id if author_id is None else author_id,
    )


def test_newest_terminal_pr_sender_record_is_trusted() -> None:
    """§22: author id, terminal marker, newest comment, matching names."""
    tracker = FakeStepTracker()
    record = _record(issue=ISSUE)
    comments = [
        _terminal("implement#7/1", None, comment_id=1),
        _terminal(SENDER, record, comment_id=2),
    ]

    found = newest_terminal_pr_relay(
        comments,
        agent_id=tracker.agent_id,
        workflow_id="merge",
        relay_label=RELAY_LABEL,
        pull_number=PULL,
        format_marker=tracker.format_marker,
    )

    assert found is not None
    assert found[0] == record


def test_untrusted_or_superseded_pr_sender_records_read_as_absent() -> None:
    tracker = FakeStepTracker()

    def found(comments: list[InputComment]) -> object:
        return newest_terminal_pr_relay(
            comments,
            agent_id=tracker.agent_id,
            workflow_id="merge",
            relay_label=RELAY_LABEL,
            pull_number=PULL,
            format_marker=tracker.format_marker,
        )

    forged = _terminal(SENDER, _record(), author_id=12345)
    wrong_marker = _terminal("implement#7/1", _record())
    superseding = _terminal("merge#101/1", None, comment_id=2)
    relayed = _terminal(SENDER, _record())

    assert found([forged]) is None
    assert found([wrong_marker]) is None
    assert found([relayed, superseding]) is None


# --- Exclusion reasons: head replaced, drafts, filters ------------------------


def _pr(*labels: str, head_sha: str | None = HEAD, draft: bool = False) -> TrackedInput:
    return TrackedInput(
        number=PULL,
        input_type="pull-request",
        title="Review me",
        body="body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=head_sha,
        base_branch="main",
        head_branch=HEAD_BRANCH,
        draft=draft,
    )


def _exclusion(candidate: TrackedInput, **overrides: object) -> str | None:
    fields: dict[str, object] = {
        "record": _record(issue=ISSUE),
        "declared": True,
        "relay_label": RELAY_LABEL,
        "blocker_open": False,
        "claim_in_force": False,
        "head_sha": HEAD,
    }
    fields.update(overrides)
    return relay_exclusion_reason(candidate, **fields)  # type: ignore[arg-type]


def test_a_moved_head_is_relay_replaced() -> None:
    """§22: someone else pushed after the Relay, so a human decides."""
    assert _exclusion(_pr(RELAY_LABEL, head_sha=PUSHED)) == "relay-replaced"
    assert _exclusion(_pr(RELAY_LABEL)) is None


def test_drafts_filter_applies_on_this_lane() -> None:
    """§22/§5.3: `drafts: exclude` excludes a draft relayed pull request."""
    assert _exclusion(_pr(RELAY_LABEL, draft=True)) == "draft"
    assert _exclusion(_pr(RELAY_LABEL, draft=True), drafts="include") is None


def test_label_filters_apply_on_this_lane() -> None:
    """§22/§5.3: require-all / require-any / exclude narrow the lane."""
    assert _exclusion(_pr(RELAY_LABEL), require_all=("ci:green",)) == "require-all"
    assert (
        _exclusion(_pr(RELAY_LABEL, "ci:green"), require_all=("ci:green",)) is None
    )
    assert _exclusion(_pr(RELAY_LABEL), require_any=("ci:green",)) == "require-any"
    assert _exclusion(_pr(RELAY_LABEL, "hold"), exclude=("hold",)) == "exclude"


# --- Configuration: PR -> PR accepts, PR -> issue and unfinished refuse -------

_PR_RELAY_YAML = """\
version: 4
target: {kind: github, repository: OWNER/REPO, base-branch: main, token-env: GITHUB_TOKEN}
models:
  sonnet: {provider: anthropic, model: claude-sonnet-5, endpoint: messages, effort: medium, api-key-env: ANTHROPIC_API_KEY,
           prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2, cache-write: 2.5}, context-window-tokens: 1000000, context-threshold-tokens: 80000, output-cap-tokens: 32000}
workflows:
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes: {completed: {labels: [reviewed], relay: merge}}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {summary: document}
        routes: {reviewed: {end: completed}}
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


def _load(text: str, tmp_path: Path) -> tuple[object, list[object]]:
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    config, faults = load_config(path)
    return config, list(faults)


def test_pull_request_to_pull_request_relay_validates(tmp_path: Path) -> None:
    """§3/§22: `review -> merge` (pull-request -> pull-request) is valid."""
    config, faults = _load(_PR_RELAY_YAML, tmp_path)

    assert faults == []
    assert config is not None


def test_pull_request_to_issue_relay_is_refused_naming_the_key(
    tmp_path: Path,
) -> None:
    """§3: a pull-request sender to an issue receiver stays refused."""
    text = _PR_RELAY_YAML.replace("relay: merge}}", "relay: implement}}").replace(
        "input: {type: pull-request, label: agent:merge, relay-label: relay:merge, ci-status: [red, none]}",
        "input: {type: issue, label: agent:merge, relay-label: relay:merge}",
    )
    # The receiver keeps a pull-request-shaped step out of the way by
    # also swapping its operation for an agent step shape is unnecessary:
    # the pairing refusal must name the relay key regardless.
    text = text.replace(
        "  merge:\n",
        "  implement:\n",
    ).replace(
        """    steps:
      work:
        operation: read-ci-status
        routes: {red: {end: completed}, green: {end: completed}, pending: {end: unfinished}, none: {end: completed}}""",
        """    steps:
      work:
        operation: check-readiness
        routes: {ready: {end: completed}, not-ready: {end: blocked}}""",
    )

    _config, faults = _load(text, tmp_path)

    assert any(
        "workflows.review.outcomes.completed.relay" in str(fault)
        and "applies only to pull-request Workflows" in str(fault)
        for fault in faults
    ), [str(fault) for fault in faults]


def test_pull_request_self_relay_is_refused(tmp_path: Path) -> None:
    """§3: a pull-request Workflow cannot relay to itself."""
    text = _PR_RELAY_YAML.replace("relay: merge}}", "relay: review}}")

    _config, faults = _load(text, tmp_path)

    assert any(
        "workflows.review.outcomes.completed.relay" in str(fault) for fault in faults
    ), [str(fault) for fault in faults]


# --- Sender: the terminal comment on the pull request carries the record -----


def _review_workflow() -> Workflow:
    return Workflow(
        id="review",
        model="sonnet",
        input=InputDecl(type="pull-request", label="agent:review"),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        outcomes={"completed": ("reviewed",)},
        relays={"completed": "merge"},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"reviewed": {}}),
                max_executions=1,
                routes={"reviewed": RouteTarget(end="completed")},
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
                agent=Agent(results={"reviewed": {}}),
                max_executions=1,
                routes={"reviewed": RouteTarget(end="completed")},
            ),
        },
    )


def _pin(
    attempt: str,
    *,
    input_head: str | None = HEAD,
    relay_source_attempt: str | None = None,
    resume_source_attempt: str | None = None,
) -> AttemptPin:
    return AttemptPin(
        attempt_id=attempt,
        workflow_id="review",
        input_type="pull-request",
        input_number=PULL,
        title="Review me",
        body="body",
        fingerprint="f",
        base_revision="c" * 40,
        input_head=input_head,
        head_branch=HEAD_BRANCH,
        base_branch="main",
        selection_actor="alice",
        selection_actor_id=42,
        selection_actor_type="User",
        selection_actor_at="2026-11-01T00:00:00Z",
        identity_mode="dedicated",
        relay_source_attempt=relay_source_attempt,
        resume_source_attempt=resume_source_attempt,
    )


def _open(
    ledger: RunLedger,
    attempt: str,
    pin: AttemptPin,
    *,
    earlier: AttemptPin | None = None,
) -> None:
    review = _review_workflow()
    merge = _merge_workflow()
    if earlier is not None:
        ledger.open_attempt(
            earlier.attempt_id,
            effective_configuration=full_effective_configuration(
                review, other_workflows=(merge,)
            ),
        )
        ledger.record_attempt_pin(earlier)
    ledger.open_attempt(
        attempt,
        effective_configuration=full_effective_configuration(
            review, other_workflows=(merge,)
        ),
    )
    ledger.record_attempt_pin(pin)


def _finish(
    tracker: FakeStepTracker, ledger: RunLedger, attempt: str = SENDER
) -> None:
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt,
        target=FinalisationTarget(
            number=PULL, input_type="pull-request", selection_label="agent:review"
        ),
        decision=WorkflowEnded(
            category="completed",
            reason="ended at end completed after result reviewed of step work",
            ending_step="work",
            step_result="reviewed",
            workflow_end="completed",
        ),
        end_labels_for={},
    )


def _terminal_bodies(tracker: FakeStepTracker) -> list[str]:
    return [c.body for c in tracker.comments if "kind=terminal" in c.body]


def _sender_tracker() -> FakeStepTracker:
    tracker = FakeStepTracker()
    tracker.inputs[PULL] = _pr("agent:review")
    return tracker


def test_pr_sender_terminal_comment_carries_record_and_label(
    tmp_path: Path,
) -> None:
    """§22/§15.3: one comment on the PR, label in the end-labels write."""
    tracker = _sender_tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open(ledger, SENDER, _pin(SENDER))

    _finish(tracker, ledger)

    bodies = _terminal_bodies(tracker)
    assert len(bodies) == 1
    assert len(tracker.comments) == 1
    record = parse_relay_block(bodies[0])
    assert record is not None
    assert (record.source_attempt, record.source_workflow) == (SENDER, "review")
    assert (record.target_workflow, record.pull_request) == ("merge", PULL)
    assert record.issue is None
    assert record.head_sha == HEAD
    assert (record.origin.actor, record.origin.actor_id) == ("alice", 42)
    labels = tracker.inputs[PULL].labels
    assert RELAY_LABEL in labels and "reviewed" in labels
    assert "agent:review" not in labels
    stored = ledger.get_outcome(SENDER)
    assert stored is not None
    assert list(stored.writes) == list(terminal_writes_for_outcome())
    ledger.close()


def test_pr_sender_carries_the_source_issue_through_a_relay_chain(
    tmp_path: Path,
) -> None:
    """§22: issue -> pull-request -> pull-request names the origin issue."""
    tracker = _sender_tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open(
        ledger,
        SENDER,
        _pin(SENDER, relay_source_attempt="implement#7/1"),
    )

    _finish(tracker, ledger)

    record = parse_relay_block(_terminal_bodies(tracker)[0])
    assert record is not None
    assert record.issue == ISSUE
    assert (record.origin.actor, record.origin.actor_id) == ("alice", 42)
    ledger.close()


def test_pr_sender_claimed_through_ci_resume_relays_its_series(
    tmp_path: Path,
) -> None:
    """§22/§23: a resume-claimed sender relays its series authorisation."""
    tracker = _sender_tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    earlier = _pin("review#101/1", relay_source_attempt="implement#7/1")
    _open(
        ledger,
        "review#101/2",
        _pin("review#101/2", resume_source_attempt="review#101/1"),
        earlier=earlier,
    )

    _finish(tracker, ledger, "review#101/2")

    record = parse_relay_block(_terminal_bodies(tracker)[0])
    assert record is not None
    assert record.source_attempt == "review#101/2"
    assert record.issue == ISSUE
    assert (record.origin.actor, record.origin.actor_id) == ("alice", 42)
    ledger.close()


def test_pr_sender_names_the_head_it_pushed(tmp_path: Path) -> None:
    """§22: the record names the head the sending Attempt ended on."""
    tracker = _sender_tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open(ledger, SENDER, _pin(SENDER))
    ledger.record_step_effect_intent(
        SENDER,
        "work",
        1,
        0,
        rendered_payload="commit-and-push review#101/1",
        expected_target={
            "operation": "commit-and-push",
            "branch": HEAD_BRANCH,
            "revision": PUSHED,
        },
    )
    ledger.record_step_effect_receipt(
        SENDER, "work", 1, 0, remote_id=PUSHED
    )
    tracker.inputs[PULL] = _pr("agent:review", head_sha=PUSHED)

    _finish(tracker, ledger)

    record = parse_relay_block(_terminal_bodies(tracker)[0])
    assert record is not None
    assert record.head_sha == PUSHED
    ledger.close()


def test_pr_sender_without_a_determinable_head_records_no_relay(
    tmp_path: Path,
) -> None:
    """§22: no ended head, no Relay — only the diagnostic, no label."""
    tracker = _sender_tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open(ledger, SENDER, _pin(SENDER, input_head=None))

    _finish(tracker, ledger)

    body = _terminal_bodies(tracker)[0]
    assert "missing-head-sha" in body
    assert parse_relay_block(body) is None
    assert RELAY_LABEL not in tracker.inputs[PULL].labels
    ledger.close()


@pytest.mark.parametrize(
    "fail_on", ["post_comment", "remove_label", "add_labels"]
)
def test_pr_sender_recovery_finishes_the_relay_exactly_once(
    tmp_path: Path, fail_on: str
) -> None:
    """§16/§22: restart after a terminal write replays, never duplicates."""
    tracker = _sender_tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    _open(ledger, SENDER, _pin(SENDER))
    tracker.fail_on = fail_on
    with pytest.raises(RuntimeError):
        _finish(tracker, ledger)
    if fail_on != "post_comment":
        assert RELAY_LABEL not in tracker.inputs[PULL].labels
    before = _terminal_bodies(tracker)

    tracker.fail_on = None
    _finish(tracker, ledger)

    if before:
        assert _terminal_bodies(tracker) == before
    assert len(tracker.comments) == 1
    assert parse_relay_block(_terminal_bodies(tracker)[0]) is not None
    assert RELAY_LABEL in tracker.inputs[PULL].labels
    ledger.close()


# --- Intake and listing: the relayed pull request is claimed and listed ------


def _ci_job() -> CiActionsJob:
    return CiActionsJob(
        job_id=1,
        run_id=10,
        workflow_name="check",
        job_name="lint",
        status="completed",
        conclusion="failure",
        head_sha=HEAD,
        details_url="https://example.test/lint",
    )


def _merge_effective() -> dict[str, object]:
    return {
        "workflow": {
            "id": "merge",
            "input": {"relay_label": RELAY_LABEL},
            "relay_sources": {"review": ["completed"]},
        }
    }


def _claim_config(tracker: FakeStepTracker) -> ClaimConfig:
    return ClaimConfig(
        workflow_id="merge",
        input_type="pull-request",
        selection_label="agent:merge",
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        effective_configuration={"workflow": "merge"},
        ci_status=("red", "none"),
    )


def _relay_config(tracker: FakeStepTracker) -> RelayConfig:
    return RelayConfig(
        workflow_id="merge",
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=_merge_effective(),
    )


def _sweep(
    tracker: FakeStepTracker, ledger: RunLedger, **kwargs: object
) -> object:
    return sweep_and_claim(
        tracker,
        tracker,
        ledger,
        _claim_config(tracker),
        relay=_relay_config(tracker),
        merge_base_resolver=lambda head, tip: "m" * 40,
        **kwargs,  # type: ignore[arg-type]
    )


def _post_record(tracker: FakeStepTracker, record: RelayRecord) -> None:
    body = render_terminal_comment(
        attempt_id=SENDER,
        outcome="completed",
        marker_text=terminal_marker_text(SENDER),
        ending_step="work",
        step_result="reviewed",
        workflow_end="completed",
        handoff_section=render_relay_section(record),
    )
    _comment(tracker, body)


def test_pr_sender_relay_is_claimed_with_origin_authorisation(
    tmp_path: Path,
) -> None:
    """§22: the receiver pins the originating human authorisation."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_ci_job()]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    _post_record(tracker, _record(issue=ISSUE))
    ledger = RunLedger(tmp_path / "ledger.db")

    claimed = _sweep(tracker, ledger)

    assert isinstance(claimed, ConfirmedClaim)
    pin = ledger.get_attempt_pin(claimed.attempt_id)
    assert pin is not None
    assert pin.relay_source_attempt == SENDER
    assert (pin.selection_actor, pin.selection_actor_id) == ("alice", 42)
    ledger.close()


def test_pr_sender_relay_with_a_moved_head_claims_nothing(
    tmp_path: Path,
) -> None:
    """§22: a live head differing from the record is `relay-replaced`."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_ci_job()]
    tracker.inputs[PULL] = _pr(RELAY_LABEL, head_sha=PUSHED)
    _post_record(tracker, _record())
    ledger = RunLedger(tmp_path / "ledger.db")
    diagnostics: list[tuple[int, str]] = []

    claimed = _sweep(
        tracker, ledger, relay_diagnose=lambda n, r: diagnostics.append((n, r))
    )

    assert claimed is None
    assert diagnostics == [(PULL, "relay-replaced")]
    ledger.close()


def test_pr_sender_relay_label_without_a_record_authorises_nothing(
    tmp_path: Path,
) -> None:
    """§22: a human-applied Relay Label alone authorises nothing."""
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_ci_job()]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    ledger = RunLedger(tmp_path / "ledger.db")
    diagnostics: list[tuple[int, str]] = []

    claimed = _sweep(
        tracker, ledger, relay_diagnose=lambda n, r: diagnostics.append((n, r))
    )

    assert claimed is None
    assert diagnostics == [(PULL, "relay-replaced")]
    ledger.close()


def test_queue_and_probe_list_the_relayed_pull_request(
    tmp_path: Path,
) -> None:
    """§22: `queue list` and the Probe report the relayed PR eligible."""
    config, faults = _load(_PR_RELAY_YAML, tmp_path)
    assert faults == [] and config is not None
    tracker = FakeStepTracker()
    tracker.ci_jobs = [_ci_job()]
    tracker.inputs[PULL] = _pr(RELAY_LABEL)
    _post_record(tracker, _record(issue=ISSUE))
    ledger = RunLedger(tmp_path / "ledger.db")

    claim_config, _pickup, relay, _resume = _build_probe_lane_configs(
        config.workflows["merge"],  # type: ignore[attr-defined]
        config,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
    )
    assert relay is not None
    enumeration = list_eligible_inputs(
        tracker, tracker, ledger, claim_config, relay=relay
    )

    assert [(entry.number, entry.lane) for entry in enumeration.entries] == [
        (PULL, "relay")
    ]
    ledger.close()
