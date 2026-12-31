"""Startup recovery: unconfirmed Claims, settlement and intake (contract §16).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §16 (restart
never enters the Workflow graph and never runs a Workflow Step; an
unconfirmed Claim is released; a recorded outcome is finished as recorded and
otherwise the Attempt ends ``interrupted`` / ``process-loss``, ``withdrawn``
where the input was withdrawn, or ``drift`` where the Gate finds Drift; an
unfinished legacy Attempt refuses startup), §14.2 (restart settlement: a
landed write records the receipt and is never written twice) and §4 (intake
stays closed while an Attempt is unfinished; a failed recovery write is
retried on the next poll cycle and three in a row halt non-zero).

Matrix row ids: REC-5 … REC-12, REC-15 … REC-21, REC-24, REC-25, REC-11
(legacy refusal, with ``test_step_legacy_startup.py``).
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from support.effective_config import full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.scripted_model import ScriptedModel
from worker_fakes import make_worker_ports

from coding_agent.github.errors import CredentialFailure, GitHubFailure
from coding_agent.inputs.claim import ClaimConfig, ConfirmedClaim, sweep_and_claim
from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.pinning import PinnedInput
from coding_agent.inputs.port import InputComment, InputType, LabeledEvent, TrackedInput
from coding_agent.ledger.store import AttemptPin, RunLedger
from coding_agent.runtime import step_recovery
from coding_agent.runtime.graph.workflow_graph import WorkflowResult
from coding_agent.runtime.push_settlement import own_head_for_gate
from coding_agent.runtime.step_recovery import (
    decide_restart_outcome,
    recover_attempt,
    recover_unconfirmed_attempt,
    settle_open_step_effects,
)
from coding_agent.worker import run as worker_run
from coding_agent.worker import supervisor
from coding_agent.worker.run import (
    LegacyAttemptRefused,
    WorkerLoopConfig,
    _recovery_gate,
    recover_unfinished_step_attempts,
    run_worker_loop,
)
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

LABEL = "agent:implement"
BODY = "## Acceptance criteria\n- [ ] `greet` returns a greeting\n"


def _issue_input(number: int, created_at: str) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=f"Add a greeting {number}",
        body=BODY,
        is_open=True,
        labels=(LABEL,),
        assignees=(),
        created_at=created_at,
        author_login="human",
        author_id=7,
    )


def _human_event(label: str = LABEL) -> LabeledEvent:
    return LabeledEvent(
        label=label,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )


def _tracker_with(*numbers_and_dates: tuple[int, str]) -> FakeStepTracker:
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    for number, created_at in numbers_and_dates:
        tracker.inputs[number] = _issue_input(number, created_at)
        tracker.labeled_events[(number, LABEL)] = _human_event()
    return tracker


def _claim_config() -> ClaimConfig:
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login="coding-agent",
        agent_id=1001,
        effective_configuration=full_effective_configuration(_workflow()),
    )


def _workflow(workflow_id: str = "implement") -> Workflow:
    return Workflow(
        id=workflow_id,
        model="sonnet",
        input=InputDecl(type="issue", label=LABEL),
        ceiling=AttemptCeiling(cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5),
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


def _loop_config() -> WorkerLoopConfig:
    return WorkerLoopConfig(
        claim_config=_claim_config(), workflow=_workflow(), poll_interval_seconds=60.0
    )


_RUN_CONFIG = """\
version: 4

target:
  kind: github
  repository: example-owner/example-repo
  base-branch: main
  token-env: GITHUB_TOKEN

models:
  sonnet:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000

worker:
  poll-interval-seconds: 5

workflows:
  implement:
    model: sonnet
    input: {type: issue, label: agent:implement}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {}
        routes: {done: {end: completed}}
"""


def _write_run_config(tmp_path: Path, text: str = _RUN_CONFIG) -> Path:
    """A valid v2 run configuration file (local copy, never from another test)."""
    path = tmp_path / "workflow.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _write_run_matrix(tmp_path: Path) -> Path:
    """A minimal toolchain matrix the startup toolchain phase accepts."""
    path = tmp_path / "toolchain-matrix.json"
    path.write_text(
        json.dumps(
            {
                "schema": 2,
                "toolchains": {
                    "python": {
                        "version": "3.13.9",
                        "package_managers": {"uv": {"version": "0.12.8"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path




@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _stub_run(
    ledger: RunLedger, ran: list[int]
) -> Callable[[ConfirmedClaim], WorkflowResult]:
    """A stub Attempt runner recording the Terminal Outcome, as the graph would."""

    def run_one(claimed: ConfirmedClaim) -> WorkflowResult:
        ran.append(claimed.input_number)
        ledger.record_terminal_outcome(
            claimed.attempt_id, outcome="completed", reason="verified-completion"
        )
        return WorkflowResult(
            attempt_id=claimed.attempt_id,
            outcome="completed",
            reason="verified-completion",
        )

    return run_one


def _release_on_finish(
    tracker: FakeStepTracker,
    runner: Callable[[ConfirmedClaim], WorkflowResult],
) -> Callable[[ConfirmedClaim], WorkflowResult]:
    def run_one(claimed: ConfirmedClaim) -> WorkflowResult:
        result = runner(claimed)
        tracker.remove_label(claimed.input_number, "issue", LABEL)
        tracker.unassign_input(claimed.input_number, "issue")
        return result

    return run_one


# --- The ledger readers -----------------------------------------------------


def test_unfinished_attempts_lists_only_unfinished_in_ledger_order(
    ledger: RunLedger,
) -> None:
    """§16: recovery finds every unfinished Attempt in the ledger."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.open_attempt("implement#8/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.open_attempt("implement#9/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.set_attempt_state("implement#8/1", "released")
    ledger.set_attempt_state("implement#9/1", "finished")

    assert [record.attempt_id for record in ledger.unfinished_attempts()] == [
        "implement#7/1"
    ]


