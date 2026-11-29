"""Round Handoff validation: placement, enablement and routes (phases 1-2).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from coding_agent.workflow.checks.core import (
    ROUND_HANDOFF_FIELDS,
    Problems,
    check_keys,
)
from coding_agent.workflow.schema import (
    DEFAULT_ROUND_HANDOFF_PICKUP_LABEL,
    HARD_CONTEXT_RESULT,
    RESERVED_RESULTS,
    ROUND_HANDOFF_NOTE_REF,
    SOFT_CONTEXT_RESULT,
    RouteTarget,
    Workflow,
)

HARD_HANDOFF_ENDS = frozenset({"unfinished", "failed"})
"""Workflow Ends a Hard Handoff branch may reach (model-free fallback)."""

def check_round_handoff_placement(
    problems: Problems,
    workflow_where: str,
    step_id: str,
    result_key: str,
    is_agent: bool,
    operation: str | None,
    parsed_target: RouteTarget,
    input_type: str | None,
) -> bool:
    """Whether a `round-handoff` annotation sits on a publishing Route.

    Accepts only an `unfinished` Workflow End Route for `pushed` or
    `no-changes` from an issue Workflow's `commit-and-push` step — the only
    Routes that can publish a Round Handoff (§8). With enablement omitted the
    Route keeps ordinary `unfinished` semantics; the annotation never appears
    in pull-request Workflows. Returns whether the placement is usable.
    """
    route_where = f"{workflow_where}.steps.{step_id}.routes.{result_key}"
    if input_type == "pull-request":
        problems.add(
            route_where,
            "'round-handoff' is available only in issue Workflows, "
            "not pull-request Workflows",
        )
        return False
    if is_agent or operation != "commit-and-push":
        problems.add(
            route_where,
            "'round-handoff' annotates only a `commit-and-push` step's Route",
        )
        return False
    if result_key not in ("pushed", "no-changes"):
        problems.add(
            route_where,
            "'round-handoff' annotates only a `pushed` or `no-changes` Route, "
            f"not {result_key!r}",
        )
        return False
    if parsed_target.end != "unfinished":
        problems.add(
            route_where,
            "'round-handoff' annotates only an `unfinished` Workflow End, "
            f"not {parsed_target.end!r}",
        )
        return False
    return True

def validate_round_handoff_enablement(
    problems: Problems,
    workflow_where: str,
    raw: Any,
    input_type: str | None,
) -> tuple[str, int] | None:
    """Validate one Workflow's `round-handoff` enablement mapping (§8).

    A mapping with optional ``pickup-label`` (non-empty string, default
    ``round-finished``) and required ``max-automatic-pickups`` (positive
    integer). Null mappings or values, unknown keys and invalid types are
    refused. Only ``issue`` Workflows may enable it. Returns the resolved
    ``(pickup label, limit)``, or ``None`` where it is unusable.
    """
    where = f"{workflow_where}.round-handoff"
    if raw is None:
        return None
    if input_type == "pull-request":
        problems.add(
            where,
            "'round-handoff' is available only in issue Workflows, "
            "not pull-request Workflows",
        )
        return None
    mapping = check_keys(
        problems, where, raw, ROUND_HANDOFF_FIELDS, frozenset({"max-automatic-pickups"})
    )
    if mapping is None:
        return None
    pickup_raw = mapping.get("pickup-label", DEFAULT_ROUND_HANDOFF_PICKUP_LABEL)
    if not isinstance(pickup_raw, str) or not pickup_raw:
        problems.add(
            f"{where}.pickup-label",
            "'pickup-label' must be a non-empty label name",
        )
        return None
    limit_raw = mapping.get("max-automatic-pickups")
    if isinstance(limit_raw, bool) or not isinstance(limit_raw, int) or limit_raw < 1:
        problems.add(
            f"{where}.max-automatic-pickups",
            "'max-automatic-pickups' must be a positive integer",
        )
        return None
    return (pickup_raw, limit_raw)

def check_hard_handoff_routes(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Every Hard Handoff branch stays model-free through Runtime Operations.

    From each opted-in step's `hard-context-threshold` Route every reachable
    Runtime Operation outcome — business results, the effective `error` and
    `limit-exceeded` and the conditional catalog results — must route onward
    through operation steps only to an `unfinished` or `failed` Workflow End.
    An agent successor (which would reopen model work) and any reachable
    cycle — including one bounded by an Execution Ceiling — are refused. A
    direct permitted Workflow End is valid; an unrouted result is the routes
    phase's fault, not this traversal's.

    Runs over the typed ``Workflow`` and its effective Routes.
    """
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    for step_id in sorted(workflow.steps):
        if workflow.steps[step_id].context_thresholds is None:
            continue
        start_target = routes.get(step_id, {}).get(HARD_CONTEXT_RESULT)
        if start_target is None or start_target.end is not None:
            continue
        first = start_target.step
        assert first is not None
        first_step = workflow.steps.get(first)
        if first_step is None or first_step.agent is not None:
            if first_step is not None:
                problems.add(
                    f"{workflow_where}.steps.{step_id}"
                    f".routes.{HARD_CONTEXT_RESULT}",
                    f"hard handoff cannot enter agent step {first!r}: "
                    "the fallback stays model-free",
                )
            continue
        done: set[str] = set()
        _visit_handoff_operation(
            problems, workflow_where, workflow, routes, first, [step_id, first], done
        )

