"""A bounded Relay cycle between pull-request Workflows (#894, §3/§22).

``outcomes.<outcome>.relay`` may declare ``{to: <workflow-id>,
max-rounds: <n>}``; a Relay cycle validates only when every cycle carries
at least one bounded edge, and the bound is counted at run time in the
Relay record.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text
from support.workflow_config import load_config

from coding_agent.inputs.claim import ConfirmedClaim, sweep_and_claim
from coding_agent.inputs.port import InputComment, TrackedInput
from coding_agent.inputs.queue import list_eligible_inputs
from coding_agent.ledger.store import AttemptPin, RunLedger
from coding_agent.operator.probe import _build_probe_lane_configs
from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    RelayRound,
    parse_relay_block,
    render_relay_block,
    render_relay_section,
)
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
    render_terminal_comment,
)
from coding_agent.workflow.effective import _workflow_record
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowConfiguration,
    WorkflowStep,
)

CYCLE_YAML = """\
version: 4
target: {kind: github, repository: OWNER/REPO, base-branch: main, token-env: GITHUB_TOKEN}
models:
  sonnet: {provider: anthropic, model: claude-sonnet-5, endpoint: messages, effort: medium, api-key-env: ANTHROPIC_API_KEY,
           prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2, cache-write: 2.5}, context-window-tokens: 1000000, context-threshold-tokens: 80000, output-cap-tokens: 32000}
workflows:
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review, relay-label: relay:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      blocked: {labels: [ready-for-human], relay: {to: rework, max-rounds: 2}}
      completed: {labels: [reviewed]}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            rejected: {summary: document}
            approved: {summary: document}
        routes: {rejected: {end: blocked}, approved: {end: completed}}
  rework:
    model: sonnet
    input: {type: pull-request, label: agent:rework, relay-label: relay:rework, exclude: [ready-for-human]}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      blocked: {labels: [rework-blocked], relay: review}
      completed: {labels: [reworked]}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            fixed: {summary: document}
            rejected: {summary: document}
        routes: {fixed: {end: completed}, rejected: {end: blocked}}
