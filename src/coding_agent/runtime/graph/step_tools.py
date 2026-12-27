"""The toolset one `agent` step binds: declared groups plus always-present tools (§9.4)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from langchain_core.tools import BaseTool, StructuredTool

if TYPE_CHECKING:
    pass

from coding_agent.runtime.graph.advisor import (
    ASK_ADVISOR_TOOL,
    build_ask_advisor_tool,
)
from coding_agent.runtime.graph.step_deps import (
    AgentStepDeps,
    _registry_for,
)
from coding_agent.runtime.graph.step_tally import (
    _commands,
)
from coding_agent.runtime.graph.subagent import (
    build_read_change_tool as build_subagent_read_change_tool,
)
from coding_agent.runtime.graph.subagent import (
    validate_spawn_args,
)
from coding_agent.runtime.result_capping import (
    build_read_result_slice_tool,
)
from coding_agent.runtime.toolset import (
    build_file_tools,
)
from coding_agent.runtime.toolset import (
    build_run_check_tool as build_toolset_run_check_tool,
)
from coding_agent.runtime.toolset import (
    build_run_command_tool as build_toolset_run_command_tool,
)
from coding_agent.runtime.toolset import (
    build_test_targeted_tool as build_toolset_test_targeted_tool,
)
from coding_agent.skillbundle.activation import (
    deliver_activation,
)
from coding_agent.validate.harness import CommandContext
from coding_agent.validate.runner import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    CommandRunner,
    ExecutedCommand,
    clamp_timeout,
)
from coding_agent.workflow.schema import (
    WorkflowStep,
)

REPORT_TOOL_NAME = "report_step_result"
"""The Step Result report tool: the agent's only exit (§9.5)."""


ACTIVATION_TOOL_NAME = "activate_skill"
"""The on-demand Skill Bundle activation tool (§9.3)."""


SLICE_TOOL_NAME = "read_result_slice"
"""The capped-result range reader (§9.4, always present)."""


SPAWN_TOOL_NAME = "spawn_subagent"
"""The Sub-agent starter (§9.8). Belongs to the ``subagents`` group."""


READ_CHANGE_TOOL_NAME = "read_change"
"""The change-versus-base reader, part of ``workspace-read`` (§9.4)."""


WORKSPACE_READ_TOOLS = (
    "read_file",
    "list_directory",
    "find_files",
    "search_text",
    "read_lines",
    "read_change",
)
"""``workspace-read`` group: file reading, listing, search and the
change-versus-base reader (§9.4)."""


WORKSPACE_WRITE_TOOLS = ("write_file", "edit_file")
"""``workspace-write`` group: file writing and editing (§9.4)."""


SHELL_TOOLS = ("run_command",)
"""``shell`` group: the credential-free command runner (§9.4)."""


TESTS_TOOLS = ("test_targeted", "run_check")
"""``tests`` group: the evidence-recording test tool and diagnostics (§9.4)."""


SUBAGENTS_TOOLS = (SPAWN_TOOL_NAME,)
"""``subagents`` group: Sub-agents with their fixed read-only tools (§9.8)."""


ADVISOR_TOOLS = (ASK_ADVISOR_TOOL,)
"""``advisor`` group: the Advisor question tool (§9)."""


GROUP_TOOL_NAMES: dict[str, tuple[str, ...]] = {
    "workspace-read": WORKSPACE_READ_TOOLS,
    "workspace-write": WORKSPACE_WRITE_TOOLS,
    "shell": SHELL_TOOLS,
    "tests": TESTS_TOOLS,
    "subagents": SUBAGENTS_TOOLS,
    "advisor": ADVISOR_TOOLS,
}
"""Declared tool groups to the concrete tool names they bind (§9.4)."""


ALWAYS_PRESENT_TOOL_NAMES = (
    REPORT_TOOL_NAME,
    ACTIVATION_TOOL_NAME,
    SLICE_TOOL_NAME,
)
"""Tools every `agent` step binds without declaration (§9.4)."""