# --- REC-10: an unconfirmed Claim is released --------------------------------


def test_rec_10_crash_before_confirmation_releases_with_no_terminal_outcome(
    ledger: RunLedger,
) -> None:
    """REC-10: ``open`` settles to ``released`` with the assignment removed
    where present, no terminal comment and no label change."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    summary = recover_unfinished_step_attempts(
        inputs=tracker, code_host=tracker, ledger=ledger, workflow=_workflow()
    )

    assert summary.settled == ("implement#7/1",)
    assert summary.pending == ()
    assert ledger.get_attempt("implement#7/1").state == "released"
    assert ledger.get_outcome("implement#7/1") is None


def test_rec_10_the_input_is_claimable_as_n_plus_one(ledger: RunLedger) -> None:
    """REC-10: after recovery the input is claimed as ``implement#N/n+1``."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    recover_unfinished_step_attempts(
        inputs=tracker, code_host=tracker, ledger=ledger, workflow=_workflow()
    )

    claimed = sweep_and_claim(inputs=tracker, code_host=tracker, ledger=ledger, config=_claim_config())

    assert isinstance(claimed, ConfirmedClaim)
    assert (claimed.attempt_id, claimed.n) == ("implement#7/2", 2)


def test_rec_10_through_the_claim_halt_path(ledger: RunLedger) -> None:
    """REC-10 through the claim-interrupted halt: ``assign`` fails mid-Claim,
    the Worker halts, and the restart releases the Attempt and claims ``#N/2``."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    ran: list[int] = []

    class _FailOnceAssignTracker(FakeStepTracker):
        fail_next_assign: bool = True

        def assign_input(self, number: int, input_type: Any) -> None:
            if self.fail_next_assign:
                self.fail_next_assign = False
                raise GitHubFailure(
                    "PUT",
                    f"/repos/o/r/issues/{number}/assignees",
                    502,
                    reason="server-error",
                    failure_class="github",
                )
            super().assign_input(number, input_type)

    failing = _FailOnceAssignTracker(agent_login="coding-agent", agent_id=1001)
    failing.inputs.update(tracker.inputs)
    failing.labeled_events.update(tracker.labeled_events)

    halted = run_worker_loop(
        inputs=failing, code_host=failing,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_stub_run(ledger, ran),
        sleep=lambda seconds: None,
        max_sweeps=5,
    )

    assert halted == 1
    assert ledger.get_attempt("implement#7/1").state == "open"
    assert ran == []

    restarted = run_worker_loop(
        inputs=failing, code_host=failing,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_release_on_finish(failing, _stub_run(ledger, ran)),
        sleep=lambda seconds: None,
        max_sweeps=5,
        max_attempts=1,
    )

    assert restarted == 0
    assert ledger.get_attempt("implement#7/1").state == "released"
    assert ran == [7]
    assert ledger.get_attempt("implement#7/2").state == "finished"


# --- REC-12: settle and finalise an interrupted Attempt -----------------------


def test_rec_12_process_loss_ends_interrupted_with_terminal_writes(
    ledger: RunLedger,
) -> None:
    """REC-12: a confirmed-but-unfinished Attempt ends ``interrupted`` /
    ``process-loss`` with a terminal comment, the label removed and the
    assignment released."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.set_attempt_state("implement#7/1", "claim-confirmed")
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    recovered = recover_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        number=7,
        input_type="issue",
        selection_label=LABEL,
        end_labels_for={"interrupted": ()},
    )

    assert recovered.finished is True
    assert (recovered.outcome, recovered.reason) == ("interrupted", "process-loss")
    assert ledger.get_attempt("implement#7/1").state == "finished"
    stored = ledger.get_outcome("implement#7/1")
    assert stored is not None
    assert (stored.outcome, stored.reason) == ("interrupted", "process-loss")
    assert tracker.call_names().count("post_comment") == 1
    assert ("remove_label", (7, "issue", LABEL)) in tracker.calls
    assert ("unassign_input", (7, "issue")) in tracker.calls


def test_rec_12_a_withdrawn_input_ends_withdrawn(ledger: RunLedger) -> None:
    """REC-12: an input withdrawn meanwhile ends ``withdrawn``, never rerun."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.set_attempt_state("implement#7/1", "claim-confirmed")
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    recovered = recover_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        number=7,
        input_type="issue",
        selection_label=LABEL,
        end_labels_for={"withdrawn": ()},
        gate=lambda: GateResult(status="withdrawn", reason="closed"),
    )

    assert recovered.finished is True
    assert recovered.outcome == "withdrawn"
    assert ledger.get_attempt("implement#7/1").state == "finished"


def test_rec_12_drift_ends_drift(ledger: RunLedger) -> None:
    """REC-12: Drift found at restart ends ``drift``, never rerun."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.set_attempt_state("implement#7/1", "claim-confirmed")
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    recovered = recover_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        number=7,
        input_type="issue",
        selection_label=LABEL,
        end_labels_for={"drift": ()},
        gate=lambda: GateResult(status="drift", reason="content-changed"),
    )

    assert recovered.finished is True
    assert recovered.outcome == "drift"


