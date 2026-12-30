"""Step validation: one small validator per step kind behind a lookup table.

The long conditional chain over step kinds now dispatches through
``_STEP_EXECUTOR_VALIDATORS``: ``agent`` steps validate in
``_validate_agent_step``, ``operation`` steps in
``_validate_operation_step``, and the fields common to every step (keys,
the executor, ``context-thresholds``, budgets and routes) stay in shared
passes. Every fault still names its YAML path, in the original order.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.7 (strict
parsing) and §3 (static validation: the single read).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coding_agent.workflow._fields import (
    described_map,
)
from coding_agent.workflow.checks.core import (
    AGENT_FIELDS,
    STEP_FIELDS,
    STEP_LIMITS_FIELDS,
    STEP_REQUIRED,
    Problems,
    bool_at,
    check_keys,
    check_leaf,
    mapping_at,
    positive_number_at,
)
from coding_agent.workflow.checks.handoff import (
    check_round_handoff_placement,
)
from coding_agent.workflow.checks.inputs import (
    validate_advisor,
    validate_agent_inputs,
    validate_agent_tools,
    validate_instructions,
)
from coding_agent.workflow.checks.refs import (
    check_payload,
    check_ref,
    parse_route_target,
)
from coding_agent.workflow.checks.thresholds import (
    validate_context_thresholds,
)
from coding_agent.workflow.schema import (
    HARD_CONTEXT_RESULT,
    INPUT_COMMENTS_REF,
    INPUT_LINKED_ISSUE_COMMENTS_REF,
    INPUT_LINKED_ISSUE_REF,
    METERS,
    OPERATIONS,
    RELAY_NOTE_REF,
    REQUIRABLE,
    RESERVED_RESULTS,
    ROUND_HANDOFF_NOTE_REF,
    RUNTIME_ONLY_OUTCOMES,
    SOFT_CONTEXT_RESULT,
    YAML_ENDS,
    Agent,
    ContextThresholds,
    ModelDecl,
    RouteTarget,
    WorkflowStep,
    default_routes_for_step,
    result_names_for_step,
    threshold_results_for_policy,
)


@dataclass
class _StepContext:
    """Values the per-kind step validators share (never re-parsed)."""

    steps_raw: Mapping[str, Any]
    input_type: str | None
    base: Path
    bundle_names: frozenset[str]
    opted_in: bool
    undeclared_skill_label: str | None
    models: Mapping[str, ModelDecl] | None
    relay_label: str | None = None


@dataclass
class _OperationPart:
    """Typed fields an operation step contributes to the shared build."""

    operation: str
    with_body: str | None
    with_draft: bool | None
    with_method: str | None
    with_requires: list[tuple[str, str]]
    with_report_inherited_work: bool


@dataclass
class _StepBudgets:
    """Ceiling and allowance fields common to every step."""

    max_executions: int
    limits: dict[str, float]
    reserved: bool


_StepValidator = Callable[
    [Problems, str, Mapping[str, Any], _StepContext], Agent | _OperationPart | None
]
"""One validator per step kind: agent and operation steps validate apart."""

def _shared_step_opening(
    problems: Problems,
    workflow_where: str,
    step_id: str,
    step_raw: Any,
) -> tuple[Mapping[str, Any], str, ContextThresholds | None, bool] | None:
    """Check keys, the executor and the thresholds opt-in (shared, first)."""

    step_where = f"{workflow_where}.steps.{step_id}"
    mapping = check_keys(problems, step_where, step_raw, STEP_FIELDS, STEP_REQUIRED)
    if mapping is None:
        return None
    is_agent = "agent" in mapping
    is_operation = "operation" in mapping
    if is_agent == is_operation:
        problems.add(
            step_where, "a step has exactly one executor: `agent` or `operation`"
        )
        return None
    opted_in = is_agent and isinstance(mapping.get("context-thresholds"), dict)
    policy: ContextThresholds | None = None
    if "context-thresholds" in mapping and not is_agent:
        problems.add(
            f"{step_where}.context-thresholds",
            "`context-thresholds` apply only to agent steps; "
            "operations hold no conversation",
        )
        opted_in = False
    elif opted_in:
        policy = validate_context_thresholds(
            problems, step_where, mapping["context-thresholds"]
        )
    kind = "agent" if is_agent else "operation"
    return mapping, kind, policy, opted_in


def _validate_agent_step(
    problems: Problems,
    step_where: str,
    mapping: Mapping[str, Any],
    ctx: _StepContext,
) -> Agent | _OperationPart | None:
    """Validate one agent step's executor block: the `agent` mapping."""

    agent_raw = mapping["agent"]
    agent_mapping = check_keys(
        problems, f"{step_where}.agent", agent_raw, AGENT_FIELDS, frozenset({"results"})
    )
    if agent_mapping is None:
        return None
    instructions = validate_instructions(
        problems, f"{step_where}.agent.instructions", agent_mapping.get("instructions"),
        ctx.base, ctx.bundle_names,
        undeclared_skill_label=ctx.undeclared_skill_label,
    )
    tools = validate_agent_tools(
        problems, f"{step_where}.agent.tools", agent_mapping.get("tools")
    )
    agent_inputs = validate_agent_inputs(
        problems, f"{step_where}.agent.inputs", ctx.steps_raw,
        agent_mapping.get("inputs"),
        input_type=ctx.input_type,
        relay_label_declared=ctx.relay_label is not None,
    )
    results = check_payload(
        problems,
        f"{step_where}.agent.results",
        agent_mapping.get("results"),
        opted_in=ctx.opted_in,
    )
    advisor = validate_advisor(
        problems, step_where, agent_mapping.get("advisor"), ctx.base, ctx.models
    )
    if instructions is None or tools is None or agent_inputs is None or results is None:
        return None
    if "advisor" in tools and agent_mapping.get("advisor") is None:
        problems.add(
            f"{step_where}.agent.advisor",
            "the `advisor` tool group requires an `agent.advisor` mapping "
            "with `prompt` (and optional `model`)",
        )
        return None
    if "advisor" not in tools and advisor is not None:
        problems.add(
            f"{step_where}.agent.tools",
            "an `agent.advisor` mapping requires the `advisor` tool group",
        )
        return None
    agent = Agent(
        instructions=tuple(instructions),
        tools=tuple(tools),
        inputs=agent_inputs,
        results=results,
        advisor=advisor,
    )
    if "with" in mapping:
        problems.add(
            step_where,
            "`with` holds operation parameters; agent steps configure `agent`",
        )
    return agent