_GITHUB_TOOL_MARKERS = (
    "label",
    "comment",
    "assign",
    "issue",
    "pull",
    "review",
    "github",
)
"""Substrings no model-bound tool name may carry (§9.4, §1)."""


def bound_tool_names(step: WorkflowStep) -> tuple[str, ...]:
    """Every tool name one step binds, in binding order (§9.4)."""
    assert step.agent is not None
    names: list[str] = []
    for group in step.agent.tools:
        names.extend(GROUP_TOOL_NAMES.get(group, ()))
    names.extend(ALWAYS_PRESENT_TOOL_NAMES)
    return tuple(names)


def _assert_no_github_tools(names: Sequence[str]) -> None:
    offenders = sorted(
        {name for name in names if any(marker in name for marker in _GITHUB_TOOL_MARKERS)}
    )
    if offenders:
        raise ValueError(f"github tools must never be bound: {', '.join(offenders)}")


def build_agent_step_tools(step: WorkflowStep, deps: AgentStepDeps) -> tuple[BaseTool, ...]:
    """Bind one step's toolset: declared groups plus always-present tools."""
    assert step.agent is not None
    _assert_no_github_tools(bound_tool_names(step))
    declared = list(step.agent.tools)
    by_name: dict[str, BaseTool] = {}
    if "workspace-read" in declared or "workspace-write" in declared:
        for tool in build_file_tools(deps.workspace):
            if "workspace-read" in declared and tool.name in WORKSPACE_READ_TOOLS:
                by_name[tool.name] = tool
            if "workspace-write" in declared and tool.name in WORKSPACE_WRITE_TOOLS:
                by_name[tool.name] = tool
    if "workspace-read" in declared:
        by_name[READ_CHANGE_TOOL_NAME] = _build_read_change_tool(deps, step)
    if "shell" in declared:
        by_name["run_command"] = _build_run_command_tool(deps, step)
    if "tests" in declared:
        by_name["test_targeted"] = _build_test_targeted_tool(deps, step)
        run_check = _build_run_check_tool(deps, step)
        if run_check is not None:
            by_name["run_check"] = run_check
    if "subagents" in declared:
        by_name[SPAWN_TOOL_NAME] = _build_spawn_tool()
    if "advisor" in declared:
        by_name[ASK_ADVISOR_TOOL] = build_ask_advisor_tool()
    by_name[REPORT_TOOL_NAME] = _build_report_tool()
    by_name[ACTIVATION_TOOL_NAME] = _build_activation_tool(deps)
    by_name[SLICE_TOOL_NAME] = build_read_result_slice_tool(deps.artifact_store)
    ordered = [by_name[name] for name in bound_tool_names(step) if name in by_name]
    seen = {tool.name for tool in ordered}
    for name in bound_tool_names(step):
        if name == "run_check" and _run_check_unbound(deps):
            continue
        assert name in seen, f"tool group binding missed {name!r}"
    return tuple(ordered)


def _run_check_unbound(deps: AgentStepDeps) -> bool:
    """Whether ``run_check`` is legitimately absent (``checks: none``)."""
    if deps.profile is None:
        return True
    return len(deps.profile.checks) == 0


def _production_working_directory(deps: AgentStepDeps) -> Path:
    """The directory Validation Contract commands run in.

    The contract's working directory where a profile is pinned; the
    workspace root where the Workflow needs no Validation Contract and
    none was pinned (only the ``shell`` tool runs there, which binds no
    contract command).
    """
    if deps.profile is None:
        return deps.workspace
    return deps.workspace / deps.profile.working_directory


def _build_read_change_tool(deps: AgentStepDeps, step: WorkflowStep) -> BaseTool:
    """The step's change-versus-base reader, over the Attempt workspace."""
    return build_subagent_read_change_tool(
        deps.workspace,
        deps.attempt.base_revision,
        artifact_store=deps.artifact_store,
        artifact_id=f"read-change-{step.id}",
        base_tip=deps.attempt.base_tip,
    )


