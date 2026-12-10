"""Probe preserves Relay and CI Resume declarations in queue eligibility (#840).

Contract: the Probe answers the same QueueList the running Worker would
answer from the same volume and tracker. The Relay guard vouches the Relay
through the receiver's pinned ``relay_sources`` and the CI Resume guard
vouches the offer through the pinned ``ci_resume`` policy: a Probe that
pins an empty Effective Configuration reports ``relay-undeclared`` and no
Resume offer, so its queue reads empty while a running Worker claims.

Seams: ``workflow.configuration.load_workflow_configuration`` (YAML in),
``operator.probe._build_probe_lane_configs`` (declarations out),
``inputs.queue.list_eligible_inputs`` over the ``FakeStepTracker`` double
(the Worker's own guards), and ``operator.probe.load_probe_context`` with
the network boundary (identity, tracker factory) stubbed.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from support.fake_step_tracker import FakeStepTracker
from support.markers import terminal_marker_text
from support.workflow_config import load_config

from coding_agent.inputs.claim import ClaimConfig
from coding_agent.inputs.port import (
    CiActionsJob,
    InputComment,
    LabeledEvent,
    TrackedInput,
)
from coding_agent.inputs.queue import list_eligible_inputs
from coding_agent.inputs.relay import RelayConfig, relay_exclusion_reason
from coding_agent.ledger.store import RunLedger
from coding_agent.operator import probe as probe_module
from coding_agent.runtime.ci_resume import (
    CiResumeRecord,
    ResumeOriginAuthorisation,
    render_ci_resume_section,
)
from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    render_relay_section,
)
from coding_agent.runtime.step_finalisation import render_terminal_comment
from coding_agent.workflow.effective import effective_relay_declared

RELAY_LABEL = "relay:implement"
SELECTION_LABEL = "ready-for-agent"
NEEDS_TRIAGE = "needs-triage"
TRIAGE_ATTEMPT = "triage#9/1"
ISSUE = 9
HEAD = "a" * 40
OTHER_HEAD = "b" * 40

PR_RELAY_LABEL = "relay:merge"
PR_LABEL = "agent:merge"
PR_HEAD = "c" * 40
PR_NUMBER = 101

RESUME_LABEL = "resume:review"
REVIEW_LABEL = "agent:review"
REVIEW_HEAD = "d" * 40
REVIEW_NUMBER = 11

MODEL_DECL = (
    "  sonnet: {provider: anthropic, model: claude-sonnet-5, endpoint: messages,"
    " effort: medium, api-key-env: ANTHROPIC_API_KEY,"
    " prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2,"
    " cache-write: 2.5}, context-window-tokens: 1000000,"
    " context-threshold-tokens: 80000, output-cap-tokens: 32000}"
)
LIMITS = (
    "    limits: {cost-usd: 6, effective-tokens: 1500000,"
    " tool-calls: 300, wall-clock-minutes: 30}"
)
DEFAULTS = (
    "    defaults:\n"
    "      max-executions: 1\n"
    "      routes: {error: {end: failed}, limit-exceeded: {end: failed}}"
)
WORK_STEP = (
    "    steps:\n"
    "      work:\n"
    "        agent:\n"
    "          tools: [workspace-read]\n"
    "          results:\n"
    "            done: {summary: document}\n"
    "        routes: {done: {end: completed}}"
)


def _relay_issue_yaml(token_env: str = "GITHUB_TOKEN") -> str:
    """Two issue Workflows: ``triage`` relays ``completed`` to ``implement``."""
    return (
        "version: 4\n"
        f"target: {{kind: github, repository: OWNER/REPO, base-branch: main, token-env: {token_env}}}\n"
        "models:\n"
        f"{MODEL_DECL}\n"
        "workflows:\n"
        "  triage:\n"
        "    model: sonnet\n"
        f"    input: {{type: issue, label: {NEEDS_TRIAGE}}}\n"
        f"{LIMITS}\n"
        "    outcomes:\n"
        "      completed: {labels: [triaged], relay: implement}\n"
        "    start: work\n"
        f"{DEFAULTS}\n"
        f"{WORK_STEP}\n"
        "  implement:\n"
        "    model: sonnet\n"
        f"    input: {{type: issue, label: {SELECTION_LABEL}, relay-label: {RELAY_LABEL}}}\n"
        f"{LIMITS}\n"
        "    outcomes:\n"
        "      completed: {labels: [agent-done]}\n"
        "    start: work\n"
        f"{DEFAULTS}\n"
        f"{WORK_STEP}\n"
    )


def _pr_relay_yaml(token_env: str = "GITHUB_TOKEN") -> str:
    """An issue Workflow relays ``completed`` to a pull-request Workflow."""
    return (
        "version: 4\n"
        f"target: {{kind: github, repository: OWNER/REPO, base-branch: main, token-env: {token_env}}}\n"
        "models:\n"
        f"{MODEL_DECL}\n"
        "workflows:\n"
        "  implement:\n"
        "    model: sonnet\n"
        "    input: {type: issue, label: ready-for-agent}\n"
        f"{LIMITS}\n"
        "    outcomes:\n"
        "      completed: {labels: [agent-pr-open], relay: merge}\n"
        "    start: work\n"
        f"{DEFAULTS}\n"
        "    steps:\n"
        "      work:\n"
        "        agent:\n"
        "          tools: [workspace-read]\n"
        "          results:\n"
        "            done: {summary: document}\n"
        "        routes: {done: open-pr}\n"
        "      open-pr:\n"
        "        operation: open-pull-request\n"
        "        with: {body: work.done.summary}\n"
        "        routes: {opened: {end: completed}, already-open: {end: completed}, unavailable-revision: {end: failed}}\n"
        "  merge:\n"
        "    model: sonnet\n"
        f"    input: {{type: pull-request, label: {PR_LABEL}, relay-label: {PR_RELAY_LABEL}, ci-status: [red, none]}}\n"
        f"{LIMITS}\n"
        "    start: work\n"
        f"{DEFAULTS}\n"
        "    steps:\n"
        "      work:\n"
        "        operation: read-ci-status\n"
        "        routes: {red: {end: completed}, green: {end: completed}, pending: {end: unfinished}, none: {end: completed}}\n"
    )


def _resume_yaml(token_env: str = "GITHUB_TOKEN") -> str:
    """A pull-request Workflow with a CI Resume enablement."""
    return (
        "version: 4\n"
        f"target: {{kind: github, repository: OWNER/REPO, base-branch: main, token-env: {token_env}}}\n"
        "models:\n"
        f"{MODEL_DECL}\n"
        "workflows:\n"
        "  review:\n"
        "    model: sonnet\n"
        f"    input: {{type: pull-request, label: {REVIEW_LABEL}}}\n"
        f"{LIMITS}\n"
        "    outcomes: {unfinished: {labels: [ready-for-human]}, completed: {labels: []}, failed: {labels: [ready-for-human]}}\n"
        f"    ci-resume: {{max-resumes: 2, label: {RESUME_LABEL}, entry: ci}}\n"
        "    start: ci\n"
        f"{DEFAULTS}\n"
        "    steps:\n"
        "      ci:\n"
        "        operation: read-ci-status\n"
        "        routes: {red: {end: failed}, green: {end: completed}, pending: {end: unfinished}, none: {end: unfinished}}\n"
    )


def _load(yaml_text: str, tmp_path: Path) -> Any:
    path = tmp_path / "workflows.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    config, faults = load_config(path)
    assert faults == []
    assert config is not None
    return config


def _origin() -> OriginAuthorisation:
    return OriginAuthorisation(
        actor="alice",
        actor_id=42,
        actor_type="User",
        actor_at="2026-11-01T00:00:00Z",
    )


def _relay_record(**overrides: object) -> RelayRecord:
    fields: dict[str, object] = {
        "source_attempt": TRIAGE_ATTEMPT,
        "source_workflow": "triage",
        "target_workflow": "implement",
        "issue": ISSUE,
        "outcome": "completed",
        "relay_label": RELAY_LABEL,
        "origin": _origin(),
        "identity_mode": "dedicated",
    }
    fields.update(overrides)
    return RelayRecord(**fields)  # type: ignore[arg-type]


def _post_issue_relay(
    tracker: FakeStepTracker, number: int, record: RelayRecord
) -> InputComment:
    body = render_terminal_comment(
        attempt_id="triage#9/1",
        outcome="completed",
        marker_text=terminal_marker_text("triage#9/1"),
        ending_step="work",
        step_result="done",
        workflow_end="completed",
        handoff_section=render_relay_section(record),
    )
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _issue(number: int, *labels: str) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=f"Add a greeting {number}",
        body="a body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
    )


def _human_event(number: int, label: str) -> LabeledEvent:
    return LabeledEvent(
        label=label,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-11-02T00:00:00Z",
    )


def _probe_lane_configs(config: Any, workflow_id: str, tracker: FakeStepTracker) -> Any:
    from coding_agent.operator.probe import _build_probe_lane_configs

    selected = config.workflows[workflow_id]
    return _build_probe_lane_configs(
        selected,
        config,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
    )


# --- Relay declarations come from the validated configuration ----------------


def test_probe_derives_relay_sources_from_validated_configuration(
    tmp_path: Path,
) -> None:
    """The Probe's Relay lane vouches the configured source and outcome."""
    config = _load(_relay_issue_yaml(), tmp_path)
    tracker = FakeStepTracker()

    _claim, _pickup, relay, _resume = _probe_lane_configs(
        config, "implement", tracker
    )

    assert relay is not None
    assert relay.effective_configuration["workflow"]["relay_sources"] == {
        "triage": ["completed"]
    }