def _validate_operation_step(
    problems: Problems,
    step_where: str,
    mapping: Mapping[str, Any],
    ctx: _StepContext,
) -> Agent | _OperationPart | None:
    """Validate one operation step's executor block: `operation` and `with`."""

    with_body: str | None = None
    with_draft: bool | None = None
    with_method: str | None = None
    with_requires: list[tuple[str, str]] = []
    with_report_inherited_work = False
    operation_raw = mapping["operation"]
    if not isinstance(operation_raw, str) or not operation_raw:
        problems.add(f"{step_where}.operation", "must be a non-empty string")
        return None
    operation = operation_raw
    spec = OPERATIONS.get(operation)
    if spec is None:
        problems.add(
            f"{step_where}.operation",
            f"unknown Runtime Operation {operation!r} "
            f"(catalog: {', '.join(sorted(OPERATIONS))})",
        )
        return None
    if spec.input_type is not None and ctx.input_type is not None and spec.input_type != ctx.input_type:
        other = "issue" if spec.input_type == "pull-request" else "pull-request"
        problems.add(
            f"{step_where}.operation",
            f"{operation!r} is available only in `{spec.input_type}` Workflows "
            f"(this one is `{other}`)",
        )
    with_raw = mapping.get("with") or {}
    with_mapping = check_keys(problems, f"{step_where}.with", with_raw, spec.with_keys)
    if with_mapping is None:
        return None
    if "facts" in with_mapping:
        problems.add(
            f"{step_where}.with.facts",
            "there is no facts-mode comment; the runtime's terminal comment "
            "already reports the Attempt facts",
        )
    if "title" in with_mapping:
        problems.add(
            f"{step_where}.with.title",
            "the pull-request title is a fixed runtime template "
            "over the Target Issue title",
        )
    if spec.needs_body and "body" not in with_mapping:
        problems.add(f"{step_where}.with", f"{operation!r} needs `body`")
    if "body" in with_mapping:
        body_raw = with_mapping["body"]
        if (
            (isinstance(body_raw, str) and body_raw.split(".")[0] == "relay")
            or body_raw == {"optional": RELAY_NOTE_REF}
        ):
            problems.add(
                f"{step_where}.with.body",
                f"{body_raw!r} is available only as an optional agent input "
                f"(`{{optional: {RELAY_NOTE_REF}}}`), "
                "never as an operation body",
            )
        elif isinstance(body_raw, str) and body_raw.split(".")[0] == "round-handoff":
            problems.add(
                f"{step_where}.with.body",
                f"{body_raw!r} is available only as an optional agent input "
                f"(`{{optional: {ROUND_HANDOFF_NOTE_REF}}}`), "
                "never as an operation body",
            )
        elif body_raw == INPUT_COMMENTS_REF or body_raw == {
            "optional": INPUT_COMMENTS_REF
        }:
            problems.add(
                f"{step_where}.with.body",
                f"{INPUT_COMMENTS_REF!r} is available only as a declared "
                "agent step input, never as an operation body",
            )
        elif body_raw == INPUT_LINKED_ISSUE_COMMENTS_REF or body_raw == {
            "optional": INPUT_LINKED_ISSUE_COMMENTS_REF
        }:
            problems.add(
                f"{step_where}.with.body",
                f"{INPUT_LINKED_ISSUE_COMMENTS_REF!r} is available only as a "
                "declared agent step input, never as an operation body",
            )
        elif body_raw == INPUT_LINKED_ISSUE_REF or body_raw == {
            "optional": INPUT_LINKED_ISSUE_REF
        }:
            problems.add(
                f"{step_where}.with.body",
                f"{INPUT_LINKED_ISSUE_REF!r} is available only as a declared "
                "agent step input, never as an operation body",
            )
        else:
            parsed_body = check_ref(
                problems, f"{step_where}.with.body", ctx.steps_raw,
                body_raw, document_only=True,
            )
            if parsed_body is not None and isinstance(body_raw, str):
                with_body = body_raw
    if "draft" in with_mapping:
        draft = bool_at(
            with_mapping["draft"], f"{step_where}.with.draft", problems, "'draft'"
        )
        if draft is not None:
            with_draft = draft
    if "method" in with_mapping:
        if operation != "enable-auto-merge":
            problems.add(
                f"{step_where}.with.method",
                "'method' applies only to `enable-auto-merge` steps",
            )
        else:
            method_raw = with_mapping["method"]
            if not isinstance(method_raw, str) or method_raw not in (
                "merge",
                "squash",
                "rebase",
            ):
                problems.add(
                    f"{step_where}.with.method",
                    "'method' is `merge`, `squash` or `rebase`",
                )
            else:
                with_method = method_raw
    if "report-inherited-work" in with_mapping:
        if operation != "commit-and-push":
            problems.add(
                f"{step_where}.with.report-inherited-work",
                "'report-inherited-work' applies only to `commit-and-push` steps",
            )
        else:
            inherited = bool_at(
                with_mapping["report-inherited-work"],
                f"{step_where}.with.report-inherited-work",
                problems,
                "'report-inherited-work'",
            )
            if inherited is not None:
                with_report_inherited_work = inherited
    for index, item in enumerate(with_mapping.get("requires") or []):
        pair: tuple[str, str] | None = None
        if isinstance(item, dict) and len(item) == 1:
            key, value = next(iter(item.items()))
            if isinstance(key, str) and isinstance(value, str):
                pair = (key, value)
        if pair not in REQUIRABLE:
            problems.add(
                f"{step_where}.with.requires[{index}]",
                f"{item!r} is not requirable evidence "
                "(supported: run-validation: passed)",
            )
        elif pair is not None:
            with_requires.append(pair)
    if "limits" in mapping:
        problems.add(
            f"{step_where}.limits",
            "`limits` apply only to agent steps; operations are bounded "
            "by code-owned timeouts",
        )
    if mapping.get("reserved"):
        problems.add(
            f"{step_where}.reserved", "only agent steps can be Reserved Steps"
        )
    return _OperationPart(
        operation=operation,
        with_body=with_body,
        with_draft=with_draft,
        with_method=with_method,
        with_requires=with_requires,
        with_report_inherited_work=with_report_inherited_work,
    )