def _step_command_runner(deps: AgentStepDeps, step: WorkflowStep) -> CommandRunner:
    """One step's runner: configured timeout capped to remaining time (§11.5).

    The base runner carries the operator-configured per-command timeout;
    every workspace command the step runs — ``shell``, ``test_targeted``
    and ``run_check`` — sees ``min(configured, remaining step / pool /
    reserve time)``. The cap is computed per call so a long step observes
    shrinking remaining time; where remaining is exhausted the loop bars
    the call before it runs, so a non-positive cap falls back to the base
    timeout and never constructs an invalid runner.
    """

    base = deps.runner
    budgets = deps.budgets
    step_id = step.id

    class _BudgetCappedRunner:
        @property
        def timeout_seconds(self) -> float:
            try:
                allowed = budgets.command_timeout_for(step_id)
            except Exception:
                base_timeout = getattr(
                    base, "timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS
                )
                return float(base_timeout)
            if allowed <= 0:
                base_timeout = getattr(
                    base, "timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS
                )
                return float(base_timeout)
            return allowed

        def run(
            self,
            command: str,
            *,
            cwd: Path,
            timeout_seconds: float | None = None,
        ) -> ExecutedCommand:
            try:
                allowed = budgets.command_timeout_for(step_id)
            except Exception:
                return base.run(command, cwd=cwd, timeout_seconds=timeout_seconds)
            if allowed <= 0:
                return base.run(command, cwd=cwd, timeout_seconds=timeout_seconds)
            return base.run(
                command, cwd=cwd, timeout_seconds=clamp_timeout(timeout_seconds, allowed)
            )

    runner: CommandRunner = _BudgetCappedRunner()
    return runner


def _build_run_command_tool(deps: AgentStepDeps, step: WorkflowStep) -> BaseTool:
    """The step's ``run_command``: the credential-free command runner (§9.4)."""
    working_directory = _production_working_directory(deps)
    inner = build_toolset_run_command_tool(
        working_directory,
        _step_command_runner(deps, step),
        workspace_root=deps.workspace,
        attempt_id=deps.attempt.attempt_id,
        redactions=deps.redactions,
        attempt_branch=deps.attempt_branch,
    )

    def _run_command(command: str, timeout_seconds: float | None = None) -> str:
        if timeout_seconds is None:
            outcome = str(inner.invoke({"command": command}))
        else:
            outcome = str(
                inner.invoke({"command": command, "timeout_seconds": timeout_seconds})
            )
        _commands(deps).append({"command": command, "result": outcome[:2000]})
        return outcome

    _run_command.__name__ = "run_command"
    return StructuredTool.from_function(
        func=_run_command,
        name="run_command",
        description="Run a shell command in the working directory.",
    )


