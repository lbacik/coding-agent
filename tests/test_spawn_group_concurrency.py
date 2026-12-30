"""Spawn groups run concurrently up to ``max-parallel-subagents`` (#964).

Contract: §9.8 (Concurrency: up to that many members of one group run at
once, the rest queue FIFO and are never refused, results return in call
order, other tools are barriers), §11.4/§11.5 (admission holds and tool-call
charging under concurrency), §12 (stop: queued members never start), §13.2
(ledger/transcript integrity), ADR 0020, ADR 0024.

Every concurrency proof here is ledger event order driven by latches in the
scripted model — never wall-clock timing. The routing model answers each
member from its own script (keyed by the instructions marker in its opening
message), so member assignment is deterministic under any interleaving.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.exceptions import ModelError
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import BaseTool
from support.agent_step_deps import make_agent_step_deps, make_pin

from coding_agent.ledger.records import BudgetSnapshot
from coding_agent.ledger.store import RunLedger
from coding_agent.provider.observed_identity import PinViolation
from coding_agent.provider.price_table import TokenPrices
from coding_agent.provider.tracing import AttemptTraceRecorder, trace_span
from coding_agent.runtime.ceilings import (
    OriginCell,
    UsageTotals,
    origin_cell_from_readable,
)
from coding_agent.runtime.graph.agent_model_request import _flush_snapshot
from coding_agent.runtime.graph.agent_step import (
    REPORT_TOOL_NAME,
    SPAWN_TOOL_NAME,
    ShutdownRequested,
    StepAttemptFacts,
    run_agent_step,
)
from coding_agent.runtime.graph.subagent import (
    SUBAGENT_ENDED_KIND,
    SUBAGENT_QUEUED_KIND,
    SUBAGENT_STARTED_KIND,
)
from coding_agent.runtime.step_limits import (
    AdmissionHold,
    AttemptBudgets,
    LimitFact,
    build_budgets,
)
from coding_agent.runtime.transcript import TRANSCRIPT_FILE_NAME
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

ATTEMPT_ID = "implement#7/1"
Behavior = Callable[[], AIMessage]


def _prices() -> TokenPrices:
    """One dollar a megatoken in, two out; reads a tenth, writes at par."""
    return TokenPrices(input=1.0, output=2.0, cache_read=0.1, cache_write=1.0)


def _ceiling() -> AttemptCeiling:
    return AttemptCeiling(
        cost_usd=100000.0,
        effective_tokens=100000.0,
        tool_calls=10000.0,
        wall_clock_minutes=600.0,
    )


def _agent_step(
    step_id: str = "process",
    *,
    limits: dict[str, float] | None = None,
) -> WorkflowStep:
    return WorkflowStep(
        id=step_id,
        agent=Agent(
            tools=("workspace-read", "subagents"),
            results={"done": {}},
        ),
        max_executions=1,
        limits=dict(limits or {}),
        routes={
            "done": RouteTarget(end="completed"),
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
    )


def _workflow(step: WorkflowStep, *, ceiling: AttemptCeiling | None = None) -> Workflow:
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:test"),
        ceiling=ceiling or _ceiling(),
        start=step.id,
        steps={step.id: step},
    )


def _facts() -> StepAttemptFacts:
    return StepAttemptFacts(
        attempt_id=ATTEMPT_ID,
        workflow_id="implement",
        input_type="issue",
        input_number=7,
        title="Fix the crash",
        body="The worker crashes on startup.",
        base_revision="abc123",
        current_revision="abc123",
    )


def _budgets(step: WorkflowStep, *, ceiling: AttemptCeiling | None = None) -> AttemptBudgets:
    return build_budgets(
        _workflow(step, ceiling=ceiling),
        prices=_prices(),
        output_cap=0,
        attempt_id=ATTEMPT_ID,
    )


def _usage(input_tokens: int, output_tokens: int) -> dict[str, object]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def _ai(
    calls: list[dict[str, object]] | None = None,
    *,
    usage: dict[str, object] | None = None,
    model: str = "test-model",
) -> AIMessage:
    if usage is not None:
        return AIMessage(
            content="",
            tool_calls=list(calls or []),
            usage_metadata=usage,
            response_metadata={"model": model},
        )
    return AIMessage(
        content="",
        tool_calls=list(calls or []),
        response_metadata={"model": model},
    )


def _call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _spawn_call(description: str, instructions: str, call_id: str) -> dict[str, object]:
    return _call(
        SPAWN_TOOL_NAME,
        {"description": description, "instructions": instructions},
        call_id,
    )


def _report_ai(result: str, payload: dict[str, object]) -> AIMessage:
    return _ai(
        [
            _call(
                REPORT_TOOL_NAME,
                {"result": result, "payload_json": json.dumps(payload)},
                "report-1",
            )
        ],
        usage=_usage(10, 5),
    )


def _report_subagent(report: str, call_id: str = "sub-1") -> list[dict[str, object]]:
    return [_call("report_subagent", {"report": report}, call_id)]


def _respond(message: AIMessage) -> Behavior:
    return lambda: message


def _latch(
    message: AIMessage,
    *,
    sets: threading.Event | None = None,
    waits: threading.Event | None = None,
) -> Behavior:
    def _run() -> AIMessage:
        if sets is not None:
            sets.set()
        assert waits is None or waits.wait(timeout=15)
        return message

    return _run


def _after_ended(ledger: RunLedger, call_id: str, message: AIMessage) -> Behavior:
    """Wait until ``call_id``'s ended event is durable in the Run Ledger."""

    def _run() -> AIMessage:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if any(
                record.kind == SUBAGENT_ENDED_KIND
                and record.payload.get("call_id") == call_id
                for record in ledger.records(ATTEMPT_ID)
            ):
                return message
            time.sleep(0.005)
        raise AssertionError(f"{call_id} never ended")

    return _run