"""


def _load(
    text: str, tmp_path: Path
) -> tuple[WorkflowConfiguration | None, list[str]]:
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    config, faults = load_config(path)
    return config, [str(fault) for fault in faults]


def test_bounded_pull_request_cycle_validates(tmp_path: Path) -> None:
    """§3/§22: `review -> rework -> review` with one bounded edge validates."""
    config, faults = _load(CYCLE_YAML, tmp_path)

    assert faults == [], faults
    assert config is not None
    review = config.workflows["review"]
    rework = config.workflows["rework"]
    assert review.relays == {"blocked": "rework"}
    assert review.relay_max_rounds == {"blocked": 2}
    assert rework.relays == {"blocked": "review"}
    assert rework.relay_max_rounds == {}


def test_unbounded_pull_request_cycle_is_refused_naming_the_missing_key(
    tmp_path: Path,
) -> None:
    """§3: a cycle with no bounded edge names the cycle and `max-rounds`."""
    text = CYCLE_YAML.replace("relay: {to: rework, max-rounds: 2}", "relay: rework")

    _config, faults = _load(text, tmp_path)

    assert any(
        "review -> rework -> review" in fault and "max-rounds" in fault
        for fault in faults
    ), faults


def test_bounded_cycle_through_an_issue_workflow_stays_refused(
    tmp_path: Path,
) -> None:
    """§3: a bound never legitimises a cycle through an `issue` Workflow."""
    text = CYCLE_YAML.replace("type: pull-request", "type: issue")

    _config, faults = _load(text, tmp_path)

    assert any(
        "review -> rework -> review" in fault and "issue" in fault
        for fault in faults
    ), faults


def test_config_graph_accepts_the_bounded_cycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """§2.9: `agent config graph` renders a file whose Relay graph cycles."""
    from coding_agent.cli import run_config_graph_command

    path = tmp_path / "workflows.yaml"
    path.write_text(CYCLE_YAML, encoding="utf-8")

    assert run_config_graph_command(path) == 0
    out = capsys.readouterr().out
    assert "review" in out and "rework" in out


def test_bounded_self_relay_is_refused(tmp_path: Path) -> None:
    """§3: a bound never legitimises a self-Relay."""
    text = CYCLE_YAML.replace("to: rework", "to: review")

    _config, faults = _load(text, tmp_path)

    assert any(
        "workflows.review.outcomes.blocked.relay" in fault and "itself" in fault
        for fault in faults
    ), faults


@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"2"', "true"])
def test_non_positive_or_non_integer_max_rounds_is_refused(
    tmp_path: Path, value: str
) -> None:
    """§3: `max-rounds` is a positive integer, nothing else."""
    text = CYCLE_YAML.replace("max-rounds: 2", f"max-rounds: {value}")

    _config, faults = _load(text, tmp_path)

    assert any("max-rounds" in fault for fault in faults), faults


def test_unknown_key_in_the_relay_mapping_is_refused(tmp_path: Path) -> None:
    """§3: unknown keys in the `relay` mapping are refused, naming the key."""
    text = CYCLE_YAML.replace(
        "{to: rework, max-rounds: 2}", "{to: rework, max-rounds: 2, bogus: 1}"
    )

    _config, faults = _load(text, tmp_path)

    assert any("bogus" in fault for fault in faults), faults


def test_relay_mapping_without_to_is_refused(tmp_path: Path) -> None:
    """§3: the mapping form must name its receiving Workflow with `to`."""
    text = CYCLE_YAML.replace("{to: rework, max-rounds: 2}", "{max-rounds: 2}")

    _config, faults = _load(text, tmp_path)

    assert any(
        "workflows.review.outcomes.blocked.relay" in fault for fault in faults
    ), faults


def test_bound_is_recorded_in_the_pinned_effective_configuration(
    tmp_path: Path,
) -> None:
    """§2.10/§22: the sender entry and the receiver bounds carry the bound."""
    config, faults = _load(CYCLE_YAML, tmp_path)
    assert faults == [] and config is not None

    sender = _workflow_record(
        config.workflows["review"], config
    )
    receiver = _workflow_record(
        config.workflows["rework"], config
    )

    relays = sender["relays"]
    assert isinstance(relays, dict)
    entry = relays["blocked"]
    assert isinstance(entry, dict)
    assert entry["max_rounds"] == 2
    assert receiver["relay_round_bounds"] == {"review": {"blocked": 2}}
    review_receiver = _workflow_record(
        config.workflows["review"], config
    )
    # The unbounded rework -> review edge records no bound on review.
    assert "relay_round_bounds" not in review_receiver
    rework_relays = receiver["relays"]
    assert isinstance(rework_relays, dict)
    rework_entry = rework_relays["blocked"]
    assert isinstance(rework_entry, dict)
    assert "max_rounds" not in rework_entry


# --- The Relay record carries one counter per bounded edge (§22) -------------

PULL = 101
HEAD = "a" * 40
REVIEW_LABEL = "relay:review"
REWORK_LABEL = "relay:rework"


def _origin() -> OriginAuthorisation:
    return OriginAuthorisation(
        actor="alice",
        actor_id=42,
        actor_type="User",
        actor_at="2026-11-01T00:00:00Z",
    )


def _relay_record(**overrides: object) -> RelayRecord:
    fields: dict[str, object] = {
        "source_attempt": "review#101/1",
        "source_workflow": "review",
        "target_workflow": "rework",
        "issue": None,
        "outcome": "blocked",
        "relay_label": REWORK_LABEL,
        "origin": _origin(),
        "identity_mode": "dedicated",
        "pull_request": PULL,
        "head_sha": HEAD,
        "rounds": (RelayRound("review", "blocked", 1, 2),),
    }
    fields.update(overrides)
    return RelayRecord(**fields)  # type: ignore[arg-type]


def test_record_rounds_round_trip_and_legacy_records_are_unchanged() -> None:
    """§22: counters render as `used/limit`; no counters, no `rounds:` line."""
    record = _relay_record()
    block = render_relay_block(record)
    assert "rounds: review.blocked=1/2" in block
    assert parse_relay_block(block) == record

    legacy = _relay_record(rounds=())
    legacy_block = render_relay_block(legacy)
    assert "rounds:" not in legacy_block
    assert parse_relay_block(legacy_block) == legacy


@pytest.mark.parametrize(
    "rounds_line",
    [
        "rounds: review.blocked=3/2",
        "rounds: review.blocked=0/2",
        "rounds: review.blocked=1/0",
        "rounds: junk",
        "rounds: review.blocked=1/2 review.blocked=1/2",
        "rounds: review.blocked=x/2",
    ],
)
def test_malformed_or_over_limit_counters_read_as_absent(rounds_line: str) -> None:
    """§22: a malformed or over-limit counter authorises nothing."""
    block = render_relay_block(_relay_record(rounds=())).replace(
        "identity_mode: dedicated", f"{rounds_line}\nidentity_mode: dedicated"
    )

    assert parse_relay_block(block) is None


# --- Sender finalisation: counting, exhaustion, labels (§22/§15.3) ----------


def _ceiling() -> AttemptCeiling:
    return AttemptCeiling(
        cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
    )


def _review_workflow() -> Workflow:
    return Workflow(
        id="review",
        model="sonnet",
        input=InputDecl(
            type="pull-request", label="agent:review", relay_label=REVIEW_LABEL
        ),
        ceiling=_ceiling(),
        outcomes={"blocked": ("ready-for-human",), "completed": ("reviewed",)},
        relays={"blocked": "rework"},
        relay_max_rounds={"blocked": 2},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="failed"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"rejected": {}, "approved": {}}),
                max_executions=1,
                routes={
                    "rejected": RouteTarget(end="blocked"),
                    "approved": RouteTarget(end="completed"),
                },
            ),
        },
    )


def _rework_workflow() -> Workflow:
    return Workflow(
        id="rework",
        model="sonnet",
        input=InputDecl(
            type="pull-request",
            label="agent:rework",
            relay_label=REWORK_LABEL,
            exclude=("ready-for-human",),
        ),
        ceiling=_ceiling(),
        outcomes={"blocked": ("rework-blocked",), "completed": ("reworked",)},
        relays={"blocked": "review"},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="failed"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"fixed": {}, "rejected": {}}),
                max_executions=1,
                routes={
                    "fixed": RouteTarget(end="completed"),
                    "rejected": RouteTarget(end="blocked"),
                },
            ),
        },
    )


def _pr(*labels: str) -> TrackedInput:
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
        head_sha=HEAD,
        base_branch="main",
        head_branch="feature-x",
        draft=False,
    )


def _pin(
    attempt: str,
    workflow_id: str,
    *,
    relay_rounds: str | None = None,
    relay_source_attempt: str | None = None,
    resume_source_attempt: str | None = None,
    resume_used: int | None = None,
    resume_limit: int | None = None,
) -> AttemptPin:
    return AttemptPin(
        attempt_id=attempt,
        workflow_id=workflow_id,
        input_type="pull-request",
        input_number=PULL,
        title="Review me",
        body="body",
        fingerprint="f",
        base_revision="c" * 40,
        input_head=HEAD,
        head_branch="feature-x",
        base_branch="main",
        selection_actor="alice",
        selection_actor_id=42,
        selection_actor_type="User",
        selection_actor_at="2026-11-01T00:00:00Z",
        identity_mode="dedicated",
        relay_source_attempt=relay_source_attempt,
        relay_rounds=relay_rounds,
        resume_source_attempt=resume_source_attempt,
        resume_used=resume_used,
        resume_limit=resume_limit,
    )


def _open(ledger: RunLedger, pin: AttemptPin) -> None:
    workflow = _review_workflow() if pin.workflow_id == "review" else _rework_workflow()
    other = _rework_workflow() if pin.workflow_id == "review" else _review_workflow()
    ledger.open_attempt(
        pin.attempt_id,
        effective_configuration=full_effective_configuration(
            workflow, other_workflows=(other,)
        ),
    )
    ledger.record_attempt_pin(pin)


def _finish(
    tracker: FakeStepTracker,
    ledger: RunLedger,
    attempt: str,
    workflow_id: str,
) -> str:
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt,
        target=FinalisationTarget(
            number=PULL,
            input_type="pull-request",
            selection_label=f"agent:{workflow_id}",
        ),
        decision=WorkflowEnded(
            category="blocked",
            reason="ended at end blocked after result rejected of step work",
            ending_step="work",
            step_result="rejected",
            workflow_end="blocked",
        ),
        end_labels_for={},
    )
    bodies = [c.body for c in tracker.comments if "kind=terminal" in c.body]
    return bodies[-1]


def test_always_rejected_series_gets_two_reworks_and_three_reviews(
    tmp_path: Path,
) -> None:
    """§22: max-rounds 2 gives exactly two rework Attempts and three reviews."""
    tracker = FakeStepTracker()
    ledger = RunLedger(tmp_path / "ledger.db")

    # Review 1 (human selection): first take of the bounded edge.
    tracker.inputs[PULL] = _pr("agent:review")
    _open(ledger, _pin("review#101/1", "review"))
    body = _finish(tracker, ledger, "review#101/1", "review")
    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 1, 2),)
    labels = tracker.inputs[PULL].labels
    assert REWORK_LABEL in labels
    assert "ready-for-human" not in labels  # the Relay Label replaces them

    # Rework 1 (unbounded edge back): counters carried unchanged, both labels.
    tracker.inputs[PULL] = _pr(REWORK_LABEL)
    _open(
        ledger,
        _pin(
            "rework#101/1",
            "rework",
            relay_rounds="review.blocked=1/2",
            relay_source_attempt="review#101/1",
        ),
    )
    body = _finish(tracker, ledger, "rework#101/1", "rework")
    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 1, 2),)
    labels = tracker.inputs[PULL].labels
    assert REVIEW_LABEL in labels and "rework-blocked" in labels

    # Review 2: second take, still live, end labels replaced.
    tracker.inputs[PULL] = _pr(REVIEW_LABEL)
    _open(
        ledger,
        _pin(
            "review#101/2",
            "review",
            relay_rounds="review.blocked=1/2",
            relay_source_attempt="rework#101/1",
        ),
    )
    body = _finish(tracker, ledger, "review#101/2", "review")
    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 2, 2),)
    labels = tracker.inputs[PULL].labels
    assert REWORK_LABEL in labels and "ready-for-human" not in labels

    # Rework 2.
    tracker.inputs[PULL] = _pr(REWORK_LABEL)
    _open(
        ledger,
        _pin(
            "rework#101/2",
            "rework",
            relay_rounds="review.blocked=2/2",
            relay_source_attempt="review#101/2",
        ),
    )
    body = _finish(tracker, ledger, "rework#101/2", "rework")
    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 2, 2),)

    # Review 3: exhausted -- no Relay, configured labels, comment says so.
    tracker.inputs[PULL] = _pr(REVIEW_LABEL)
    _open(
        ledger,
        _pin(
            "review#101/3",
            "review",
            relay_rounds="review.blocked=2/2",
            relay_source_attempt="rework#101/2",
        ),
    )
    body = _finish(tracker, ledger, "review#101/3", "review")
    assert parse_relay_block(body) is None
    assert "relay-exhausted" in body
    assert "configured end labels apply" in body
    labels = tracker.inputs[PULL].labels
    assert "ready-for-human" in labels
    assert REWORK_LABEL not in labels

    # A fresh human Selection starts a new series at zero.
    tracker.inputs[PULL] = _pr("agent:review")
    _open(ledger, _pin("review#101/4", "review"))
    body = _finish(tracker, ledger, "review#101/4", "review")
    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 1, 2),)
    ledger.close()


def test_fixed_limit_survives_a_changed_deployed_limit(tmp_path: Path) -> None:
    """§22: the first take fixes the limit; the deployed bound is not re-read."""
    tracker = FakeStepTracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker.inputs[PULL] = _pr("agent:review")
    # Sender pinned max-rounds 5 in its record, but the series fixed 2.
    _open(
        ledger,
        _pin("review#101/2", "review", relay_rounds="review.blocked=1/2"),
    )

    body = _finish(tracker, ledger, "review#101/2", "review")

    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 2, 2),)
    ledger.close()


def test_ci_resume_inside_a_series_leaves_the_round_counters(tmp_path: Path) -> None:
    """§22/§23: a resume-claimed sender counts from its series counters."""
    tracker = FakeStepTracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker.inputs[PULL] = _pr("agent:review")
    _open(
        ledger,
        _pin("review#101/1", "review", relay_rounds="review.blocked=1/2"),
    )
    _open(
        ledger,
        _pin(
            "review#101/2",
            "review",
            resume_source_attempt="review#101/1",
            resume_used=1,
            resume_limit=3,
        ),
    )

    body = _finish(tracker, ledger, "review#101/2", "review")

    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 2, 2),)
    pin = ledger.get_attempt_pin("review#101/2")
    assert pin is not None
    assert (pin.resume_used, pin.resume_limit) == (1, 3)
    ledger.close()


def test_replayed_terminal_write_neither_consumes_nor_grants_a_round(
    tmp_path: Path,
) -> None:
    """§15.3/§22: recovery replays the stored record and labels verbatim."""
    tracker = FakeStepTracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    tracker.inputs[PULL] = _pr("agent:review")
    _open(ledger, _pin("review#101/1", "review"))
    tracker.fail_on = "add_labels"
    with pytest.raises(RuntimeError):
        _finish(tracker, ledger, "review#101/1", "review")
    bodies_before = [c.body for c in tracker.comments if "kind=terminal" in c.body]
    assert len(bodies_before) == 1
    record = parse_relay_block(bodies_before[0])
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 1, 2),)
    assert REWORK_LABEL not in tracker.inputs[PULL].labels

    # Crash after the comment, before the label write; recovery replays
    # the stored record verbatim -- still 1/2, neither consumed nor granted.
    tracker.fail_on = None
    body = _finish(tracker, ledger, "review#101/1", "review")

    assert body == bodies_before[0]
    record = parse_relay_block(body)
    assert record is not None
    assert record.rounds == (RelayRound("review", "blocked", 1, 2),)
    labels = tracker.inputs[PULL].labels
    assert REWORK_LABEL in labels and "ready-for-human" not in labels
    ledger.close()


# --- Receiver intake: the counter is required on the bounded edge (§22) -----

def _post_terminal(
    tracker: FakeStepTracker, attempt: str, record: RelayRecord | None
) -> None:
    body = render_terminal_comment(
        attempt_id=attempt,
        outcome=record.outcome if record is not None else "blocked",
        marker_text=terminal_marker_text(attempt),
        ending_step="work",
        step_result="rejected",
        workflow_end="blocked",
        handoff_section=render_relay_section(record) if record is not None else "",
    )
    tracker.comments.append(
        InputComment(
            comment_id=max((c.comment_id for c in tracker.comments), default=0) + 1,
            body=body,
            author_login=tracker.agent_login,
            author_id=tracker.agent_id,
        )
    )


def _probe_lanes(
    tmp_path: Path, workflow_id: str, *labels: str
) -> tuple[FakeStepTracker, RunLedger, Any, Any]:
    """A tracker holding the pull request, plus the probe lane configs."""
    config, faults = _load(CYCLE_YAML, tmp_path)
    assert faults == [] and config is not None
    tracker = FakeStepTracker()
    tracker.inputs[PULL] = _pr(*labels)
    ledger = RunLedger(tmp_path / "ledger.db")
    claim_config, _pickup, relay, _resume = _build_probe_lane_configs(
        config.workflows[workflow_id],
        config,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
    )
    return tracker, ledger, claim_config, relay


def _listed_lanes(
    tracker: FakeStepTracker, ledger: RunLedger, claim_config: Any, relay: Any
) -> list[tuple[int, str]]:
    enumeration = list_eligible_inputs(
        tracker, tracker, ledger, claim_config, relay=relay
    )
    return [(entry.number, entry.lane) for entry in enumeration.entries]


def test_bounded_edge_record_without_its_counter_authorises_nothing(
    tmp_path: Path,
) -> None:
    """§22: the record taking a bounded edge must carry that edge's counter."""
    tracker, ledger, claim_config, relay = _probe_lanes(
        tmp_path, "rework", REWORK_LABEL
    )
    _post_terminal(tracker, "review#101/1", _relay_record(rounds=()))

    assert _listed_lanes(tracker, ledger, claim_config, relay) == []
    ledger.close()