def test_probe_lists_declared_issue_relay_and_skips_undeclared(
    tmp_path: Path,
) -> None:
    """A trusted declared Relay lists; unknown sources and outcomes do not."""
    config = _load(_relay_issue_yaml(), tmp_path)
    tracker = FakeStepTracker()
    tracker.inputs[ISSUE] = _issue(ISSUE, RELAY_LABEL)
    _post_issue_relay(tracker, ISSUE, _relay_record())
    tracker.inputs[12] = _issue(12, SELECTION_LABEL)
    tracker.labeled_events[(12, SELECTION_LABEL)] = _human_event(12, SELECTION_LABEL)

    claim_config, _pickup, relay, _resume = _probe_lane_configs(
        config, "implement", tracker
    )
    assert relay is not None
    ledger = RunLedger(tmp_path / "ledger.db")
    enumeration = list_eligible_inputs(
        tracker, tracker, ledger, claim_config, relay=relay
    )

    assert [(entry.number, entry.kind, entry.lane) for entry in enumeration.entries] == [
        (ISSUE, "issue", "relay"),
        (12, "issue", "selection"),
    ]
    # A Relay record is live only as the newest terminal comment, so each
    # undeclared record gets its own tracker: neither lists.
    for number, record in (
        (10, _relay_record(issue=10, source_workflow="stranger")),
        (11, _relay_record(issue=11, outcome="other-outcome")),
    ):
        other = FakeStepTracker()
        other.inputs[number] = _issue(number, RELAY_LABEL)
        _post_issue_relay(other, number, record)
        other_enum = list_eligible_inputs(
            other, other, ledger, claim_config, relay=relay
        )
        assert [entry.number for entry in other_enum.entries] == []
        assert relay_exclusion_reason(
            other.inputs[number],
            record=record,
            declared=effective_relay_declared(
                relay.effective_configuration,
                record.source_workflow,
                record.outcome,
            ),
            relay_label=RELAY_LABEL,
            blocker_open=False,
            claim_in_force=False,
        ) == "relay-undeclared"