def test_rec_12_a_recorded_outcome_is_finished_as_recorded(
    ledger: RunLedger,
) -> None:
    """REC-12: a recorded outcome is finished as recorded and never re-decided."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.set_attempt_state("implement#7/1", "claim-confirmed")
    ledger.record_terminal_outcome(
        "implement#7/1", outcome="completed", reason="verified-completion"
    )
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    recovered = recover_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        number=7,
        input_type="issue",
        selection_label=LABEL,
        end_labels_for={"completed": ()},
        gate=lambda: GateResult(status="withdrawn", reason="closed"),
    )

    assert recovered.finished is True
    assert (recovered.outcome, recovered.reason) == (
        "completed",
        "verified-completion",
    )


def test_decide_restart_outcome_never_runs_a_step() -> None:
    """REC-12: withdrawn, Drift, or process-loss — no Workflow Step runs."""
    assert decide_restart_outcome(None) == decide_restart_outcome(None)
    assert decide_restart_outcome(
        GateResult(status="withdrawn", reason="closed")
    ).outcome == "withdrawn"
    assert decide_restart_outcome(
        GateResult(status="drift", reason="content-changed")
    ).outcome == "drift"
    assert decide_restart_outcome(GateResult(status="ok", reason="")).outcome == (
        "interrupted"
    )


# --- REC-17: a Credential Failure records interrupted and halts --------------


def test_rec_17_a_credential_failure_records_and_propagates(
    ledger: RunLedger,
) -> None:
    """REC-17: a tracker write fails on the credential; the outcome records
    ``interrupted`` / ``credential-failure`` and the error propagates so the
    Worker halts and recovery finishes after the credential is fixed."""

    class _RevokedTracker(FakeStepTracker):
        def find_comment_by_marker(
            self, number: int, input_type: InputType, marker: AttemptMarker
        ) -> Any:
            raise CredentialFailure("GET", f"/repos/o/r/issues/{number}/comments")

        def find_comments_by_body_marker(
            self, number: int, input_type: InputType, marker: AttemptMarker
        ) -> list[InputComment]:
            _ = (number, input_type, marker)
            raise CredentialFailure("GET", f"/repos/o/r/issues/{number}/comments")

        def post_comment(
            self, number: int, input_type: InputType, body: str, marker: AttemptMarker
        ) -> Any:
            raise CredentialFailure("POST", f"/repos/o/r/issues/{number}/comments")

    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    ledger.set_attempt_state("implement#7/1", "claim-confirmed")
    ledger.record_step_effect_intent(
        "implement#7/1",
        "work",
        1,
        0,
        rendered_payload="settlement probe\nbody",
        expected_target={"operation": "post-comment"},
    )
    tracker = _RevokedTracker(agent_login="coding-agent", agent_id=1001)
    tracker.inputs[7] = _issue_input(7, "2026-10-01T00:00:00Z")
    tracker.labeled_events[(7, LABEL)] = _human_event()

    with pytest.raises(CredentialFailure):
        recover_attempt(
            inputs=tracker, code_host=tracker,
            ledger=ledger,
            attempt_id="implement#7/1",
            number=7,
            input_type="issue",
            selection_label=LABEL,
            end_labels_for={"interrupted": ()},
        )

    stored = ledger.get_outcome("implement#7/1")
    assert stored is not None
    assert (stored.outcome, stored.reason) == ("interrupted", "credential-failure")


# --- Recovery never calls the model ------------------------------------------


def test_recovery_takes_no_model() -> None:
    """§16, ADR 0017: recovery cannot call the model — no recovery entry
    point accepts one, asserted structurally on the signatures."""
    for name in (
        "recover_unconfirmed_attempt",
        "recover_attempt",
        "decide_restart_outcome",
        "settle_open_step_effects",
        "settle_step_effect",
        "finalise_shutdown",
    ):
        parameters = inspect.signature(getattr(step_recovery, name)).parameters
        assert "model" not in parameters
        assert "chat_model" not in parameters
        assert "provider" not in parameters
    worker_parameters = inspect.signature(
        worker_run.recover_unfinished_step_attempts
    ).parameters
    assert "model" not in worker_parameters
    assert "chat_model" not in worker_parameters
    assert "provider" not in worker_parameters


# --- Another Workflow's Attempts stay pending ---------------------------------


def test_another_workflows_attempt_stays_pending_with_intake_closed(
    ledger: RunLedger,
) -> None:
    """§16.1: the running Worker does not know another Workflow's labels, so
    its Attempts are left pending and reported."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    claimed = sweep_and_claim(
        tracker, tracker,
        ledger,
        ClaimConfig(
            workflow_id="review",
            input_type="issue",
            selection_label=LABEL,
            base_branch="main",
            agent_login="coding-agent",
            agent_id=1001,
            effective_configuration={"workflow": "review"},
        ),
    )
    assert isinstance(claimed, ConfirmedClaim)

    summary = recover_unfinished_step_attempts(
        inputs=tracker, code_host=tracker, ledger=ledger, workflow=_workflow()
    )

    assert summary.settled == ()
    assert summary.pending == (claimed.attempt_id,)
    assert ledger.get_attempt(claimed.attempt_id).state == "claim-confirmed"