def _record_test_targeted_evidence(deps: AgentStepDeps, path: str, result: str) -> None:
    """Record Criterion Evidence from an actual ``test_targeted`` run.

    Parses the diagnostic adapter's JSON payload: a non-suppressed run
    records its real pass/fail result, anything else records nothing so no
    evidence-ref can hold without a run.
    """
    try:
        payload = json.loads(result)
    except (json.JSONDecodeError, TypeError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    if payload.get("suppressed") is True or payload.get("stop_loop") is True:
        return
    classification = payload.get("classification")
    if not isinstance(classification, str):
        return
    deps.evidence.record(path, classification == "passed", deps.tree_id)


def _build_test_targeted_tool(deps: AgentStepDeps, step: WorkflowStep) -> BaseTool:
    """The step's ``test_targeted``: the Validation Contract command (§9.4)."""
    profile = deps.profile
    assert profile is not None, (
        "the tests tool group needs a pinned Validation Contract"
    )
    working_directory = _production_working_directory(deps)
    context = CommandContext(
        _step_command_runner(deps, step),
        working_directory,
        deps.evidence_dir,
        workspace_root=deps.workspace,
    )
    inner = build_toolset_test_targeted_tool(
        profile,
        context,
        artifact_store=deps.artifact_store,
        attempt_id=deps.attempt.attempt_id,
        redactions=deps.redactions,
        attempt_branch=deps.attempt_branch,
    )

    def _test_targeted(path: str) -> str:
        outcome = str(inner.invoke({"path": path}))
        _commands(deps).append(
            {"command": f"test_targeted {path}", "result": outcome[:2000]}
        )
        _record_test_targeted_evidence(deps, path, outcome)
        return outcome

    _test_targeted.__name__ = "test_targeted"
    return StructuredTool.from_function(
        func=_test_targeted,
        name="test_targeted",
        description="Run one targeted test and record evidence.",
    )


def _build_run_check_tool(
    deps: AgentStepDeps, step: WorkflowStep
) -> BaseTool | None:
    """The step's ``run_check``: the real contract check, or ``None``.

    Under ``checks: none`` the tool is not bound at all, matching the
    toolset builder's contract. Otherwise it delegates to the toolset
    builder and tracks the call for the Execution Summary.
    """
    profile = deps.profile
    assert profile is not None, (
        "the tests tool group needs a pinned Validation Contract"
    )
    if len(profile.checks) == 0:
        return None
    working_directory = _production_working_directory(deps)
    inner = build_toolset_run_check_tool(
        profile,
        working_directory,
        _step_command_runner(deps, step),
        deps.evidence_dir,
        workspace_root=deps.workspace,
        attempt_id=deps.attempt.attempt_id,
        redactions=deps.redactions,
        attempt_branch=deps.attempt_branch,
    )

    def _run_check(name: str) -> str:
        outcome = str(inner.invoke({"name": name}))
        _commands(deps).append(
            {"command": f"run_check {name}", "result": outcome[:2000]}
        )
        return outcome

    _run_check.__name__ = "run_check"
    return StructuredTool.from_function(
        func=_run_check,
        name="run_check",
        description="Run one Validation Contract check, diagnostic only.",
    )


def _build_spawn_tool() -> BaseTool:
    def _spawn_subagent(description: str, instructions: str) -> str:
        error = validate_spawn_args(description, instructions)
        if error is not None:
            return error
        return (
            "Error: spawn_subagent starts a Sub-agent in the step loop; "
            "a direct invocation starts nothing."
        )

    _spawn_subagent.__name__ = "spawn_subagent"
    return StructuredTool.from_function(
        func=_spawn_subagent,
        name=SPAWN_TOOL_NAME,
        description="Start one Sub-agent with its instructions.",
    )


def _build_report_tool() -> BaseTool:
    def _report_step_result(result: str, payload_json: str = "{}") -> str:
        return f"report {result!r} received with {len(payload_json)} payload bytes"

    _report_step_result.__name__ = "report_step_result"
    return StructuredTool.from_function(
        func=_report_step_result,
        name=REPORT_TOOL_NAME,
        description="Report the step's one Step Result with its payload.",
    )


def _build_activation_tool(deps: AgentStepDeps) -> BaseTool:
    """The on-demand activation tool (§9.3).

    Shares the one exact-name lookup and delivery with static instructions:
    the first call delivers the body whole (even where it begins with
    ``Error:``), a second call to the same skill is acknowledged, and any
    other name is a typed normal refusal that touches no filesystem, marks
    nothing active and grants no tool, dependency or Runtime Operation.
    """
    activated: set[str] = set()
    registry = _registry_for(deps)

    def _activate_skill(skill: str) -> str:
        assert deps.attempt is not None
        return deliver_activation(registry, skill, activated).text

    _activate_skill.__name__ = "activate_skill"
    return StructuredTool.from_function(
        func=_activate_skill,
        name=ACTIVATION_TOOL_NAME,
        description="Activate one Skill Bundle member on demand.",
    )