def test_probe_lists_eligible_pull_request_relay(tmp_path: Path) -> None:
    """A trusted declared pull-request Relay lists once its CI settles."""
    config = _load(_pr_relay_yaml(), tmp_path)
    tracker = FakeStepTracker()
    tracker.ci_jobs = [
        CiActionsJob(
            job_id=1,
            run_id=10,
            workflow_name="check",
            job_name="lint",
            status="completed",
            conclusion="failure",
            head_sha=PR_HEAD,
            details_url="https://example.test/lint",
        )
    ]
    tracker.inputs[PR_NUMBER] = TrackedInput(
        number=PR_NUMBER,
        input_type="pull-request",
        title="Implement",
        body="body",
        is_open=True,
        labels=(PR_RELAY_LABEL,),
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=PR_HEAD,
        base_branch="main",
        head_branch="implement",
    )
    record = RelayRecord(
        source_attempt="implement#7/1",
        source_workflow="implement",
        target_workflow="merge",
        issue=7,
        outcome="completed",
        relay_label=PR_RELAY_LABEL,
        pull_request=PR_NUMBER,
        origin=_origin(),
        identity_mode="dedicated",
    )
    body = render_terminal_comment(
        attempt_id="implement#7/1",
        outcome="completed",
        marker_text=terminal_marker_text("implement#7/1"),
        ending_step="open-pr",
        step_result="opened",
        workflow_end="completed",
        handoff_section=render_relay_section(record),
    )
    tracker.comments.append(
        InputComment(
            comment_id=tracker._next_comment_id,
            body=body,
            author_login=tracker.agent_login,
            author_id=tracker.agent_id,
        )
    )
    tracker._next_comment_id += 1

    claim_config, _pickup, relay, _resume = _probe_lane_configs(
        config, "merge", tracker
    )
    assert relay is not None
    assert relay.effective_configuration["workflow"]["relay_sources"] == {
        "implement": ["completed"]
    }
    ledger = RunLedger(tmp_path / "ledger.db")
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        claim_config,
        relay=relay,
    )

    assert [(entry.number, entry.kind, entry.lane) for entry in enumeration.entries] == [
        (PR_NUMBER, "pull_request", "relay")
    ]