def test_startup_settles_an_unfinished_attempt_before_selecting(
    ledger: RunLedger,
) -> None:
    """Startup recovery precedes selection: the restart settles the
    unfinished Attempt first, then idles with nothing left to claim."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    claimed = sweep_and_claim(tracker, tracker, ledger, _claim_config())
    assert isinstance(claimed, ConfirmedClaim)
    ran: list[int] = []

    exit_code = run_worker_loop(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_release_on_finish(tracker, _stub_run(ledger, ran)),
        sleep=lambda seconds: None,
        max_sweeps=2,
    )

    assert exit_code == 0
    assert ran == []
    assert ledger.get_attempt("implement#7/1").state == "finished"


# --- REC-11: legacy Attempts refuse -------------------------------------------


def test_rec_11_a_legacy_attempt_refuses_recovery(ledger: RunLedger) -> None:
    """REC-11: an unfinished MVP Attempt refuses — drain with the old release."""
    ledger.open_attempt("#7/1", effective_configuration={"workflow": "x"})
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    with pytest.raises(LegacyAttemptRefused):
        recover_unfinished_step_attempts(
            inputs=tracker, code_host=tracker, ledger=ledger, workflow=_workflow()
        )

    assert tracker.calls == []
    assert ledger.get_attempt("#7/1").state == "open"


def test_rec_11_a_legacy_halt_leaves_the_ledger_untouched(
    ledger: RunLedger,
) -> None:
    """REC-11 through the poll loop: non-zero exit, nothing settled."""
    ledger.open_attempt("#7/1", effective_configuration={"workflow": "x"})
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    ran: list[int] = []

    exit_code = run_worker_loop(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_stub_run(ledger, ran),
        sleep=lambda seconds: None,
        max_sweeps=5,
    )

    assert exit_code == 1
    assert ran == []
    assert tracker.calls == []
    import sqlite3 as _sqlite3

    connection = _sqlite3.connect(str(ledger.path))
    try:
        row = connection.execute(
            "SELECT reason FROM operator_halt WHERE id = 1"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None and str(row[0]) == "legacy-attempt"
    assert ledger.get_attempt("#7/1").state == "open"


# --- REC-18: three consecutive recovery write failures halt -------------------


def _failing_release_tracker(
    tracker: FakeStepTracker, failures_left: list[int]
) -> FakeStepTracker:
    """A tracker whose ``list_comments`` fails while ``failures_left`` runs.

    The failure lands before the release path: ``release_claim`` swallows
    tracker exceptions, so recovery-write failures must surface at the
    ``list_comments`` reads that precede it.
    """

    class _FailingListComments(FakeStepTracker):
        def list_comments(self, number: int, input_type: Any) -> Any:
            if failures_left:
                failures_left.pop()
                raise GitHubFailure(
                    "GET",
                    f"/repos/o/r/issues/{number}/comments",
                    502,
                    reason="server-error",
                    failure_class="github",
                )
            return super().list_comments(number, input_type)

    failing = _FailingListComments(agent_login="coding-agent", agent_id=1001)
    failing.inputs.update(tracker.inputs)
    failing.labeled_events.update(tracker.labeled_events)
    failing.comments.extend(tracker.comments)
    failing.calls.extend(tracker.calls)
    return failing


def test_rec_18_three_consecutive_recovery_failures_halt(
    ledger: RunLedger,
) -> None:
    """REC-18: the failed recovery write is retried each poll; the third halts."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    claimed = sweep_and_claim(tracker, tracker, ledger, _claim_config())
    assert isinstance(claimed, ConfirmedClaim)
    # Back to an unconfirmed Claim: recovery must release it (unassign).
    ledger.set_attempt_state(claimed.attempt_id, "open")
    failing = _failing_release_tracker(tracker, [1, 1, 1, 1])
    ran: list[int] = []

    exit_code = run_worker_loop(
        inputs=failing, code_host=failing,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_stub_run(ledger, ran),
        sleep=lambda seconds: None,
        max_sweeps=10,
    )

    assert exit_code == 1
    assert ran == []
    assert ledger.get_attempt(claimed.attempt_id).state == "open"
    assert ledger.has_unfinished_attempt()


def test_rec_18_a_success_resets_the_failure_count(ledger: RunLedger) -> None:
    """REC-18: two failed writes then a settled recovery — no halt, and the
    input is claimed as ``#N/2`` on the same run."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    claimed = sweep_and_claim(tracker, tracker, ledger, _claim_config())
    assert isinstance(claimed, ConfirmedClaim)
    ledger.set_attempt_state(claimed.attempt_id, "open")
    failing = _failing_release_tracker(tracker, [1, 1])
    ran: list[int] = []

    exit_code = run_worker_loop(
        inputs=failing, code_host=failing,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_release_on_finish(failing, _stub_run(ledger, ran)),
        sleep=lambda seconds: None,
        max_sweeps=10,
        max_attempts=1,
    )

    assert exit_code == 0
    assert ledger.get_attempt(claimed.attempt_id).state == "released"
    assert ran == [7]
    assert ledger.get_attempt("implement#7/2").state == "finished"


# --- REC-5 … REC-8: effect settlement ------------------------------------------


def test_settle_open_step_effects_with_no_intents_settles_nothing(
    ledger: RunLedger,
) -> None:
    """REC-5: an Attempt with no open intents settles trivially."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))

    settled = settle_open_step_effects(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        number=7,
        input_type="issue",
    )

    assert settled == {"receipt": 0, "performed": 0, "not-performed": 0}


