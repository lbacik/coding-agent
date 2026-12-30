"""Cross-step graph checks over the typed Workflows (phase 2).
"""

from __future__ import annotations

from collections.abc import Mapping

from coding_agent.workflow.checks.core import (
    Problems,
)
from coding_agent.workflow.checks.refs import (
    parse_ref,
)
from coding_agent.workflow.schema import (
    INPUT_COMMENTS_REF,
    INPUT_LINKED_ISSUE_COMMENTS_REF,
    INPUT_LINKED_ISSUE_REF,
    RELAY_NOTE_REF,
    ROUND_HANDOFF_NOTE_REF,
    RouteTarget,
    Workflow,
    WorkflowStep,
)


def must_analysis(
    start: str,
    steps: Mapping[str, WorkflowStep],
    routes: Mapping[str, Mapping[str, RouteTarget]],
) -> dict[str, dict[str, set[str]]]:
    """Entry facts: possible latest results of each step when `start` is entered.

    A refusal edge implies the refused step has already run, so the analysis
    never treats that step's latest result as absent on that edge (§3).
    """
    absent = "<absent>"
    entry: dict[str, dict[str, set[str]]] = {
        start: {name: {absent} for name in steps}
    }
    work = [start]
    while work:
        current = work.pop()
        state = entry[current]
        outgoing: list[tuple[str, dict[str, set[str]]]] = []
        for result, target in routes.get(current, {}).items():
            if target.step is not None:
                outgoing.append((target.step, {**state, current: {result}}))
        limit_target = routes.get(current, {}).get("limit-exceeded")
        prior = state.get(current, {absent}) - {absent}
        if limit_target is not None and limit_target.step is not None and prior:
            outgoing.append((limit_target.step, {**state, current: set(prior)}))
        for target_step, outcome in outgoing:
            existing = entry.get(target_step)
            if existing is None:
                entry[target_step] = {name: set(values) for name, values in outcome.items()}
                work.append(target_step)
            else:
                changed = False
                for name, values in outcome.items():
                    if not values <= existing[name]:
                        existing[name] |= values
                        changed = True
                if changed:
                    work.append(target_step)
    return entry

def check_reachability(
    problems: Problems, workflow_where: str, workflow: Workflow
) -> None:
    """Every step is reachable from `start` over the effective Routes (§3).

    Runs over the typed ``Workflow``: the shared ``effective_routes``
    implementation supplies the step's Routes after ``defaults.routes``.
    """
    if not workflow.start:
        return
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    seen: set[str] = set()
    todo = [workflow.start]
    while todo:
        step = todo.pop()
        if step in seen:
            continue
        seen.add(step)
        for target in routes.get(step, {}).values():
            if target.step is not None:
                todo.append(target.step)
    for step_id in routes:
        if step_id not in seen:
            problems.add(
                f"{workflow_where}.steps.{step_id}", "unreachable from `start`"
            )

def check_limit_exceeded_acyclic(
    problems: Problems, workflow_where: str, workflow: Workflow
) -> None:
    """The `limit-exceeded` Routes form no cycle (§3).

    Runs over the typed ``Workflow`` and its effective Routes.
    """
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    for step_id, route in routes.items():
        chain = [step_id]
        target = route.get("limit-exceeded")
        current = target.step if target is not None else None
        while isinstance(current, str):
            if current in chain:
                cycle = chain[chain.index(current):] + [current]
                problems.add(
                    f"{workflow_where}.steps.{step_id}",
                    "`limit-exceeded` Routes form a cycle: " + " -> ".join(cycle),
                )
                break
            chain.append(current)
            nxt = routes.get(current, {}).get("limit-exceeded")
            current = nxt.step if nxt is not None else None