# --- CI Resume policy comes from the validated configuration ------------------


def _resume_origin() -> ResumeOriginAuthorisation:
    return ResumeOriginAuthorisation(
        actor="alice",
        actor_id=42,
        actor_type="User",
        actor_at="2026-11-01T00:00:00Z",
    )


def _resume_record(number: int, head_sha: str) -> CiResumeRecord:
    return CiResumeRecord(
        source_attempt=f"review#{number}/1",
        workflow="review",
        pull_request=number,
        head_sha=head_sha,
        resume_label=RESUME_LABEL,
        origin=_resume_origin(),
        used=0,
        limit=2,
        identity_mode="dedicated",
    )


def _post_resume(
    tracker: FakeStepTracker, number: int, head_sha: str
) -> InputComment:
    body = render_terminal_comment(
        attempt_id=f"review#{number}/1",
        outcome="unfinished",
        marker_text=terminal_marker_text(f"review#{number}/1"),
        ending_step="ci",
        step_result="pending",
        workflow_end="unfinished",
        handoff_section=render_ci_resume_section(_resume_record(number, head_sha)),
    )
    comment = InputComment(
        comment_id=tracker._next_comment_id,
        body=body,
        author_login=tracker.agent_login,
        author_id=tracker.agent_id,
    )
    tracker._next_comment_id += 1
    tracker.comments.append(comment)
    return comment


def _review_pr(number: int, head_sha: str, *labels: str) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="pull-request",
        title="Fix the bug",
        body="a body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at="2026-11-02T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=head_sha,
        head_branch="fix-branch",
        base_branch="main",
    )


def test_probe_returns_settled_resume_and_skips_pending_and_mismatched(
    tmp_path: Path,
) -> None:
    """Settled CI lists in the resume lane; pending and moved heads do not."""
    config = _load(_resume_yaml(), tmp_path)
    tracker = FakeStepTracker()
    tracker.base_tip = "c" * 40
    tracker.inputs[REVIEW_NUMBER] = _review_pr(REVIEW_NUMBER, REVIEW_HEAD, RESUME_LABEL)
    tracker.ci_jobs = [
        CiActionsJob(
            job_id=1,
            run_id=11,
            workflow_name="ci",
            job_name="test",
            status="completed",
            conclusion="success",
            head_sha=REVIEW_HEAD,
            details_url="https://example.test/run/11",
        ),
        CiActionsJob(
            job_id=2,
            run_id=12,
            workflow_name="ci",
            job_name="test",
            status="in_progress",
            conclusion=None,
            head_sha="e" * 40,
            details_url="https://example.test/run/12",
        ),
    ]
    _post_resume(tracker, REVIEW_NUMBER, REVIEW_HEAD)
    tracker.inputs[12] = _review_pr(12, "e" * 40, RESUME_LABEL)
    _post_resume(tracker, 12, "e" * 40)
    tracker.inputs[13] = _review_pr(13, OTHER_HEAD, RESUME_LABEL)
    _post_resume(tracker, 13, REVIEW_HEAD)
    tracker.inputs[14] = _review_pr(14, REVIEW_HEAD, REVIEW_LABEL)
    tracker.labeled_events[(14, REVIEW_LABEL)] = _human_event(14, REVIEW_LABEL)

    claim_config, _pickup, _relay, resume = _probe_lane_configs(
        config, "review", tracker
    )
    assert resume is not None
    assert resume.effective_configuration["workflow"]["ci_resume"] == {
        "label": RESUME_LABEL,
        "max_resumes": 2,
        "entry": "ci",
    }
    ledger = RunLedger(tmp_path / "ledger.db")
    enumeration = list_eligible_inputs(
        tracker,
        tracker,
        ledger,
        claim_config,
        resume=resume,
    )

    assert [(entry.number, entry.kind, entry.lane) for entry in enumeration.entries] == [
        (REVIEW_NUMBER, "pull_request", "resume"),
        (14, "pull_request", "selection"),
    ]