def _visit_handoff_operation(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
    routes: Mapping[str, Mapping[str, RouteTarget]],
    step_id: str,
    path: list[str],
    done: set[str],
) -> None:
    """Depth-first proof of one Hard Handoff operation step's fan-out."""
    if step_id in done:
        return
    done.add(step_id)
    if step_id not in workflow.steps:
        return
    targets = routes.get(step_id, {})
    for result in workflow.result_names(step_id):
        target = targets.get(result)
        if target is None:
            continue
        if target.end is not None:
            if target.end not in HARD_HANDOFF_ENDS and result not in RESERVED_RESULTS:
                problems.add(
                    f"{workflow_where}.steps.{step_id}.routes.{result}",
                    f"hard handoff cannot end `{target.end}`: "
                    "the fallback ends `unfinished` or `failed`",
                )
            continue
        assert target.step is not None
        nxt = target.step
        nxt_step = workflow.steps.get(nxt)
        if nxt_step is None:
            continue
        if nxt_step.agent is not None:
            problems.add(
                f"{workflow_where}.steps.{step_id}.routes.{result}",
                f"hard handoff cannot enter agent step {nxt!r}: "
                "the fallback stays model-free",
            )
            continue
        if nxt in path:
            cycle = path[path.index(nxt):] + [nxt]
            problems.add(
                f"{workflow_where}.steps.{step_id}",
                "hard handoff Routes form a cycle: " + " -> ".join(cycle),
            )
            continue
        _visit_handoff_operation(
            problems, workflow_where, workflow, routes, nxt, [*path, nxt], done
        )