def check_enable_auto_merge_placement(
    problems: Problems, workflow_where: str, workflow: Workflow
) -> None:
    """Refuse `enable-auto-merge` without a ready pull request to act on (§10.9).

    GitHub rejects auto-merge on drafts, so an `issue` Workflow
    `enable-auto-merge` step is refused at `config validate` where the
    Workflow holds no non-draft `open-pull-request` step: a draft-only (or
    PR-less) Workflow can never enable auto-merge. A `pull-request`
    Workflow acts on its Input pull request, so no `open-pull-request`
    step is needed. The runtime re-checks draft state live before the
    write and reports `unavailable` there instead.
    """
    enabling = sorted(
        step_id
        for step_id, step in workflow.steps.items()
        if step.operation == "enable-auto-merge"
    )
    if not enabling:
        return
    if workflow.input.type == "pull-request":
        return
    ready = any(
        step.operation == "open-pull-request" and step.with_draft is not True
        for step in workflow.steps.values()
    )
    if ready:
        return
    for step_id in enabling:
        problems.add(
            f"{workflow_where}.steps.{step_id}.operation",
            "`enable-auto-merge` needs a non-draft `open-pull-request` step "
            "in the same Workflow (GitHub rejects auto-merge on drafts)",
        )

def _resolve_required_ref(
    workflow: Workflow, ref: str
) -> tuple[str, str, str | None] | None:
    """Re-resolve a declared required input against the typed ``Workflow``.

    Phase 1 already proved every reference with :func:`check_ref`; phase 2
    re-derives the ``(step, result, field)`` triple purely from the typed
    model so the required-input proof shares the single read. ``None`` where
    the reference no longer resolves (its phase-1 fault stands alone, with no
    cascading proof fault).
    """
    parsed = parse_ref(ref)
    if parsed is None:
        return None
    named, result, field_name = parsed
    target = workflow.steps.get(named)
    if target is None:
        return None
    if result == "facts":
        return parsed
    if target.agent is None:
        return None
    fields = target.agent.results.get(result)
    if fields is None or field_name not in fields:
        return None
    return parsed

def required_inputs_for(
    workflow: Workflow,
) -> dict[str, list[tuple[str, tuple[str, str, str | None]]]]:
    """Every required declared input by step: ``(reference, parsed)`` (§2.5).

    Agent ``inputs`` that are required (neither the always-present
    ``input.comments`` nor the note input constrain a path), plus each
    operation ``with.body``. The single implementation the phase-2 proof
    reads from the typed ``Workflow``.
    """
    resolved: dict[str, list[tuple[str, tuple[str, str, str | None]]]] = {}
    for step_id, step in workflow.steps.items():
        required: list[tuple[str, tuple[str, str, str | None]]] = []
        if step.agent is not None:
            for declared in step.agent.inputs:
                if declared.optional:
                    continue
                if declared.reference in (
                    ROUND_HANDOFF_NOTE_REF,
                    RELAY_NOTE_REF,
                    INPUT_COMMENTS_REF,
                    INPUT_LINKED_ISSUE_REF,
                    INPUT_LINKED_ISSUE_COMMENTS_REF,
                ):
                    continue
                parsed = _resolve_required_ref(workflow, declared.reference)
                if parsed is not None:
                    required.append((declared.reference, parsed))
        if step.with_body is not None:
            parsed = _resolve_required_ref(workflow, step.with_body)
            if parsed is not None:
                required.append((step.with_body, parsed))
        for target in step.routes.values():
            annotation = target.round_handoff
            if annotation is not None and annotation.kind == "ai-assisted":
                assert annotation.note is not None
                parsed = _resolve_required_ref(workflow, annotation.note)
                if parsed is not None:
                    required.append((annotation.note, parsed))
        if required:
            resolved[step_id] = required
    return resolved