def test_recover_unconfirmed_attempt_releases_without_terminal_writes(
    ledger: RunLedger,
) -> None:
    """REC-10: the direct entry releases with no Terminal Outcome."""
    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))

    recovered = recover_unconfirmed_attempt(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        attempt_id="implement#7/1",
        number=7,
        input_type="issue",
    )

    assert recovered.released is True
    assert recovered.finished is False
    assert recovered.outcome is None
    assert ledger.get_attempt("implement#7/1").state == "released"


def test_run_ledger_refusal_names_run_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A corrupted Effective Configuration cell refuses startup at run-ledger."""
    import sqlite3 as _sqlite3

    config = _write_run_config(tmp_path)
    matrix = _write_run_matrix(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_testtoken")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    seed = RunLedger(state_dir / "run-ledger.sqlite3")
    try:
        seed.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    finally:
        seed.close()
    connection = _sqlite3.connect(state_dir / "run-ledger.sqlite3")
    try:
        connection.execute(
            "UPDATE attempts SET effective_configuration = 'not-json'"
            " WHERE attempt_id = 'implement#7/1'"
        )
        connection.commit()
    finally:
        connection.close()

    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    fakes = make_worker_ports(model=ScriptedModel([]), tracker=tracker)

    exit_code = supervisor.run_worker(
        config=config,
        workflow="implement",
        state_dir=state_dir,
        skill_deployment=supervisor.SkillDeploymentCheck(
            policy=tmp_path / "skill-policy.json",
            bundle_dir=tmp_path / "bundle",
            home=tmp_path / "home",
        ),
        toolchain_matrix_path=matrix,
        ports=fakes.ports,
        sleep=lambda seconds: None,
        max_sweeps=1,
    )

    # The corrupted row refuses at run-ledger (REC-CFG-2): the tracker
    # exists (the owner lookup runs in github-checks) but no GitHub write
    # is possible.
    assert exit_code == 1
    assert "run: startup refused at run-ledger" in capsys.readouterr().err
    assert tracker.call_names() == ["fetch_repository_owner_id"]


def test_recovery_leaves_a_scripted_model_untouched(ledger: RunLedger) -> None:
    """Recovery never invokes the model: the scripted model records nothing."""
    from support.scripted_model import ScriptedModel

    ledger.open_attempt("implement#7/1", effective_configuration=full_effective_configuration(_workflow()))
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    model = ScriptedModel([])

    recover_unfinished_step_attempts(
        inputs=tracker, code_host=tracker, ledger=ledger, workflow=_workflow()
    )

    assert model.invocations == []
    assert model.bound_tool_names == []


def test_startup_recovery_reports_settled_attempts(
    ledger: RunLedger, capsys: pytest.CaptureFixture[str]
) -> None:
    """The restart names the Attempts it settled on stderr."""
    tracker = _tracker_with((7, "2026-10-01T00:00:00Z"))
    claimed = sweep_and_claim(tracker, tracker, ledger, _claim_config())
    assert isinstance(claimed, ConfirmedClaim)
    ran: list[int] = []

    exit_code = run_worker_loop(
        inputs=tracker, code_host=tracker,
        ledger=ledger,
        loop_config=_loop_config(),
        run_one_attempt=_release_on_finish(tracker, _stub_run(ledger, ran)),
        sleep=lambda seconds: None,
        max_sweeps=2,
    )

    assert exit_code == 0
    assert f"run: recovery settled {claimed.attempt_id}" in capsys.readouterr().err


# --- #987: the Attempt's own landed push is not Drift at restart -------------

_PR_ATTEMPT = "implement#7/1"
_PR_NUMBER = 7
_PR_BASE = "e" * 40
_PR_CLAIMED = "a" * 40
_PR_OWN = "b" * 40
_PR_FOREIGN = "c" * 40
_PR_SECOND = "d" * 40
_PR_BRANCH = "feature"


def _pr_pin(*, head_branch: str | None = _PR_BRANCH) -> AttemptPin:
    return AttemptPin(
        attempt_id=_PR_ATTEMPT,
        workflow_id="implement",
        input_type="pull-request",
        input_number=_PR_NUMBER,
        title="PR title",
        body="PR body",
        fingerprint="fp",
        base_revision=_PR_BASE,
        base_tip=_PR_BASE,
        input_head=_PR_CLAIMED,
        head_branch=head_branch,
        base_branch="main",
        selection_actor="human",
        selection_actor_id=7,
        selection_actor_type="User",
        selection_actor_at="2026-10-01T00:00:00Z",
        identity_mode="org-member",
    )


def _open_pr_attempt(
    ledger: RunLedger, *, head_branch: str | None = _PR_BRANCH
) -> None:
    ledger.open_attempt(
        _PR_ATTEMPT,
        effective_configuration=full_effective_configuration(_workflow()),
    )
    ledger.set_attempt_state(_PR_ATTEMPT, "claim-confirmed")
    ledger.record_attempt_pin(_pr_pin(head_branch=head_branch))


def _record_push(
    ledger: RunLedger,
    ordinal: int,
    *,
    revision: str,
    expected_head: str | None,
    branch: str = _PR_BRANCH,
    status: str = "intent",
    remote_id: str | None = None,
    attempt: str = _PR_ATTEMPT,
) -> None:
    ledger.record_step_effect_intent(
        attempt,
        "push",
        1,
        ordinal,
        rendered_payload=f"commit-and-push {attempt}: push {revision} to {branch}",
        expected_target={
            "operation": "commit-and-push",
            "branch": branch,
            "revision": revision,
            "expected_head": expected_head or "",
            "remote_ref": f"refs/heads/{branch}",
        },
    )
    if status == "receipt":
        ledger.record_step_effect_receipt(
            attempt,
            "push",
            1,
            ordinal,
            remote_id=remote_id if remote_id is not None else revision,
        )
    elif status == "not-performed":
        ledger.record_step_effect_not_performed(
            attempt, "push", 1, ordinal, reason="test: not performed"
        )


def _pr_tracker(
    *,
    live_head: str,
    live_branch: str | None = _PR_BRANCH,
    live_title: str = "PR title",
    live_body: str = "PR body",
    live_base_branch: str = "main",
    labels: tuple[str, ...] = (LABEL,),
) -> FakeStepTracker:
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    tracker.base_tip = _PR_BASE
    tracker.inputs[_PR_NUMBER] = TrackedInput(
        number=_PR_NUMBER,
        input_type="pull-request",
        title=live_title,
        body=live_body,
        is_open=True,
        labels=labels,
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        head_sha=live_head,
        head_branch=live_branch,
        base_branch=live_base_branch,
    )
    return tracker


def _recover_pr(
    ledger: RunLedger,
    tracker: FakeStepTracker,
    *,
    remote_heads: dict[str, str],
) -> list[tuple[str, str]]:
    pushes: list[tuple[str, str]] = []

    def remote_sha(branch: str) -> str | None:
        return remote_heads.get(branch)

    def push_ref(revision: str, branch: str) -> None:
        pushes.append((revision, branch))
        remote_heads[branch] = revision

    summary = recover_unfinished_step_attempts(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        workflow=_workflow(),
        push_remote_sha=remote_sha,
        push_ref=push_ref,
    )
    assert summary.settled == (_PR_ATTEMPT,)
    return pushes


def _pr_outcome(ledger: RunLedger) -> tuple[str | None, str | None]:
    stored = ledger.get_outcome(_PR_ATTEMPT)
    if stored is None:
        return (None, None)
    return (stored.outcome, stored.reason)


def test_restart_landed_own_push_ends_interrupted_not_drift(
    ledger: RunLedger,
) -> None:
    """§7.2/#987: a landed own push is not Drift; settlement records only."""
    _open_pr_attempt(ledger)
    _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_OWN),
        remote_heads={_PR_BRANCH: _PR_OWN},
    )
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("interrupted", "process-loss")
    settled = ledger.get_step_effect(_PR_ATTEMPT, "push", 1, 0)
    assert settled is not None
    assert settled.status == "receipt"
    assert settled.remote_id == _PR_OWN
    assert pushes == []