_STEP_EXECUTOR_VALIDATORS: dict[str, _StepValidator] = {
    "agent": _validate_agent_step,
    "operation": _validate_operation_step,
}
"""Dispatch table: each step kind validates in its own small validator."""

def _validate_step_budgets(
    problems: Problems,
    step_where: str,
    mapping: Mapping[str, Any],
    kind: str,
    defaults_max: int | None,
) -> _StepBudgets | None:
    """Check the allowance fields common to every step: ceiling and limits."""

    is_agent = kind == "agent"
    is_operation = kind == "operation"
    step_descs = described_map(WorkflowStep)
    max_executions = defaults_max if defaults_max is not None else 1
    parsed_max = check_leaf(problems, mapping, step_where, step_descs["max-executions"])
    if "max-executions" in mapping:
        if parsed_max is None:
            return None
        max_executions = int(parsed_max)

    limits: dict[str, float] = {}
    if "limits" in mapping and is_agent:
        limits_mapping = check_keys(
            problems, f"{step_where}.limits", mapping["limits"], STEP_LIMITS_FIELDS
        )
        if limits_mapping is None:
            return None
        for meter, value in limits_mapping.items():
            parsed_value = positive_number_at(
                value, f"{step_where}.limits.{meter}", problems, f"'{meter}'"
            )
            if parsed_value is None:
                return None
            limits[meter] = parsed_value

    reserved = mapping.get("reserved") is True
    if "reserved" in mapping and not isinstance(mapping["reserved"], bool):
        problems.add(f"{step_where}.reserved", "'reserved' must be a boolean")
        reserved = False
    if reserved and is_agent:
        missing = [meter for meter in METERS if meter not in limits]
        if missing:
            problems.add(
                f"{step_where}.limits",
                "a Reserved Step declares all four meters "
                f"(missing: {', '.join(missing)})",
            )
            return None
    elif reserved and is_operation:
        return None
    if reserved and not is_agent:
        return None
    return _StepBudgets(max_executions=max_executions, limits=limits, reserved=reserved)