class RoutingModel:
    """One script per conversation, keyed by the member's instructions marker.

    The main conversation carries no marker; each Sub-agent's opening message
    carries its marker verbatim, so invokes route deterministically no matter
    how the pool interleaves member threads.
    """

    def __init__(
        self,
        main: list[Behavior],
        members: dict[str, list[Behavior]],
    ) -> None:
        self._scripts: dict[str, list[Behavior]] = {
            "main": list(main),
            **{key: list(behaviors) for key, behaviors in members.items()},
        }
        self._markers = list(members)
        self._lock = threading.Lock()
        self.invocations: list[tuple[str, tuple[BaseMessage, ...]]] = []

    def bind_tools(
        self, tools: Sequence[BaseTool], tool_choice: str | None = None
    ) -> RoutingModel:
        _ = (tools, tool_choice)
        return self

    def invoke(self, input: LanguageModelInput, **kwargs: object) -> BaseMessage:
        _ = kwargs
        assert isinstance(input, Sequence)
        messages = cast(tuple[BaseMessage, ...], tuple(input))
        text = "\n".join(str(message.content) for message in messages)
        key = next((marker for marker in self._markers if marker in text), "main")
        with self._lock:
            behavior = self._scripts[key].pop(0)
            self.invocations.append((key, messages))
        return behavior()

    def main_tool_results(self) -> list[tuple[str, str]]:
        """The (tool_call_id, content) pairs of the last main invocation."""
        main_invocations = [msgs for key, msgs in self.invocations if key == "main"]
        results = [
            (str(message.tool_call_id), str(message.content))
            for message in main_invocations[-1]
            if isinstance(message, ToolMessage)
        ]
        return results


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    root.mkdir()
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    return root


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _open_attempt(ledger: RunLedger) -> None:
    try:
        ledger.open_attempt(ATTEMPT_ID, effective_configuration={})
    except sqlite3.IntegrityError:
        pass


def _run_step(
    step: WorkflowStep,
    model: RoutingModel,
    workspace: Path,
    tmp_path: Path,
    ledger: RunLedger,
    budgets: AttemptBudgets,
    *,
    max_parallel: int = 2,
    is_stopped: Callable[[], bool] | None = None,
) -> Any:
    _open_attempt(ledger)
    deps = make_agent_step_deps(
        model=model,
        workspace=workspace,
        tmp_path=tmp_path,
        attempt=_facts(),
        ledger=ledger,
        budgets=budgets,
        prices=_prices(),
        pin=make_pin(),
        max_parallel_subagents=max_parallel,
        is_stopped=is_stopped,
    )
    return run_agent_step(_workflow(step).steps[step.id], 1, deps, {})


