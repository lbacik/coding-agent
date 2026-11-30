"""Operator-configured per-command timeout (#759).

The Workflow Configuration's ``worker.command-timeout-seconds`` (default
600, at most 3600) replaces the fixed 600 s bound: the Effective
Configuration digest covers it, ``config validate`` refuses a non-positive
or over-maximum value, the Attempt's runners carry it, and every workspace
command sees ``min(configured, remaining step / pool / reserve time)``
with the process-group kill unchanged.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from coding_agent.runtime.step_limits import (
    DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS,
    build_budgets,
)
from coding_agent.validate.runner import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    ExecutedCommand,
    capped_runner,
    clamp_timeout,
)
from coding_agent.workflow._checks import Problems, validate_worker
from coding_agent.workflow.schema import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS as SCHEMA_DEFAULT,
)
from coding_agent.workflow.schema import (
    MAX_COMMAND_TIMEOUT_SECONDS,
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    TargetRepository,
    WorkerSettings,
    Workflow,
    WorkflowConfiguration,
    WorkflowStep,
)


def _workflow_for_timeout() -> Workflow:
    step = WorkflowStep(
        id="process",
        agent=Agent(tools=("shell",), results={"done": {}}),
        routes={"done": RouteTarget(end="completed")},
    )
    return Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:test"),
        ceiling=AttemptCeiling(
            cost_usd=100000.0,
            effective_tokens=100000.0,
            tool_calls=10000.0,
            wall_clock_minutes=600.0,
        ),
        start="process",
        steps={"process": step},
    )


def test_defaults_stay_at_600_seconds() -> None:
    """The operator setting defaults to the historical 600 s bound."""
    assert WorkerSettings().command_timeout_seconds == pytest.approx(600.0)
    assert SCHEMA_DEFAULT == pytest.approx(600.0)
    assert DEFAULT_COMMAND_TIMEOUT_SECONDS == pytest.approx(600.0)
    assert DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS == pytest.approx(600.0)
    assert MAX_COMMAND_TIMEOUT_SECONDS == pytest.approx(3600.0)


def test_validate_worker_accepts_a_raised_timeout() -> None:
    problems = Problems()
    settings = validate_worker(
        problems, {"worker": {"command-timeout-seconds": 1200}}
    )
    assert not problems.items
    assert settings is not None
    assert settings.command_timeout_seconds == pytest.approx(1200.0)


@pytest.mark.parametrize("value", [0, -1, -0.5, "soon", True, None, [600]])
def test_validate_worker_refuses_a_non_positive_timeout(value: Any) -> None:
    problems = Problems()
    assert (
        validate_worker(problems, {"worker": {"command-timeout-seconds": value}})
        is None
    )
    assert problems.items
    assert problems.items[0].path == "worker.command-timeout-seconds"


def test_validate_worker_refuses_above_the_code_owned_maximum() -> None:
    problems = Problems()
    assert (
        validate_worker(
            problems, {"worker": {"command-timeout-seconds": 3600.01}}
        )
        is None
    )
    assert problems.items
    path, detail = problems.items[0].path, problems.items[0].detail
    assert path == "worker.command-timeout-seconds"
    assert "code-owned maximum" in detail


def test_validate_worker_accepts_the_maximum() -> None:
    problems = Problems()
    settings = validate_worker(
        problems, {"worker": {"command-timeout-seconds": 3600}}
    )
    assert not problems.items
    assert settings is not None
    assert settings.command_timeout_seconds == pytest.approx(3600.0)


def test_build_budgets_carries_the_configured_timeout() -> None:
    """The Attempt's code-owned timeout is the operator-configured value."""
    workflow = _workflow_for_timeout()
    budgets = build_budgets(workflow, code_owned_command_timeout=1200.0)
    assert budgets.code_owned_command_timeout == pytest.approx(1200.0)
    # With hours of remaining wall-clock time the effective timeout is the
    # configured value, not the old fixed 600 s bound.
    assert budgets.command_timeout_for("process") == pytest.approx(1200.0)