def check_soft_handoff_routes(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Every soft Route enters a Reserved hard-only receiver; the receiver's
    failure Routes stay model-free through Runtime Operations.

    From each soft-configured step's `soft-context-threshold` Route the
    target must be a step-local inheriting Route to an agent Reserved Step
    carrying its own hard-only `context-thresholds` policy (all four Step
    Allowance meters come with `reserved: true`). The receiver's hard Route
    is proven by :func:`check_hard_handoff_routes`; here the receiver's
    effective `error` and `limit-exceeded` Routes — the paths taken on
    unavailable history, receiver guard or Admission refusal, reserve and
    Attempt Ceiling exhaustion, provider Context Overflow and invalid reports
    — are traversed like Hard Handoff branches: every reachable Runtime
    Operation outcome routes through operation steps only to an `unfinished`
    or `failed` Workflow End. An agent successor and any reachable cycle are
    refused; a direct permitted Workflow End is valid.

    Runs over the typed ``Workflow`` and its effective Routes.
    """
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    for step_id in sorted(workflow.steps):
        policy = workflow.steps[step_id].context_thresholds
        if policy is None or policy.soft_tokens is None:
            continue
        soft_target = routes.get(step_id, {}).get(SOFT_CONTEXT_RESULT)
        if soft_target is None:
            continue
        route_where = (
            f"{workflow_where}.steps.{step_id}.routes.{SOFT_CONTEXT_RESULT}"
        )
        if soft_target.end is not None:
            problems.add(
                route_where,
                f"{SOFT_CONTEXT_RESULT!r} cannot end `{soft_target.end}`: "
                "the soft Route enters a Reserved receiver step",
            )
            continue
        if not soft_target.inherit_conversation:
            problems.add(
                route_where,
                f"{SOFT_CONTEXT_RESULT!r} must inherit the conversation "
                "(`{step: <id>, inherit-conversation: true}`): the receiver "
                "writes its note from the working history",
            )
            continue
        receiver = soft_target.step
        assert receiver is not None
        receiver_step = workflow.steps.get(receiver)
        if receiver_step is None or receiver_step.agent is None:
            problems.add(
                route_where,
                f"soft handoff cannot enter {receiver!r}: "
                "the receiver is an agent Reserved Step",
            )
            continue
        if not receiver_step.reserved:
            problems.add(
                route_where,
                f"soft handoff cannot enter {receiver!r}: "
                "the receiver is a Reserved Step declaring all four meters",
            )
            continue
        receiver_policy = receiver_step.context_thresholds
        if receiver_policy is None or receiver_policy.soft_tokens is not None:
            problems.add(
                route_where,
                f"soft handoff cannot enter {receiver!r}: "
                "the receiver carries an explicit hard-only "
                "`context-thresholds` policy",
            )
            continue
        receiver_routes = routes.get(receiver, {})
        for result in ("error", "limit-exceeded"):
            target = receiver_routes.get(result)
            if target is None:
                continue
            if target.end is not None:
                continue
            assert target.step is not None
            nxt = target.step
            nxt_step = workflow.steps.get(nxt)
            if nxt_step is None:
                continue
            if nxt_step.agent is not None:
                problems.add(
                    f"{workflow_where}.steps.{receiver}.routes.{result}",
                    f"hard handoff cannot enter agent step {nxt!r}: "
                    "the fallback stays model-free",
                )
                continue
            done: set[str] = set()
            _visit_handoff_operation(
                problems,
                workflow_where,
                workflow,
                routes,
                nxt,
                [receiver, nxt],
                done,
            )

def note_inputs_for(workflow: Workflow) -> dict[str, list[str]]:
    """Where the Round Handoff note input is declared: step id -> item paths.

    Derived purely from the typed ``Workflow``: the single implementation the
    phase-2 note checks read. Item paths enumerate the typed inputs in order,
    which match the file order on every Workflow these checks run on (they
    are skipped where the Workflow already carries faults).
    """
    workflow_where = f"workflows.{workflow.id}"
    note_inputs: dict[str, list[str]] = {}
    for step_id, step in workflow.steps.items():
        if step.agent is None:
            continue
        for index, declared in enumerate(step.agent.inputs):
            if declared.reference == ROUND_HANDOFF_NOTE_REF:
                item_where = (
                    f"{workflow_where}.steps.{step_id}.agent.inputs[{index}]"
                )
                note_inputs.setdefault(step_id, []).append(item_where)
    return note_inputs

def first_agent_steps(
    workflow: Workflow,
    routes: Mapping[str, Mapping[str, RouteTarget]],
) -> set[str]:
    """Every step that can open a Continuation: the first agent step of a path.

    Follows the effective Routes from ``start`` through Runtime Operations,
    stopping each path at its first agent step or Workflow End. Only these
    steps may declare the special ``round-handoff.note`` input: a fresh
    Attempt carries no note, and every Continuation enters through one of
    them.
    """
    first: set[str] = set()
    visited: set[str] = set()
    todo = [workflow.start]
    while todo:
        current = todo.pop()
        if current in visited:
            continue
        visited.add(current)
        step = workflow.steps.get(current)
        if step is None:
            continue
        if step.agent is not None:
            first.add(current)
            continue
        if step.operation is None:
            continue
        for target in routes.get(current, {}).values():
            if target.step is not None and target.step in workflow.steps:
                todo.append(target.step)
    return first

def check_round_handoff_notes(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Accept ``optional: round-handoff.note`` only on possible first agent steps.

    Skipped where the Workflow already carries faults: a broken graph would
    otherwise name innocent declarations. Runs over the typed ``Workflow``.
    """
    note_inputs = note_inputs_for(workflow)
    if not workflow.start or not note_inputs:
        return
    if any(
        fault.path == workflow_where or fault.path.startswith(workflow_where + ".")
        for fault in problems.items
    ):
        return
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    first = first_agent_steps(workflow, routes)
    for step_id in sorted(note_inputs):
        if step_id in first:
            continue
        for item_where in note_inputs[step_id]:
            problems.add(
                item_where,
                f"'{ROUND_HANDOFF_NOTE_REF}' may only be declared on a possible "
                "first agent step reached from `start`",
            )

def check_round_handoff_enablement(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Prove an enabled Workflow can publish and every Continuation reads the note.

    Requires at least one annotated publishing Route when `round-handoff` is
    present, at least one possible first agent step, and the optional note on
    every such step. Skipped where the Workflow already carries faults. Runs
    over the typed ``Workflow``.
    """
    if workflow.round_handoff is None:
        return
    if any(
        fault.path == workflow_where or fault.path.startswith(workflow_where + ".")
        for fault in problems.items
    ):
        return
    annotations = [
        (step_id, result)
        for step_id, step in workflow.steps.items()
        for result, target in workflow.effective_routes(step_id).items()
        if target.round_handoff is not None
    ]
    if not annotations:
        problems.add(
            f"{workflow_where}.round-handoff",
            "an enabled Workflow needs at least one reachable publishing Route "
            "(`round-handoff` on a `pushed`/`no-changes` Route)",
        )
        return
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    if not workflow.start:
        return
    first = first_agent_steps(workflow, routes)
    if not first:
        problems.add(
            f"{workflow_where}.round-handoff",
            "an enabled Workflow needs at least one possible first agent step",
        )
        return
    note_inputs = note_inputs_for(workflow)
    for step_id in sorted(first):
        if step_id not in note_inputs:
            problems.add(
                f"{workflow_where}.steps.{step_id}.agent.inputs",
                f"'{ROUND_HANDOFF_NOTE_REF}' must be declared on every possible "
                "first agent step of an enabled Workflow",
            )