# --- The Probe and the running Worker agree -----------------------------------


def test_probe_queue_agrees_with_worker_queue_for_relay_and_resume(
    tmp_path: Path,
) -> None:
    """Probe lane configs answer what the Worker's pinned record answers."""
    config = _load(_relay_issue_yaml(), tmp_path)
    tracker = FakeStepTracker()
    tracker.inputs[ISSUE] = _issue(ISSUE, RELAY_LABEL)
    _post_issue_relay(tracker, ISSUE, _relay_record())
    tracker.inputs[12] = _issue(12, SELECTION_LABEL)
    tracker.labeled_events[(12, SELECTION_LABEL)] = _human_event(12, SELECTION_LABEL)

    probe_claim, _probe_pickup, probe_relay, _probe_resume = _probe_lane_configs(
        config, "implement", tracker
    )
    assert probe_relay is not None
    worker_effective: Mapping[str, object] = {
        "workflow": {
            "id": "implement",
            "input": {"relay_label": RELAY_LABEL},
            "relay_sources": {"triage": ["completed"]},
        }
    }
    worker_claim = ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=SELECTION_LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
    )
    worker_relay = RelayConfig(
        workflow_id="implement",
        relay_label=RELAY_LABEL,
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
        base_branch="main",
        effective_configuration=worker_effective,
    )

    ledger = RunLedger(tmp_path / "ledger.db")
    worker_enum = list_eligible_inputs(
        tracker, tracker, ledger, worker_claim, relay=worker_relay
    )
    probe_enum = list_eligible_inputs(
        tracker, tracker, ledger, probe_claim, relay=probe_relay
    )

    assert [(e.number, e.kind, e.lane) for e in probe_enum.entries] == [
        (entry.number, entry.kind, entry.lane) for entry in worker_enum.entries
    ] == [(ISSUE, "issue", "relay"), (12, "issue", "selection")]


def test_probe_context_through_real_loading_serves_relay_with_missing_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``load_probe_context`` keeps declarations and reads a never-started volume."""
    token_env = "PROBE_DECLARATION_TOKEN"
    config_path = tmp_path / "workflows.yaml"
    config_path.write_text(_relay_issue_yaml(token_env), encoding="utf-8")
    monkeypatch.setenv(token_env, "probe-token")
    tracker = FakeStepTracker()
    tracker.inputs[ISSUE] = _issue(ISSUE, RELAY_LABEL)
    _post_issue_relay(tracker, ISSUE, _relay_record())
    monkeypatch.setattr(
        probe_module,
        "_resolve_probe_identity",
        lambda token, **_kwargs: SimpleNamespace(
            login=tracker.agent_login, account_id=tracker.agent_id
        ),
    )
    monkeypatch.setattr(
        probe_module, "_tracker_factory_for", lambda **_kwargs: lambda: tracker
    )
    state_dir = tmp_path / "state"
    ledger_path = state_dir / "ledger.db"

    context = probe_module.load_probe_context(
        [
            "agent",
            "run",
            "--config",
            str(config_path),
            "--workflow",
            "implement",
            "--state-dir",
            str(state_dir),
        ]
    )

    assert context.relay is not None
    assert context.relay.effective_configuration["workflow"]["relay_sources"] == {
        "triage": ["completed"]
    }
    answer = probe_module.enumerate_probe_queue(context, limit=100)
    assert "queue" in answer
    assert [
        (item["number"], item["kind"], item["lane"]) for item in answer["queue"]["items"]
    ] == [(ISSUE, "issue", "relay")]
    assert answer["queue"]["count"]["value"] == 1
    assert answer["queue"]["complete"] is True
    assert not ledger_path.exists()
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