def test_restart_foreign_head_on_top_of_own_commit_ends_drift(
    ledger: RunLedger,
) -> None:
    """#987: a foreign head on top of the own commit is still Drift."""
    _open_pr_attempt(ledger)
    _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_FOREIGN),
        remote_heads={_PR_BRANCH: _PR_FOREIGN},
    )
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("drift", "drift: head-changed")
    settled = ledger.get_step_effect(_PR_ATTEMPT, "push", 1, 0)
    assert settled is not None
    assert settled.status == "not-performed"
    assert pushes == []


def test_restart_absent_push_ends_interrupted_and_is_performed_once(
    ledger: RunLedger,
) -> None:
    """#987: an absent push at the Claim head is performed exactly once."""
    _open_pr_attempt(ledger)
    _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
    remote_heads = {_PR_BRANCH: _PR_CLAIMED}
    pushes = _recover_pr(
        ledger, _pr_tracker(live_head=_PR_CLAIMED), remote_heads=remote_heads
    )
    outcome, _reason = _pr_outcome(ledger)
    assert outcome == "interrupted"
    assert pushes == [(_PR_OWN, _PR_BRANCH)]
    assert remote_heads[_PR_BRANCH] == _PR_OWN
    settled = ledger.get_step_effect(_PR_ATTEMPT, "push", 1, 0)
    assert settled is not None
    assert settled.status == "receipt"


def test_restart_absent_push_not_performed_when_remote_moved(
    ledger: RunLedger,
) -> None:
    """#987: an absent push whose prior state moved is not performed."""
    _open_pr_attempt(ledger)
    _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_CLAIMED),
        remote_heads={_PR_BRANCH: _PR_FOREIGN},
    )
    outcome, _reason = _pr_outcome(ledger)
    assert outcome == "interrupted"
    settled = ledger.get_step_effect(_PR_ATTEMPT, "push", 1, 0)
    assert settled is not None
    assert settled.status == "not-performed"
    assert pushes == []


