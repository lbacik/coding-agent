"""Workflow-level validation: defaults and the single read (phase 1).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from coding_agent.workflow._fields import (
    described_map,
)
from coding_agent.workflow.checks.ci_resume import (
    validate_ci_resume_enablement,
)
from coding_agent.workflow.checks.core import (
    DEFAULTS_FIELDS,
    ID_RE,
    WORKFLOW_FIELDS,
    WORKFLOW_REQUIRED,
    Problems,
    check_id,
    check_keys,
    check_leaf,
    mapping_at,
)
from coding_agent.workflow.checks.handoff import (
    validate_round_handoff_enablement,
)
from coding_agent.workflow.checks.inputs import (
    validate_ceiling,
    validate_input,
    validate_outcomes,
)
from coding_agent.workflow.checks.refs import (
    check_ref,
    parse_route_target,
)
from coding_agent.workflow.checks.steps import (
    validate_step,
)
from coding_agent.workflow.schema import (
    DEFAULT_MAX_PARALLEL_SUBAGENTS,
    RESERVED_RESULTS,
    RUNTIME_ONLY_OUTCOMES,
    YAML_ENDS,
    CiResumeConfig,
    ModelDecl,
    RoundHandoffConfig,
    RouteTarget,
    Workflow,
    WorkflowStep,
)


def validate_defaults(
    problems: Problems,
    workflow_where: str,
    raw: Any,
    steps_raw: Mapping[str, Any] | None,
) -> tuple[int | None, dict[str, RouteTarget]]:
    if raw is None:
        return 1, {}
    mapping = check_keys(problems, f"{workflow_where}.defaults", raw, DEFAULTS_FIELDS)
    if mapping is None:
        return None, {}
    if isinstance(raw, dict) and "limits" in raw:
        problems.add(f"{workflow_where}.defaults", "there is no `defaults.limits`")
    workflow_descs = described_map(Workflow)
    max_executions = check_leaf(
        problems, mapping, f"{workflow_where}.defaults", workflow_descs["defaults.max-executions"]
    )
    if "max-executions" not in mapping:
        max_executions = 1
    routes: dict[str, RouteTarget] = {}
    defaults_routes = mapping.get("routes") or {}
    defaults_mapping = mapping_at(
        defaults_routes, f"{workflow_where}.defaults.routes", problems, "'routes'"
    )
    if defaults_mapping is not None:
        for key, target in defaults_mapping.items():
            if key not in RESERVED_RESULTS:
                problems.add(
                    f"{workflow_where}.defaults.routes.{key}",
                    "defaults may route only runtime-reserved results "
                    "(`error`, `limit-exceeded`)",
                )
                continue
            if isinstance(target, dict) and "round-handoff" in target:
                problems.add(
                    f"{workflow_where}.defaults.routes.{key}",
                    "defaults.routes holds scalar step ids and Workflow Ends only",
                )
                continue
            parsed = parse_route_target(
                problems, f"{workflow_where}.defaults.routes.{key}", target
            )
            if parsed is None:
                continue
            if parsed.step is not None and isinstance(target, dict):
                problems.add(
                    f"{workflow_where}.defaults.routes.{key}",
                    "defaults.routes holds scalar step ids and Workflow Ends only",
                )
                continue
            if parsed.inherit_conversation:
                problems.add(
                    f"{workflow_where}.defaults.routes.{key}",
                    "defaults.routes holds scalar step ids and Workflow Ends only",
                )
                continue
            if parsed.end is not None:
                category = parsed.end
                if category in RUNTIME_ONLY_OUTCOMES:
                    problems.add(
                        f"{workflow_where}.defaults.routes.{key}",
                        f"`{category}` is a runtime-only Terminal Outcome "
                        "and cannot be selected",
                    )
                    continue
                if category not in YAML_ENDS:
                    problems.add(
                        f"{workflow_where}.defaults.routes.{key}",
                        f"unknown end category {category!r}",
                    )
                    continue
                if not YAML_ENDS[category]:
                    problems.add(
                        f"{workflow_where}.defaults.routes.{key}",
                        f"runtime-reserved {key!r} cannot route directly to `{category}`",
                    )
                    continue
            elif (
                parsed.step is not None
                and steps_raw is not None
                and parsed.step not in steps_raw
            ):
                    problems.add(
                        f"{workflow_where}.defaults.routes.{key}",
                        f"unknown target {parsed.step!r}",
                    )
                    continue
            routes[key] = parsed
    return max_executions, routes

def validate_workflow(
    problems: Problems,
    workflow_id: str,
    workflow_raw: Any,
    models: Mapping[str, ModelDecl] | None,
    base: Path,
    bundle_names: frozenset[str],
    *,
    undeclared_skill_label: str | None = None,
) -> Workflow | None:
    """Validate one Workflow and read its typed form: the single read (§2.2, §3).

    Shape-only parsing directly into the typed ``Workflow``: the input, the
    ceiling, outcomes, round-handoff enablement, ``defaults`` and every step
    each parse exactly once here. Every fault names its YAML path. Returns the
    typed ``Workflow``, or ``None`` where it is unusable — the mapping, the
    steps, the input or the ceiling unusable (a fault is recorded; phase 2
    skips that Workflow). Steps are always validated for their own faults
    before that gating, so no phase-1 fault is lost.
    """
    workflow_where = f"workflows.{workflow_id}"
    mapping = check_keys(
        problems, workflow_where, workflow_raw, WORKFLOW_FIELDS, WORKFLOW_REQUIRED
    )
    if mapping is None:
        return None
    if models is not None and mapping.get("model") not in models:
        problems.add(
            f"{workflow_where}.model",
            f"unknown model {mapping.get('model')!r}: "
            f"available: {', '.join(sorted(models))}",
        )
    model_raw = mapping.get("model")
    model = model_raw if isinstance(model_raw, str) else ""
    input_decl = validate_input(problems, workflow_where, mapping.get("input"))
    input_type = input_decl.type if input_decl is not None else None
    ceiling = validate_ceiling(problems, workflow_where, mapping.get("limits"))
    max_parallel_raw = check_leaf(
        problems,
        mapping,
        workflow_where,
        described_map(Workflow)["max-parallel-subagents"],
    )
    max_parallel = (
        int(max_parallel_raw)
        if isinstance(max_parallel_raw, int) and not isinstance(max_parallel_raw, bool)
        else DEFAULT_MAX_PARALLEL_SUBAGENTS
    )
    outcomes, relays, relay_max_rounds, relay_notes = validate_outcomes(
        problems, workflow_where, mapping.get("outcomes")
    )
    enabled: tuple[str, int] | None = None
    if "round-handoff" in mapping:
        enabled = validate_round_handoff_enablement(
            problems, workflow_where, mapping.get("round-handoff"), input_type
        )
        if enabled is not None and input_decl is not None:
            pickup_label, _ = enabled
            raw_input = mapping.get("input")
            if isinstance(raw_input, dict):
                for field_name in ("require-all", "require-any", "exclude"):
                    entries = raw_input.get(field_name) or []
                    if isinstance(entries, list) and pickup_label in entries:
                        problems.add(
                            f"{workflow_where}.input.{field_name}",
                            f"the Pickup Label {pickup_label!r} cannot also be a filter",
                        )

    resume: tuple[str, int, str] | None = None
    if "ci-resume" in mapping:
        resume = validate_ci_resume_enablement(
            problems, workflow_where, mapping.get("ci-resume"), input_type
        )
        if resume is not None and input_decl is not None:
            resume_label, _, _ = resume
            raw_input = mapping.get("input")
            if isinstance(raw_input, dict):
                for field_name in ("require-all", "require-any", "exclude"):
                    entries = raw_input.get(field_name) or []
                    if isinstance(entries, list) and resume_label in entries:
                        problems.add(
                            f"{workflow_where}.input.{field_name}",
                            f"the Resume Label {resume_label!r} cannot also be a filter",
                        )

    steps_raw = mapping.get("steps")
    if not isinstance(steps_raw, dict) or not steps_raw:
        problems.add(f"{workflow_where}.steps", "a mapping of step id -> step is required")
        return None
    for step_id in steps_raw:
        if check_id(step_id, f"{workflow_where}.steps.{step_id}", problems, "step") is None:
            continue
        if step_id == "input":
            problems.add(
                f"{workflow_where}.steps.{step_id}",
                "'input' is reserved for the `input.comments`, "
                "`input.linked-issue` and `input.linked-issue.comments` "
                "declared inputs and cannot be a step id",
            )
            continue
        if step_id == "relay":
            problems.add(
                f"{workflow_where}.steps.{step_id}",
                "'relay' is reserved for the `relay.note` declared input "
                "and cannot be a step id",
            )
            continue
    start_raw = mapping.get("start")
    if start_raw not in steps_raw:
        problems.add(f"{workflow_where}.start", f"{start_raw!r} is not a step id")
        start = ""
    else:
        start = str(start_raw)

    defaults_max, defaults_routes = validate_defaults(
        problems, workflow_where, mapping.get("defaults"), steps_raw
    )

    typed_steps: dict[str, WorkflowStep] = {}
    for step_id, step_raw in steps_raw.items():
        if not isinstance(step_id, str) or ID_RE.fullmatch(step_id) is None:
            continue
        if step_id in ("input", "relay"):
            continue
        typed = validate_step(
            problems,
            workflow_where,
            step_id,
            step_raw,
            steps_raw,
            input_type,
            defaults_max,
            defaults_routes,
            base,
            bundle_names,
            undeclared_skill_label=undeclared_skill_label,
            models=models,
            relay_label=(
                input_decl.relay_label if input_decl is not None else None
            ),
        )
        if typed is not None:
            typed_steps[str(step_id)] = typed

    # A Relay `note` names a `document` field of this Workflow (§22): the
    # reference resolves against the raw steps like an operation body.
    for note_outcome, note_ref in sorted(relay_notes.items()):
        check_ref(
            problems,
            f"{workflow_where}.outcomes.{note_outcome}.relay.note",
            steps_raw,
            note_ref,
            document_only=True,
        )

    ci_exclude: tuple[str, ...] = ()
    if "ci" in mapping:
        raw_ci = mapping.get("ci")
        if not isinstance(raw_ci, dict):
            problems.add(
                f"{workflow_where}.ci",
                "`ci` is a mapping with an optional `exclude` list of check names",
            )
        else:
            allowed = {"exclude"}
            for key in raw_ci:
                if key not in allowed:
                    problems.add(
                        f"{workflow_where}.ci.{key}",
                        f"unknown `ci` key {key!r} (only `exclude`)",
                    )
            raw_exclude = raw_ci.get("exclude", [])
            if raw_exclude is None:
                raw_exclude = []
            if not isinstance(raw_exclude, list) or not all(
                isinstance(entry, str) and entry for entry in raw_exclude
            ):
                problems.add(
                    f"{workflow_where}.ci.exclude",
                    "`ci.exclude` is a list of non-empty check names",
                )
            elif input_type is not None and input_type != "pull-request":
                problems.add(
                    f"{workflow_where}.ci",
                    "`ci` applies only to pull-request Workflows",
                )
            else:
                ci_exclude = tuple(raw_exclude)

    if input_decl is None or ceiling is None:
        return None
    ci_resume: CiResumeConfig | None = None
    if resume is not None:
        resume_label, resume_limit, resume_entry = resume
        ci_resume = CiResumeConfig(
            max_resumes=resume_limit,
            label=resume_label,
            entry=resume_entry,
        )
    round_handoff: RoundHandoffConfig | None = None
    if enabled is not None:
        pickup_label, limit = enabled
        round_handoff = RoundHandoffConfig(
            max_automatic_pickups=limit,
            pickup_label=pickup_label,
        )
    return Workflow(
        id=workflow_id,
        model=model,
        input=input_decl,
        ceiling=ceiling,
        max_parallel_subagents=max_parallel,
        outcomes=outcomes,
        relays=relays,
        relay_max_rounds=relay_max_rounds,
        relay_notes=relay_notes,
        start=start,
        defaults_max_executions=(
            defaults_max
            if isinstance(defaults_max, int) and not isinstance(defaults_max, bool)
            else 1
        ),
        defaults_routes=defaults_routes,
        round_handoff=round_handoff,
        ci_exclude=ci_exclude,
        ci_resume=ci_resume,
        steps=typed_steps,
    )


# --- Workflow phase 2: limits, graph, required inputs ------------------------------