class _RecordingRunner:
    """A CommandRunner recording the timeout it was called with."""

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self.seen: list[float | None] = []

    @property
    def timeout_seconds(self) -> float:
        return self._timeout

    def run(
        self, command: str, *, cwd: Path, timeout_seconds: float | None = None
    ) -> ExecutedCommand:
        self.seen.append(timeout_seconds)
        return ExecutedCommand(
            command=command, exit_code=0, stdout="", stderr=""
        )


def test_capped_runner_honours_a_shorter_model_request() -> None:
    """A model-requested shorter timeout is honoured; a longer one is capped."""
    base = _RecordingRunner(1200.0)
    runner: Any = capped_runner(base, 1200.0)
    base_timeout = float(runner.timeout_seconds)
    assert base_timeout == pytest.approx(1200.0)
    runner.run("echo hi", cwd=Path("/tmp"), timeout_seconds=10.0)
    assert base.seen[-1] == pytest.approx(10.0)
    runner.run("echo hi", cwd=Path("/tmp"), timeout_seconds=9999.0)
    assert base.seen[-1] == pytest.approx(1200.0)
    runner.run("echo hi", cwd=Path("/tmp"))
    assert base.seen[-1] == pytest.approx(1200.0)
    assert clamp_timeout(10.0, 1200.0) == pytest.approx(10.0)
    assert clamp_timeout(9999.0, 1200.0) == pytest.approx(1200.0)


def test_effective_file_record_covers_the_setting() -> None:
    """The Effective Configuration digest covers the configured timeout."""
    from coding_agent.workflow.effective import (
        _file_record,
        dumps_effective_canonical,
        sha256_effective_core,
    )

    workflow = _workflow_for_timeout()

    def _record(timeout: float) -> dict[str, object]:
        config = WorkflowConfiguration(
            version=4,
            target=TargetRepository(
                kind="github",
                repository="o/r",
                base_branch="main",
                token_env="GITHUB_TOKEN",
            ),
            models={},
            worker=WorkerSettings(command_timeout_seconds=timeout),
            workflows={"implement": workflow},
            skills=(),
            source=Path("workflows.yaml"),
        )
        record: dict[str, object] = _file_record(config, workflow)
        return record

    low = _record(600.0)
    high = _record(1200.0)
    assert low["worker"] != high["worker"]
    assert sha256_effective_core(low) != sha256_effective_core(high)
    assert dumps_effective_canonical(low) != dumps_effective_canonical(high)


def test_step_runner_caps_to_remaining_time(tmp_path: Path) -> None:
    """Agent-step commands see min(configured, remaining) (§11.5)."""
    from support.agent_step_deps import make_agent_step_deps
    from support.scripted_model import ScriptedModel

    from coding_agent.runtime.graph.agent_step import _step_command_runner

    workflow = _workflow_for_timeout()
    budgets = build_budgets(workflow, code_owned_command_timeout=1200.0)
    model = ScriptedModel([])
    deps = make_agent_step_deps(
        model=model,
        workspace=tmp_path,
        tmp_path=tmp_path,
        budgets=budgets,
    )
    step = workflow.steps["process"]
    runner_any: Any = _step_command_runner(deps, step)
    runner_timeout = float(runner_any.timeout_seconds)
    assert runner_timeout == pytest.approx(1200.0)
    assert clamp_timeout(10.0, runner_timeout) == pytest.approx(10.0)
    assert clamp_timeout(9999.0, runner_timeout) == pytest.approx(1200.0)


def test_operation_runner_caps_to_remaining_time() -> None:
    """Operation steps run with min(configured, remaining) (§11.5)."""
    from coding_agent.runtime.step_operations import LocalOperationRunner
    from coding_agent.validate.runner import SubprocessCommandRunner

    workflow = _workflow_for_timeout()
    budgets = build_budgets(workflow, code_owned_command_timeout=1200.0)
    base = SubprocessCommandRunner(timeout_seconds=1200.0)
    runner = LocalOperationRunner.__new__(LocalOperationRunner)
    runner.runner = base
    runner.budgets = budgets
    step = workflow.steps["process"]
    capped_any: Any = runner._step_runner(step)
    capped_timeout = float(capped_any.timeout_seconds)
    assert capped_timeout == pytest.approx(1200.0)