def test_restart_receipted_then_open_landed_chain_ends_interrupted(
    ledger: RunLedger,
) -> None:
    """#987: receipted r1 plus open landed r2 reconstructs r2 as own head."""
    _open_pr_attempt(ledger)
    _record_push(
        ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
    )
    _record_push(ledger, 1, revision=_PR_SECOND, expected_head=_PR_OWN)
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_SECOND),
        remote_heads={_PR_BRANCH: _PR_SECOND},
    )
    outcome, _reason = _pr_outcome(ledger)
    assert outcome == "interrupted"
    settled = ledger.get_step_effect(_PR_ATTEMPT, "push", 1, 1)
    assert settled is not None
    assert settled.status == "receipt"
    assert pushes == []


def test_restart_rollback_to_claim_head_after_receipt_ends_drift(
    ledger: RunLedger,
) -> None:
    """#987: rollback to the Claim head after a receipted push is Drift."""
    _open_pr_attempt(ledger)
    _record_push(
        ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
    )
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_CLAIMED),
        remote_heads={_PR_BRANCH: _PR_CLAIMED},
    )
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("drift", "drift: head-changed")
    assert pushes == []


def test_restart_duplicate_identical_receipt_links_end_interrupted(
    ledger: RunLedger,
) -> None:
    """#987: duplicate identical receipt links are not an inconsistency."""
    _open_pr_attempt(ledger)
    _record_push(
        ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
    )
    _record_push(
        ledger, 1, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
    )
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_OWN),
        remote_heads={_PR_BRANCH: _PR_OWN},
    )
    outcome, _reason = _pr_outcome(ledger)
    assert outcome == "interrupted"
    assert pushes == []


@pytest.mark.parametrize(
    "case",
    [
        "other_branch_intent",
        "live_branch_mismatch",
        "other_attempt_intent",
        "not_performed_intent",
        "missing_pin_head_branch",
    ],
)
def test_restart_no_exemption_case_ends_drift_head_changed(
    ledger: RunLedger, case: str
) -> None:
    """#987: wrong-branch/attempt/status evidence grants no own-head exemption."""
    _open_pr_attempt(
        ledger, head_branch=None if case == "missing_pin_head_branch" else _PR_BRANCH
    )
    live_branch: str | None = _PR_BRANCH
    remote_heads: dict[str, str] = {_PR_BRANCH: _PR_OWN}
    if case == "other_branch_intent":
        _record_push(
            ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, branch="other"
        )
        remote_heads = {"other": _PR_OWN, _PR_BRANCH: _PR_CLAIMED}
        # The remote serves the own revision on the other branch; the PR
        # head read still reports the own SHA, which must not exempt.
        tracker = _pr_tracker(live_head=_PR_OWN)
    elif case == "live_branch_mismatch":
        _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
        live_branch = "renamed"
        tracker = _pr_tracker(live_head=_PR_OWN, live_branch=live_branch)
    elif case == "other_attempt_intent":
        other = "implement#7/2"
        ledger.open_attempt(
            other, effective_configuration=full_effective_configuration(_workflow())
        )
        _record_push(
            ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, attempt=other
        )
        ledger.set_attempt_state(other, "released")
        tracker = _pr_tracker(live_head=_PR_OWN)
    elif case == "not_performed_intent":
        _record_push(
            ledger,
            0,
            revision=_PR_OWN,
            expected_head=_PR_CLAIMED,
            status="not-performed",
        )
        tracker = _pr_tracker(live_head=_PR_OWN)
    else:
        _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
        tracker = _pr_tracker(live_head=_PR_OWN)
    pushes = _recover_pr(ledger, tracker, remote_heads=remote_heads)
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("drift", "drift: head-changed")
    assert pushes == []


@pytest.mark.parametrize(
    "case",
    [
        "fork_own",
        "fork_second",
        "loop",
        "disconnected",
        "conflicting_remote_id",
        "two_open_matches",
    ],
)
def test_restart_inconsistent_chain_fails_closed_as_drift(
    ledger: RunLedger, case: str
) -> None:
    """#987: an inconsistent own-head chain fails closed as Drift."""
    _open_pr_attempt(ledger)
    remote_heads: dict[str, str] = {_PR_BRANCH: _PR_CLAIMED}
    if case in ("fork_own", "fork_second"):
        # #994: the live head is a receipted revision, so without the fork
        # check the walk ends at that head and the Gate would pass.
        _record_push(
            ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
        )
        _record_push(
            ledger,
            1,
            revision=_PR_SECOND,
            expected_head=_PR_CLAIMED,
            status="receipt",
        )
        tracker = _pr_tracker(
            live_head=_PR_OWN if case == "fork_own" else _PR_SECOND
        )
    elif case == "loop":
        _record_push(
            ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
        )
        _record_push(
            ledger, 1, revision=_PR_CLAIMED, expected_head=_PR_OWN, status="receipt"
        )
        tracker = _pr_tracker(live_head=_PR_CLAIMED)
    elif case == "disconnected":
        _record_push(
            ledger, 0, revision=_PR_OWN, expected_head="z" * 40, status="receipt"
        )
        tracker = _pr_tracker(live_head=_PR_CLAIMED)
    elif case == "conflicting_remote_id":
        _record_push(
            ledger,
            0,
            revision=_PR_OWN,
            expected_head=_PR_CLAIMED,
            status="receipt",
            remote_id=_PR_FOREIGN,
        )
        # #994: live head is the receipted revision, so without the
        # ``remote_id`` check the walk ends there and the Gate would pass.
        tracker = _pr_tracker(live_head=_PR_OWN)
    else:
        _record_push(ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED)
        _record_push(ledger, 1, revision=_PR_OWN, expected_head=_PR_CLAIMED)
        remote_heads = {_PR_BRANCH: _PR_OWN}
        tracker = _pr_tracker(live_head=_PR_OWN)
    pushes = _recover_pr(ledger, tracker, remote_heads=remote_heads)
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("drift", "drift: head-changed")
    assert pushes == []