def _index(ledger: RunLedger, kind: str, call_id: str) -> int:
    for position, record in enumerate(ledger.records(ATTEMPT_ID)):
        if record.kind == kind and record.payload.get("call_id") == call_id:
            return position
    raise AssertionError(f"no {kind} for {call_id}")


def _payload(ledger: RunLedger, kind: str, call_id: str) -> dict[str, object]:
    for record in ledger.records(ATTEMPT_ID):
        if record.kind == kind and record.payload.get("call_id") == call_id:
            return record.payload
    raise AssertionError(f"no {kind} for {call_id}")


def _ended_cells(ledger: RunLedger) -> dict[str, OriginCell]:
    cells: dict[str, OriginCell] = {}
    for record in ledger.records(ATTEMPT_ID):
        if record.kind == SUBAGENT_ENDED_KIND:
            cells[str(record.payload["call_id"])] = origin_cell_from_readable(
                record.payload["usage"]
            )
    return cells


def _assert_cells_sum_to_origin(ledger: RunLedger, budgets: AttemptBudgets) -> None:
    total = OriginCell()
    for cell in _ended_cells(ledger).values():
        total = total + cell
    assert total == budgets.step_by_origin("process")["subagent"]


# --- Concurrency at the limit -------------------------------------------------


def test_two_at_limit_two_overlap_and_return_in_call_order(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§9.8: the second member starts before the first ends; results ordered."""
    step = _agent_step()
    budgets = _budgets(step)
    alpha_in = threading.Event()
    beta_in = threading.Event()
    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _latch(
                    _ai(
                        [_call("read_file", {"path": "README.md"}, "r1")],
                        usage=_usage(10, 5),
                    ),
                    sets=alpha_in,
                    waits=beta_in,
                ),
                _after_ended(
                    ledger,
                    "spawn-2",
                    _ai(_report_subagent("alpha findings"), usage=_usage(10, 5)),
                ),
            ],
            "BETA-MARKER": [
                _latch(
                    _ai(_report_subagent("beta findings"), usage=_usage(10, 5)),
                    sets=beta_in,
                    waits=alpha_in,
                ),
            ],
        },
    )

    outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets)

    assert outcome.status == "reported"
    started_1 = _index(ledger, SUBAGENT_STARTED_KIND, "spawn-1")
    started_2 = _index(ledger, SUBAGENT_STARTED_KIND, "spawn-2")
    ended_1 = _index(ledger, SUBAGENT_ENDED_KIND, "spawn-1")
    ended_2 = _index(ledger, SUBAGENT_ENDED_KIND, "spawn-2")
    # FIFO start order, and genuine overlap: spawn-2 started (and ended)
    # while spawn-1 was still running.
    assert started_1 < started_2 < ended_2 < ended_1
    # Results return in call order despite beta finishing first.
    results = model.main_tool_results()
    assert [call_id for call_id, _ in results] == ["spawn-1", "spawn-2"]
    assert "alpha findings" in results[0][1]
    assert "beta findings" in results[1][1]
    _assert_cells_sum_to_origin(ledger, budgets)
    assert budgets.open_hold_ids() == ()

    # Tally order equals ledger order for the subagent events.
    tally_order = [
        (event["kind"], event["payload"]["call_id"])
        for event in outcome.events
        if str(event["kind"]).startswith("subagent_")
    ]
    ledger_order = [
        (record.kind, record.payload["call_id"])
        for record in ledger.records(ATTEMPT_ID)
        if record.kind.startswith("subagent_")
    ]
    assert tally_order == ledger_order

    # Transcript records written concurrently stay intact on re-read.
    transcript = tmp_path / "archive" / TRANSCRIPT_FILE_NAME
    lines = transcript.read_text(encoding="utf-8").splitlines()
    assert lines
    for line in lines:
        json.loads(line)
    conversations = {json.loads(line)["conversation"] for line in lines}
    assert any("spawn-1" in name for name in conversations)
    assert any("spawn-2" in name for name in conversations)


def test_limit_one_never_overlaps(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§9.8 at limit 1: member intervals do not overlap in ledger order."""
    step = _agent_step()
    budgets = _budgets(step)
    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _respond(_ai(_report_subagent("alpha findings"), usage=_usage(10, 5)))
            ],
            "BETA-MARKER": [
                _respond(_ai(_report_subagent("beta findings"), usage=_usage(10, 5)))
            ],
        },
    )

    outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets, max_parallel=1)

    assert outcome.status == "reported"
    assert (
        _index(ledger, SUBAGENT_STARTED_KIND, "spawn-1")
        < _index(ledger, SUBAGENT_ENDED_KIND, "spawn-1")
        < _index(ledger, SUBAGENT_STARTED_KIND, "spawn-2")
        < _index(ledger, SUBAGENT_ENDED_KIND, "spawn-2")
    )
    _assert_cells_sum_to_origin(ledger, budgets)