def _validate_step_routes(
    problems: Problems,
    step_where: str,
    workflow_where: str,
    step_id: str,
    mapping: Mapping[str, Any],
    steps_raw: Mapping[str, Any],
    input_type: str | None,
    defaults_routes: Mapping[str, RouteTarget],
    agent: Agent | None,
    policy: ContextThresholds | None,
    operation: str | None,
    with_body: str | None,
    with_draft: bool | None,
    with_method: str | None,
    with_requires: list[tuple[str, str]],
    with_report_inherited_work: bool,
    is_agent: bool,
    opted_in: bool,
    budgets: _StepBudgets,
) -> WorkflowStep | None:
    """Check the route table and build the typed step (shared, last)."""

    # Routes: the single parse of the step's route table. Result names come
    # from the typed components above, via the shared implementation.
    routes_raw = mapping.get("routes")
    routes_mapping = mapping_at(routes_raw, f"{step_where}.routes", problems, "'routes'")
    if routes_mapping is None:
        return None
    with_requires_tuple = tuple(with_requires)
    result_names = result_names_for_step(
        agent,
        policy,
        operation,
        with_requires_tuple,
        input_type,
        with_report_inherited_work,
    )
    effective_defaults = default_routes_for_step(dict(defaults_routes), result_names)
    for key in routes_mapping:
        if key == "*" or key == "default":
            problems.add(
                f"{step_where}.routes.{key}",
                "there is no wildcard route; route every result explicitly",
            )
        elif key not in result_names:
            problems.add(
                f"{step_where}.routes.{key}",
                f"{key!r} is not a possible result of this step "
                f"(results: {', '.join(result_names)})",
            )
    explicit_thresholds = set(threshold_results_for_policy(policy))
    for result in result_names:
        if result in explicit_thresholds:
            continue
        if result not in routes_mapping and result not in effective_defaults:
            suffix = (
                ""
                if result in RESERVED_RESULTS
                else " (business results are never defaulted)"
            )
            problems.add(
                f"{step_where}.routes", f"result {result!r} is not routed{suffix}"
            )
    if policy is not None:
        if HARD_CONTEXT_RESULT not in routes_mapping:
            problems.add(
                f"{step_where}.routes",
                f"result {HARD_CONTEXT_RESULT!r} needs a step-local route",
            )
        if (
            policy.soft_tokens is not None
            and SOFT_CONTEXT_RESULT not in routes_mapping
        ):
            problems.add(
                f"{step_where}.routes",
                f"result {SOFT_CONTEXT_RESULT!r} needs a step-local route",
            )
    # The typed step keeps its step-local Routes only: `defaults.routes`
    # apply at use time via `Workflow.effective_routes` (and the Effective
    # Configuration records the local table, as `build_config` once did).
    # `effective_defaults` above only proves every result is routed.
    merged: dict[str, RouteTarget] = {}
    for key, target in routes_mapping.items():
        if key not in result_names:
            continue
        parsed_target = parse_route_target(
            problems, f"{step_where}.routes.{key}", target
        )
        if parsed_target is None:
            continue
        if parsed_target.end is not None:
            category = parsed_target.end
            if category in RUNTIME_ONLY_OUTCOMES:
                problems.add(
                    f"{step_where}.routes.{key}",
                    f"`{category}` is a runtime-only Terminal Outcome "
                    "and cannot be selected",
                )
                continue
            if category not in YAML_ENDS:
                problems.add(
                    f"{step_where}.routes.{key}",
                    f"unknown end category {category!r} "
                    f"(one of {', '.join(sorted(YAML_ENDS))})",
                )
                continue
            if (
                key in RESERVED_RESULTS
                or (opted_in and key == HARD_CONTEXT_RESULT)
            ) and not YAML_ENDS[category]:
                problems.add(
                    f"{step_where}.routes.{key}",
                    f"runtime-reserved {key!r} cannot route directly to `{category}`",
                )
                continue
        elif parsed_target.step is not None and parsed_target.step not in steps_raw:
            problems.add(
                f"{step_where}.routes.{key}", f"unknown target {parsed_target.step!r}"
            )
            continue
        if parsed_target.inherit_conversation:
            if not is_agent:
                problems.add(
                    f"{step_where}.routes.{key}",
                    "'inherit-conversation' requires agent steps at both ends",
                )
                continue
            if parsed_target.step is None:
                problems.add(
                    f"{step_where}.routes.{key}",
                    "'inherit-conversation' requires agent steps at both ends",
                )
                continue
            target_raw = steps_raw.get(parsed_target.step)
            if not isinstance(target_raw, dict) or "agent" not in target_raw:
                problems.add(
                    f"{step_where}.routes.{key}",
                    "'inherit-conversation' requires agent steps at both ends",
                )
                continue
        if parsed_target.round_handoff is not None:
            if not check_round_handoff_placement(
                problems,
                workflow_where,
                step_id,
                key,
                is_agent,
                operation,
                parsed_target,
                input_type,
            ):
                continue
            annotation = parsed_target.round_handoff
            if annotation.kind == "ai-assisted":
                assert annotation.note is not None
                parsed_note = check_ref(
                    problems,
                    f"{step_where}.routes.{key}.round-handoff.note",
                    steps_raw,
                    annotation.note,
                    document_only=True,
                )
                if parsed_note is None:
                    continue
        merged[key] = parsed_target
    return WorkflowStep(
        id=step_id,
        agent=agent,
        operation=operation,
        with_body=with_body,
        with_draft=with_draft,
        with_method=with_method,
        with_requires=tuple(with_requires),
        with_report_inherited_work=with_report_inherited_work,
        context_thresholds=policy,
        max_executions=budgets.max_executions,
        limits=budgets.limits,
        reserved=budgets.reserved,
        routes=merged,
    )