def check_required_inputs(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Every required declared input is proven on every path to its step (§3).

    Runs over the typed ``Workflow``: the required inputs resolve from the
    single read, and the entry facts flow over the effective Routes.
    """
    if not workflow.start:
        return
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    entry = must_analysis(workflow.start, workflow.steps, routes)
    for step_id, required in required_inputs_for(workflow).items():
        for ref, (named, result, field) in required:
            got = entry.get(step_id, {}).get(named, {"<absent>"})
            if result == "facts":
                if "<absent>" in got:
                    problems.add(
                        f"{workflow_where}.steps.{step_id}",
                        f"required input {ref!r} is not proven: {named!r} may be "
                        "absent on some path; declare it optional",
                    )
            elif got != {result}:
                problems.add(
                    f"{workflow_where}.steps.{step_id}",
                    f"required input {ref!r} is not proven: latest {named!r} "
                    f"may be {sorted(got)}; declare it optional",
                )

def check_relay_notes(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
) -> None:
    """Every declared Relay note is proven on every path to its End (§22, §3).

    The proof is the required-input proof (§3) aimed at an End instead of
    a step: for each Route whose target is the note's outcome, the named
    step's latest result when that Route is taken — the Route's own
    result where the ending step is the named step, else the entry facts
    the must-analysis computed for the ending step — must be exactly the
    note's result. A `note` is declared only by a `pull-request` sender
    (#895). Skipped where the Workflow already carries faults: a broken
    graph would otherwise name innocent declarations.
    """
    if not workflow.relay_notes or not workflow.start:
        return
    if any(
        fault.path == workflow_where or fault.path.startswith(workflow_where + ".")
        for fault in problems.items
    ):
        return
    routes = {sid: workflow.effective_routes(sid) for sid in workflow.steps}
    entry = must_analysis(workflow.start, workflow.steps, routes)
    for outcome, ref in sorted(workflow.relay_notes.items()):
        where = f"{workflow_where}.outcomes.{outcome}.relay.note"
        if workflow.input.type != "pull-request":
            problems.add(
                where,
                f"`note` {ref!r} is available only on a Relay from a "
                "`pull-request` Workflow, not an `issue` Workflow",
            )
            continue
        parsed = _resolve_required_ref(workflow, ref)
        if parsed is None:
            continue
        named, result, _field = parsed
        endings = [
            (sid, res)
            for sid, step_routes in routes.items()
            for res, target in step_routes.items()
            if target.end == outcome
        ]
        if not endings:
            problems.add(
                where,
                f"relay note {ref!r} is not proven: no path reaches "
                f"end {outcome!r}",
            )
            continue
        for sid, res in endings:
            got = (
                {res}
                if named == sid
                else entry.get(sid, {}).get(named, {"<absent>"})
            )
            if got != {result}:
                problems.add(
                    where,
                    f"relay note {ref!r} is not proven: latest {named!r} "
                    f"may be {sorted(got)} on a path through step {sid!r} "
                    f"result {res!r} to end {outcome!r}",
                )

def _relay_cycle(relays: Mapping[str, set[str]]) -> list[str] | None:
    """One Relay cycle as ``[a, b, ..., a]``, or ``None`` where acyclic (§22)."""
    done: set[str] = set()

    def visit(node: str, path: list[str]) -> list[str] | None:
        if node in path:
            return [*path[path.index(node):], node]
        if node in done:
            return None
        for nxt in sorted(relays.get(node, ())):
            found = visit(nxt, [*path, node])
            if found is not None:
                return found
        done.add(node)
        return None

    for start in sorted(relays):
        found = visit(start, [])
        if found is not None:
            return found
    return None

def _relay_cycle_through(
    relays: Mapping[str, set[str]], start: str
) -> list[str] | None:
    """One Relay cycle through ``start`` as ``[start, ..., start]``, or ``None``."""

    def visit(node: str, path: list[str]) -> list[str] | None:
        if node == start:
            return [*path, start] if path else None
        if node in path:
            return None
        for nxt in sorted(relays.get(node, ())):
            found = visit(nxt, [*path, node])
            if found is not None:
                return found
        return None

    for nxt in sorted(relays.get(start, ())):
        found = visit(nxt, [start])
        if found is not None:
            return found
    return None

def check_relays(problems: Problems, workflows: Mapping[str, Workflow]) -> None:
    """Prove the Relay declarations of one file (§3, §22).

    Per declaration: the target exists, is not the sender, declares
    ``input.relay-label``; the sender is an ``issue`` Workflow and the
    receiver is an ``issue`` or ``pull-request`` Workflow, or the sender
    is a ``pull-request`` Workflow and the receiver is a
    ``pull-request`` Workflow (the cross-input edges are
    ``issue`` -> ``pull-request`` only that way; a ``pull-request``
    sender to an ``issue`` receiver is refused); ``relay`` on
    ``unfinished`` is refused under Round Handoff and under CI Resume
    (both would claim the same ending). Per file:
    every Relay cycle contains at least one edge declaring ``max-rounds``
    (a self-Relay never does), a cycle containing an ``issue`` Workflow
    stays refused, and every Relay Label is distinct from every
    Selection Label, end label, Pickup Label, other Relay Label and the
    receiver's own filters.
    """
    graph: dict[str, set[str]] = {}
    unbounded_graph: dict[str, set[str]] = {}
    for wid, workflow in workflows.items():
        for outcome, target in workflow.relays.items():
            where = f"workflows.{wid}.outcomes.{outcome}.relay"
            receiver = workflows.get(target)
            if target == wid:
                problems.add(
                    where, f"workflow {wid!r} cannot relay to itself (cycle {wid} -> {wid})"
                )
                continue
            if receiver is None:
                problems.add(where, f"unknown relay target workflow {target!r}")
                continue
            if (
                workflow.input.type == "pull-request"
                and receiver.input.type != "pull-request"
            ):
                problems.add(
                    where,
                    "`relay` from a pull-request Workflow applies only "
                    "to pull-request Workflows (receiver)",
                )
            if receiver.input.type not in ("issue", "pull-request"):
                problems.add(
                    where,
                    f"relay target {target!r} is not an issue or pull-request Workflow",
                )
            if receiver.input.relay_label is None:
                problems.add(
                    where,
                    f"relay target {target!r} declares no `input.relay-label`",
                )
            if outcome == "unfinished" and workflow.round_handoff is not None:
                problems.add(
                    where,
                    "`relay` on `unfinished` is refused in a Workflow with "
                    "Round Handoff enabled",
                )
            if outcome == "unfinished" and workflow.ci_resume is not None:
                problems.add(
                    where,
                    "`relay` on `unfinished` is refused in a Workflow with "
                    "CI Resume enabled",
                )
            graph.setdefault(wid, set()).add(target)
            if outcome not in workflow.relay_max_rounds:
                unbounded_graph.setdefault(wid, set()).add(target)
    issue_cycle: list[str] | None = None
    for wid in sorted(workflows):
        if workflows[wid].input.type == "issue":
            issue_cycle = _relay_cycle_through(graph, wid)
            if issue_cycle is not None:
                break
    if issue_cycle is not None:
        problems.add(
            f"workflows.{issue_cycle[0]}.outcomes",
            "Relay cycle: "
            + " -> ".join(issue_cycle)
            + ": a cycle containing an `issue` Workflow stays refused",
        )
    cycle = _relay_cycle(unbounded_graph)
    if cycle is not None:
        problems.add(
            f"workflows.{cycle[0]}.outcomes",
            "Relay cycle: "
            + " -> ".join(cycle)
            + ": no edge in the cycle declares `max-rounds`; declare a "
            "positive `max-rounds` on at least one relay edge of the cycle",
        )

    relay_labels = {
        wid: workflow.input.relay_label
        for wid, workflow in workflows.items()
        if workflow.input.relay_label is not None
    }
    if not relay_labels:
        return
    selection = {wid: w.input.label for wid, w in workflows.items()}
    pickups = {
        wid: w.round_handoff.pickup_label
        for wid, w in workflows.items()
        if w.round_handoff is not None
    }
    seen: dict[str, str] = {}
    for wid, label in relay_labels.items():
        where = f"workflows.{wid}.input.relay-label"
        if label in seen:
            problems.add(
                where,
                f"the Relay Label {label!r} equals the Relay Label of "
                f"workflow {seen[label]!r}",
            )
        seen.setdefault(label, wid)
        for owner, owned in selection.items():
            if owned == label:
                problems.add(
                    where,
                    f"the Relay Label {label!r} equals the Selection Label of "
                    f"workflow {owner!r}",
                )
        for owner, owned in pickups.items():
            if owned == label:
                problems.add(
                    where,
                    f"the Relay Label {label!r} equals the Pickup Label of "
                    f"workflow {owner!r}",
                )
    for wid, workflow in workflows.items():
        for outcome, labels in workflow.outcomes.items():
            for label in labels:
                for owner, owned in relay_labels.items():
                    if label == owned:
                        problems.add(
                            f"workflows.{wid}.outcomes.{outcome}",
                            f"end label {label!r} equals the Relay Label of "
                            f"workflow {owner!r}: only the runtime applies "
                            "a Relay Label",
                        )