def test_third_queues_before_a_slot_frees_at_limit_two(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§9.8: the third member queues FIFO, is never refused, starts after."""
    step = _agent_step()
    budgets = _budgets(step)
    alpha_in = threading.Event()
    beta_in = threading.Event()
    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                        _spawn_call("third", "GAMMA-MARKER read the workspace files", "spawn-3"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _latch(
                    _ai(
                        [_call("read_file", {"path": "README.md"}, "r1")],
                        usage=_usage(10, 5),
                    ),
                    sets=alpha_in,
                    waits=beta_in,
                ),
                _after_ended(
                    ledger,
                    "spawn-2",
                    _ai(_report_subagent("alpha findings"), usage=_usage(10, 5)),
                ),
            ],
            "BETA-MARKER": [
                _latch(
                    _ai(_report_subagent("beta findings"), usage=_usage(10, 5)),
                    sets=beta_in,
                    waits=alpha_in,
                ),
            ],
            "GAMMA-MARKER": [
                _respond(_ai(_report_subagent("gamma findings"), usage=_usage(10, 5)))
            ],
        },
    )

    outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets)

    assert outcome.status == "reported"
    queued_3 = _index(ledger, SUBAGENT_QUEUED_KIND, "spawn-3")
    first_ended = min(
        _index(ledger, SUBAGENT_ENDED_KIND, "spawn-1"),
        _index(ledger, SUBAGENT_ENDED_KIND, "spawn-2"),
    )
    assert queued_3 < first_ended
    started_order = [
        call_id
        for call_id in ("spawn-1", "spawn-2", "spawn-3")
    ]
    started_positions = [_index(ledger, SUBAGENT_STARTED_KIND, call_id) for call_id in started_order]
    assert started_positions == sorted(started_positions)
    assert _index(ledger, SUBAGENT_STARTED_KIND, "spawn-3") > first_ended
    for call_id in ("spawn-1", "spawn-2", "spawn-3"):
        ended = _payload(ledger, SUBAGENT_ENDED_KIND, call_id)
        assert ended["ending"] == "reported"
        assert ended["reported"] is True
    _assert_cells_sum_to_origin(ledger, budgets)


def test_parallel_totals_equal_serial_run(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """Parallel and serial scripted runs book identical totals and cells."""
    step = _agent_step()

    def run_once(limit: int, run_ledger: RunLedger) -> Any:
        budgets = _budgets(step)
        model = RoutingModel(
            main=[
                _respond(
                    _ai(
                        [
                            _spawn_call(
                                "first", "ALPHA-MARKER read the workspace files", "spawn-1"
                            ),
                            _spawn_call(
                                "second", "BETA-MARKER read the workspace files", "spawn-2"
                            ),
                        ],
                        usage=_usage(10, 5),
                    )
                ),
                _respond(_report_ai("done", {})),
            ],
            members={
                "ALPHA-MARKER": [
                    _respond(
                        _ai(
                            [_call("read_file", {"path": "README.md"}, "r1")],
                            usage=_usage(10, 5),
                        )
                    ),
                    _respond(
                        _ai(_report_subagent("alpha findings"), usage=_usage(10, 5))
                    ),
                ],
                "BETA-MARKER": [
                    _respond(
                        _ai(
                            [_call("read_file", {"path": "README.md"}, "r2")],
                            usage=_usage(10, 5),
                        )
                    ),
                    _respond(
                        _ai(_report_subagent("beta findings"), usage=_usage(10, 5))
                    ),
                ],
            },
        )
        outcome = _run_step(
            step, model, workspace, tmp_path, run_ledger, budgets, max_parallel=limit
        )
        return budgets, outcome

    serial_budgets, _ = run_once(1, ledger)
    parallel_ledger = RunLedger(tmp_path / "parallel" / "run-ledger.sqlite3")
    try:
        parallel_budgets, _ = run_once(2, parallel_ledger)
        assert parallel_budgets.step_totals("process") == serial_budgets.step_totals("process")
        assert parallel_budgets.attempt_totals() == serial_budgets.attempt_totals()
        assert _ended_cells(parallel_ledger) == _ended_cells(ledger)
    finally:
        parallel_ledger.close()


# --- Barrier between groups ---------------------------------------------------


def test_other_tool_between_spawns_separates_groups(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§9.8: [spawn, other-tool, spawn] is two groups, results in emitted order."""
    step = _agent_step()
    budgets = _budgets(step)
    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _call("read_file", {"path": "README.md"}, "r1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _respond(_ai(_report_subagent("alpha findings"), usage=_usage(10, 5)))
            ],
            "BETA-MARKER": [
                _respond(_ai(_report_subagent("beta findings"), usage=_usage(10, 5)))
            ],
        },
    )

    outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets)

    assert outcome.status == "reported"
    # The first group ran and ended before the second spawn was even queued:
    # one merged late group would queue spawn-2 before spawn-1 started.
    assert _index(ledger, SUBAGENT_ENDED_KIND, "spawn-1") < _index(
        ledger, SUBAGENT_QUEUED_KIND, "spawn-2"
    )
    results = model.main_tool_results()
    assert [call_id for call_id, _ in results] == ["spawn-1", "r1", "spawn-2"]
    assert "alpha findings" in results[0][1]
    assert "hello" in results[1][1]
    assert "beta findings" in results[2][1]
    _assert_cells_sum_to_origin(ledger, budgets)