def validate_step(
    problems: Problems,
    workflow_where: str,
    step_id: str,
    step_raw: Any,
    steps_raw: Mapping[str, Any],
    input_type: str | None,
    defaults_max: int | None,
    defaults_routes: Mapping[str, RouteTarget],
    base: Path,
    bundle_names: frozenset[str],
    *,
    undeclared_skill_label: str | None = None,
    models: Mapping[str, ModelDecl] | None = None,
    relay_label: str | None = None,
) -> WorkflowStep | None:

    """Validate one step and read its typed form: the single read (§3).

    Shape-only parsing directly into the typed ``WorkflowStep``: known keys,
    the executor, the ``context-thresholds`` policy, routes and
    ``max-executions`` each parse exactly once here. Every fault names its
    YAML path. Returns the typed step, or ``None`` where it is unusable (a
    fault is recorded). Pin-dependent bounds stay in phase 2, over the typed
    Workflow.
    """
    opened = _shared_step_opening(problems, workflow_where, step_id, step_raw)
    if opened is None:
        return None
    mapping, kind, policy, opted_in = opened
    step_where = f"{workflow_where}.steps.{step_id}"
    ctx = _StepContext(
        steps_raw=steps_raw,
        input_type=input_type,
        base=base,
        bundle_names=bundle_names,
        opted_in=opted_in,
        undeclared_skill_label=undeclared_skill_label,
        models=models,
        relay_label=relay_label,
    )
    outcome = _STEP_EXECUTOR_VALIDATORS[kind](problems, step_where, mapping, ctx)
    if outcome is None:
        return None
    agent: Agent | None = None
    operation: str | None = None
    with_body: str | None = None
    with_draft: bool | None = None
    with_method: str | None = None
    with_requires: list[tuple[str, str]] = []
    with_report_inherited_work = False
    if isinstance(outcome, Agent):
        agent = outcome
    else:
        operation = outcome.operation
        with_body = outcome.with_body
        with_draft = outcome.with_draft
        with_method = outcome.with_method
        with_requires = outcome.with_requires
        with_report_inherited_work = outcome.with_report_inherited_work
    budgets = _validate_step_budgets(problems, step_where, mapping, kind, defaults_max)
    if budgets is None:
        return None
    return _validate_step_routes(
        problems,
        step_where,
        workflow_where,
        step_id,
        mapping,
        steps_raw,
        input_type,
        defaults_routes,
        agent=agent,
        policy=policy,
        operation=operation,
        with_body=with_body,
        with_draft=with_draft,
        with_method=with_method,
        with_requires=with_requires,
        with_report_inherited_work=with_report_inherited_work,
        is_agent=kind == "agent",
        opted_in=opted_in,
        budgets=budgets,
    )