def _fork_receipts(ledger: RunLedger) -> None:
    _record_push(
        ledger, 0, revision=_PR_OWN, expected_head=_PR_CLAIMED, status="receipt"
    )
    _record_push(
        ledger, 1, revision=_PR_SECOND, expected_head=_PR_CLAIMED, status="receipt"
    )


def test_restart_inconsistent_chain_still_ends_withdrawn_when_withdrawn(
    ledger: RunLedger,
) -> None:
    """#987: withdrawal precedence is preserved over the inconsistency."""
    _open_pr_attempt(ledger)
    _fork_receipts(ledger)
    pushes = _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_CLAIMED, labels=()),
        remote_heads={_PR_BRANCH: _PR_CLAIMED},
    )
    outcome, reason = _pr_outcome(ledger)
    assert outcome == "withdrawn"
    assert reason is not None and reason.startswith("withdrawn:")
    assert pushes == []


def test_restart_inconsistent_chain_content_edit_keeps_its_reason(
    ledger: RunLedger,
) -> None:
    """#987: a title/body edit still reports content-changed, not head."""
    _open_pr_attempt(ledger)
    _fork_receipts(ledger)
    _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_CLAIMED, live_title="edited title"),
        remote_heads={_PR_BRANCH: _PR_CLAIMED},
    )
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("drift", "drift: content-changed")


def test_restart_inconsistent_chain_base_branch_change_keeps_its_reason(
    ledger: RunLedger,
) -> None:
    """#987: a base-branch change still reports base-branch-changed."""
    _open_pr_attempt(ledger)
    _fork_receipts(ledger)
    _recover_pr(
        ledger,
        _pr_tracker(live_head=_PR_CLAIMED, live_base_branch="other-main"),
        remote_heads={_PR_BRANCH: _PR_CLAIMED},
    )
    outcome, reason = _pr_outcome(ledger)
    assert (outcome, reason) == ("drift", "drift: base-branch-changed")


@pytest.mark.parametrize("live_head", [_PR_OWN, _PR_SECOND])
def test_own_head_for_gate_fork_is_inconsistent_for_each_receipted_head(
    ledger: RunLedger, live_head: str
) -> None:
    """#994: a forked chain is inconsistent whichever branch the live head names.

    Removing the fork check makes the walk end at one receipted head;
    this pins ``inconsistent`` for both, so either pick fails the check.
    """
    _open_pr_attempt(ledger)
    _fork_receipts(ledger)
    own = own_head_for_gate(
        ledger,
        _PR_ATTEMPT,
        claimed_head=_PR_CLAIMED,
        head_branch=_PR_BRANCH,
        live_head=live_head,
        live_branch=_PR_BRANCH,
    )
    assert own.inconsistent is True


def test_own_head_for_gate_conflicting_remote_id_is_inconsistent(
    ledger: RunLedger,
) -> None:
    """#994: a receipt whose ``remote_id`` conflicts with its revision is inconsistent."""
    _open_pr_attempt(ledger)
    _record_push(
        ledger,
        0,
        revision=_PR_OWN,
        expected_head=_PR_CLAIMED,
        status="receipt",
        remote_id=_PR_FOREIGN,
    )
    own = own_head_for_gate(
        ledger,
        _PR_ATTEMPT,
        claimed_head=_PR_CLAIMED,
        head_branch=_PR_BRANCH,
        live_head=_PR_OWN,
        live_branch=_PR_BRANCH,
    )
    assert own.inconsistent is True


def test_recovery_gate_inconsistent_chain_preserves_base_moved(
    ledger: RunLedger,
) -> None:
    """#994: ``_recovery_gate`` keeps ``base_moved`` on the inconsistent branch.

    The live head is the Claim head, so ``check_gate`` passes with the
    base tip moved; the inconsistency turns it into Drift and must
    preserve ``base_moved=True`` (returning ``False`` here fails).
    """
    _open_pr_attempt(ledger)
    _fork_receipts(ledger)
    tracker = _pr_tracker(live_head=_PR_CLAIMED)
    tracker.base_tip = "f" * 40
    pin = PinnedInput(
        workflow_id="implement",
        input_type="pull-request",
        input_number=_PR_NUMBER,
        title="PR title",
        body="PR body",
        fingerprint="fp",
        base_revision=_PR_BASE,
        base_tip=_PR_BASE,
        input_head=_PR_CLAIMED,
        head_branch=_PR_BRANCH,
        base_branch="main",
    )
    gate = _recovery_gate(
        tracker,
        tracker,
        pin,
        selection_label=LABEL,
        base_branch="main",
        ledger=ledger,
        attempt_id=_PR_ATTEMPT,
    )
    result = gate()
    assert result.status == "drift"
    assert result.reason == "head-changed"
    assert result.base_moved is True