# --- Stop and pin violation ---------------------------------------------------


def test_stop_discards_queued_tail_and_settles_holds(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§12: after the stop, queued members never start; holds settle empty."""
    step = _agent_step()
    budgets = _budgets(step)
    stopped = threading.Event()
    beta_in = threading.Event()
    gamma_invoked = threading.Event()

    def beta_behavior() -> AIMessage:
        beta_in.set()
        stopped.set()
        return _ai(_report_subagent("beta findings"), usage=_usage(10, 5))

    def gamma_behavior() -> AIMessage:
        gamma_invoked.set()
        return _ai(_report_subagent("gamma findings"), usage=_usage(10, 5))

    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                        _spawn_call("third", "GAMMA-MARKER read the workspace files", "spawn-3"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _latch(
                    _ai(_report_subagent("alpha findings"), usage=_usage(10, 5)),
                    waits=stopped,
                )
            ],
            "BETA-MARKER": [beta_behavior],
            "GAMMA-MARKER": [gamma_behavior],
        },
    )
    _ = beta_in

    with pytest.raises(ShutdownRequested):
        _run_step(
            step,
            model,
            workspace,
            tmp_path,
            ledger,
            budgets,
            is_stopped=stopped.is_set,
        )

    assert not gamma_invoked.is_set()
    kinds_for_gamma = [
        record.kind
        for record in ledger.records(ATTEMPT_ID)
        if record.payload.get("call_id") == "spawn-3"
    ]
    assert SUBAGENT_STARTED_KIND not in kinds_for_gamma
    assert SUBAGENT_QUEUED_KIND in kinds_for_gamma
    gamma_ended = _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-3")
    assert gamma_ended["ending"] == "stopped"
    assert gamma_ended["usage"] == OriginCell().as_readable()
    assert gamma_ended["duration_seconds"] == 0.0
    for call_id in ("spawn-1", "spawn-2"):
        assert _payload(ledger, SUBAGENT_ENDED_KIND, call_id)["ending"] == "stopped"
    assert budgets.open_hold_ids() == ()
    assert ledger.list_open_admission_holds(ATTEMPT_ID) == ()


def test_pin_violation_aborts_peers_and_tail_then_reraises(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§9.1/ADR 0020: a pin violation stops peers at their next stop point."""
    step = _agent_step()
    budgets = _budgets(step)
    gamma_invoked = threading.Event()

    def gamma_behavior() -> AIMessage:
        gamma_invoked.set()
        return _ai(_report_subagent("gamma findings"), usage=_usage(10, 5))

    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                        _spawn_call("third", "GAMMA-MARKER read the workspace files", "spawn-3"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _respond(
                    _ai(
                        _report_subagent("alpha findings"),
                        usage=_usage(10, 5),
                        model="model-other",
                    )
                )
            ],
            # Beta answers only once alpha's pin-violation ending is durable,
            # so the abort is certainly set before beta reaches its stop
            # point: beta must end stopped, never reported.
            "BETA-MARKER": [
                _after_ended(
                    ledger,
                    "spawn-1",
                    _ai(_report_subagent("beta findings"), usage=_usage(10, 5)),
                )
            ],
            "GAMMA-MARKER": [gamma_behavior],
        },
    )

    with pytest.raises(PinViolation):
        _run_step(step, model, workspace, tmp_path, ledger, budgets)

    assert not gamma_invoked.is_set()
    assert _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-1")["ending"] == "pin-violation"
    beta_ended = _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-2")
    assert beta_ended["ending"] == "stopped"
    assert beta_ended["reported"] is False
    gamma_ended = _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-3")
    assert gamma_ended["ending"] == "stopped"
    assert gamma_ended["usage"] == OriginCell().as_readable()
    started_gamma = [
        record
        for record in ledger.records(ATTEMPT_ID)
        if record.kind == SUBAGENT_STARTED_KIND
        and record.payload.get("call_id") == "spawn-3"
    ]
    assert started_gamma == []
    assert budgets.open_hold_ids() == ()
    assert ledger.list_open_admission_holds(ATTEMPT_ID) == ()