def test_bounded_edge_record_with_its_counter_is_eligible(tmp_path: Path) -> None:
    """§22: `review.blocked=1/2` in the record authorises the rework Relay."""
    tracker, ledger, claim_config, relay = _probe_lanes(
        tmp_path, "rework", REWORK_LABEL
    )
    _post_terminal(tracker, "review#101/1", _relay_record())

    assert _listed_lanes(tracker, ledger, claim_config, relay) == [(PULL, "relay")]
    ledger.close()


def test_first_unbounded_relay_into_the_cycle_stays_valid(tmp_path: Path) -> None:
    """§22: absence of a not-yet-taken counter means the edge starts at zero."""
    tracker, ledger, claim_config, relay = _probe_lanes(
        tmp_path, "review", REVIEW_LABEL
    )
    _post_terminal(
        tracker,
        "rework#101/1",
        _relay_record(
            source_attempt="rework#101/1",
            source_workflow="rework",
            target_workflow="review",
            relay_label=REVIEW_LABEL,
            rounds=(),
        ),
    )

    assert _listed_lanes(tracker, ledger, claim_config, relay) == [(PULL, "relay")]
    ledger.close()


def test_lost_relay_claim_consumes_no_round(tmp_path: Path) -> None:
    """§22/§6: a lost Claim pins nothing, so no round is consumed."""
    tracker, ledger, claim_config, relay = _probe_lanes(
        tmp_path, "rework", REWORK_LABEL
    )
    _post_terminal(tracker, "review#101/1", _relay_record())

    def supersede(_number: int) -> None:
        _post_terminal(tracker, "review#101/9", None)

    tracker.on_assign = supersede
    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        relay=relay,
        merge_base_resolver=lambda head, tip: "m" * 40,
    )

    assert claimed is None
    assert not ledger.has_unfinished_attempt()
    assert ledger.get_attempt_pin("rework#101/1") is None
    ledger.close()


def test_relay_claim_pins_the_counters(tmp_path: Path) -> None:
    """§22/§6: a confirmed Relay Claim pins the record's counters."""
    tracker, ledger, claim_config, relay = _probe_lanes(
        tmp_path, "rework", REWORK_LABEL
    )
    _post_terminal(tracker, "review#101/1", _relay_record())

    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        claim_config,
        relay=relay,
        merge_base_resolver=lambda head, tip: "m" * 40,
    )

    assert isinstance(claimed, ConfirmedClaim)
    pin = ledger.get_attempt_pin(claimed.attempt_id)
    assert pin is not None
    assert pin.relay_source_attempt == "review#101/1"
    assert pin.relay_rounds == "review.blocked=1/2"
    ledger.close()