# --- Provider failure and missing usage ---------------------------------------


def test_provider_failure_ends_only_its_member(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§9.8: one member's provider failure never aborts its peer."""
    step = _agent_step()
    budgets = _budgets(step)

    def boom() -> AIMessage:
        raise ModelError("boom")

    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [boom],
            "BETA-MARKER": [
                _respond(_ai(_report_subagent("beta findings"), usage=_usage(10, 5)))
            ],
        },
    )

    outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets)

    assert outcome.status == "reported"
    alpha_ended = _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-1")
    assert alpha_ended["ending"] == "provider-failure"
    assert alpha_ended["reported"] is False
    beta_ended = _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-2")
    assert beta_ended["ending"] == "reported"
    assert beta_ended["reported"] is True
    # The failed request was charged its worst case, booked under subagent.
    alpha_cell = _ended_cells(ledger)["spawn-1"]
    assert alpha_cell.requests_without_response == 1
    assert alpha_cell.responses_without_usage == 1
    _assert_cells_sum_to_origin(ledger, budgets)


def test_missing_usage_response_charges_worst_case_into_member_cell(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """§11.4: a response without usage settles at the worst case, per member."""
    step = _agent_step()
    budgets = _budgets(step)
    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [_spawn_call("only", "ALPHA-MARKER read the workspace files", "spawn-1")],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [_respond(_ai(_report_subagent("alpha findings")))],
        },
    )

    outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets)

    assert outcome.status == "reported"
    ended = _payload(ledger, SUBAGENT_ENDED_KIND, "spawn-1")
    assert ended["reported"] is True
    cell = _ended_cells(ledger)["spawn-1"]
    assert cell.responses == 1
    assert cell.responses_without_usage == 1
    assert cell.requests_without_response == 0
    assert cell.input_tokens > 0
    _assert_cells_sum_to_origin(ledger, budgets)


# --- Budget atomicity ---------------------------------------------------------


def test_concurrent_admission_grants_exactly_one_hold() -> None:
    """§11.4: two concurrent worst cases fitting one bound admit exactly one."""
    step = _agent_step()
    ceiling = AttemptCeiling(
        cost_usd=100000.0,
        effective_tokens=100.0,
        tool_calls=10000.0,
        wall_clock_minutes=600.0,
    )
    budgets = _budgets(step, ceiling=ceiling)
    barrier = threading.Barrier(2)
    results: list[tuple[LimitFact | None, AdmissionHold | None]] = []
    lock = threading.Lock()

    def admit() -> None:
        barrier.wait(timeout=15)
        fact, hold = budgets.admit_hold(
            "process", 60, seq=1, output_cap=0, origin="subagent"
        )
        with lock:
            results.append((fact, hold))

    threads = [threading.Thread(target=admit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    granted = [hold for _, hold in results if hold is not None]
    refused = [fact for fact, _ in results if fact is not None]
    assert len(granted) == 1
    assert len(refused) == 1
    granted[0].close()


def test_concurrent_tool_call_charges_cross_exactly_once() -> None:
    """§11.5: book+check is atomic; one of two batches of 2 crosses a limit of 3."""
    step = _agent_step(limits={"tool-calls": 3.0})
    budgets = _budgets(step)
    barrier = threading.Barrier(2)
    facts: list[LimitFact | None] = []
    lock = threading.Lock()

    def charge() -> None:
        barrier.wait(timeout=15)
        fact = budgets.note_tool_calls("process", 2, origin="subagent")
        with lock:
            facts.append(fact)

    threads = [threading.Thread(target=charge) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert budgets.step_totals("process").tool_calls == 4
    assert sum(1 for fact in facts if fact is None) == 1
    assert sum(1 for fact in facts if fact is not None) == 1


class _RecordingLedger:
    """A fake ledger sink capturing flushed snapshots in write order."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.snapshots: list[BudgetSnapshot] = []

    def record_usage(
        self, attempt_id: str, snapshot: BudgetSnapshot, detail: str = ""
    ) -> None:
        _ = (attempt_id, detail)
        with self._lock:
            self.snapshots.append(snapshot)


def test_concurrent_flushes_never_stale_after_newer() -> None:
    """§13.2: concurrent flushes land in capture order, internally consistent."""
    step = _agent_step()
    budgets = _budgets(step)
    fake = _RecordingLedger()

    def flush_loop() -> None:
        for _ in range(5):
            budgets.add_spend(
                "process",
                UsageTotals(tokens=10, input_tokens=10, effective_tokens=10),
            )
            _flush_snapshot(budgets, cast(RunLedger, fake), ATTEMPT_ID)

    threads = [threading.Thread(target=flush_loop) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    totals = [snapshot.usage.tokens for snapshot in fake.snapshots]
    assert totals == sorted(totals)
    assert totals[-1] == 4 * 5 * 10
    for snapshot in fake.snapshots:
        assert snapshot.by_origin is not None
        assert snapshot.usage.input_tokens == snapshot.by_origin["main"].input_tokens


# --- Tracing ------------------------------------------------------------------


def test_worker_subagent_span_parents_to_caller_span(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """ADR 0047: worker-thread subagent spans nest under the caller's span."""
    step = _agent_step()
    budgets = _budgets(step)
    model = RoutingModel(
        main=[
            _respond(
                _ai(
                    [
                        _spawn_call("first", "ALPHA-MARKER read the workspace files", "spawn-1"),
                        _spawn_call("second", "BETA-MARKER read the workspace files", "spawn-2"),
                    ],
                    usage=_usage(10, 5),
                )
            ),
            _respond(_report_ai("done", {})),
        ],
        members={
            "ALPHA-MARKER": [
                _respond(_ai(_report_subagent("alpha findings"), usage=_usage(10, 5)))
            ],
            "BETA-MARKER": [
                _respond(_ai(_report_subagent("beta findings"), usage=_usage(10, 5)))
            ],
        },
    )
    recorder = AttemptTraceRecorder(
        attempt_id=ATTEMPT_ID,
        workflow="implement",
        target_repository="repo",
        input_number=7,
        pinned_model="test-model",
    )

    with recorder.activate(), trace_span("caller", "chain", {}) as caller:
        assert caller is not None
        outcome = _run_step(step, model, workspace, tmp_path, ledger, budgets)
        caller_id = caller.id

    assert outcome.status == "reported"
    runs = recorder.run_dicts()
    subagent_runs = [run for run in runs if run["name"] == "subagent"]
    assert len(subagent_runs) == 2
    assert all(run["parent_run_id"] == caller_id for run in subagent_runs)
    subagent_ids = {run["id"] for run in subagent_runs}
    nested_llm = [
        run
        for run in runs
        if str(run["name"]).startswith("llm") and run["parent_run_id"] in subagent_ids
    ]
    assert nested_llm
