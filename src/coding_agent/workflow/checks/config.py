"""Top-level configuration orchestration and the skills declaration.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from coding_agent.workflow._fields import (
    described_map,
    section_keys,
    section_required,
)
from coding_agent.workflow.checks.ci_resume import (
    check_ci_resume_enablement,
)
from coding_agent.workflow.checks.core import (
    Problems,
    check_id,
    check_keys,
    check_leaf,
    code_owned_tables,
    mapping_at,
)
from coding_agent.workflow.checks.graph import (
    check_enable_auto_merge_placement,
    check_limit_exceeded_acyclic,
    check_reachability,
    check_relay_notes,
    check_relays,
    check_required_inputs,
)
from coding_agent.workflow.checks.handoff import (
    check_hard_handoff_routes,
    check_round_handoff_enablement,
    check_round_handoff_notes,
    check_soft_handoff_routes,
)
from coding_agent.workflow.checks.limits import (
    check_admission_floor,
    check_limits_arithmetic,
)
from coding_agent.workflow.checks.models import (
    check_model_table,
    validate_models,
    validate_worker,
)
from coding_agent.workflow.checks.pairing import (
    check_jira_gitlab_unsupported,
)
from coding_agent.workflow.checks.refs import (
    validate_target,
    validate_target_v5,
)
from coding_agent.workflow.checks.thresholds import (
    check_step_thresholds,
)
from coding_agent.workflow.checks.tracing import validate_tracing
from coding_agent.workflow.checks.workflows import (
    validate_workflow,
)
from coding_agent.workflow.parser import (
    WorkflowConfigError,
    strict_load_yaml,
)
from coding_agent.workflow.schema import (
    SkillBundleRequirement,
    TargetRepository,
    TargetV5,
    Workflow,
    WorkflowConfiguration,
    normalize_skill_source,
)


def check_graph_compilation(
    problems: Problems,
    config: WorkflowConfiguration,
) -> None:
    """Compile every Workflow's graph without invoking anything (§3).

    Inert: builds each Workflow's LangGraph ``StateGraph`` and compiles it,
    which only wires nodes, routes and end nodes. No step executor runs, so
    no operation, model, tool or credential is invoked or read. A Workflow
    whose graph does not compile is refused naming the Workflow.
    """
    try:
        from coding_agent.runtime.graph.workflow_graph import build_workflow_graph
    except Exception as exc:
        problems.add("(root)", f"workflow graph does not compile: {exc}")
        return
    for workflow_id in sorted(config.workflows):
        try:
            build_workflow_graph(config.workflows[workflow_id])
        except Exception as exc:
            problems.add(
                f"workflows.{workflow_id}",
                f"workflow graph does not compile: {exc}",
            )


# --- Workflow phase 1 --------------------------------------------------------------

# --- `skills` declaration (one more phase, same orchestration) ---------------

ROOT_FIELDS_V4 = frozenset({"version", "target", "models", "worker", "workflows", "skills", "tracing"})
ROOT_REQUIRED_V4 = frozenset({"version", "target", "models", "workflows"})
ROOT_FIELDS_V5 = frozenset({"version", "target", "models", "worker", "workflows", "skills", "tracing"})
ROOT_REQUIRED_V5 = frozenset({"version", "target", "models", "workflows"})
SKILLS_FIELDS = section_keys(SkillBundleRequirement)
"""Allowed `skills` entry keys, derived from its field descriptors."""
SKILLS_REQUIRED = section_required(SkillBundleRequirement)
"""Required `skills` entry keys, derived from its field descriptors."""

UNDECLARED_SKILL_LABEL = "`skills`"
"""How the v3 undeclared-skill refusal names the declaration to check."""




def validate_skills(
    problems: Problems, data: Mapping[str, Any]
) -> tuple[tuple[SkillBundleRequirement, ...] | None, frozenset[str]]:
    """Validate the configuration-wide ``skills`` declaration (SKV3-01–03).

    Returns the parsed entries plus the declared skill names; ``None`` (with
    faults recorded) when the block is unusable. A missing ``skills`` field
    and ``skills: []`` both mean an empty Skill Bundle (SKV3-04, static
    part). Every fault names its YAML path and never echoes a
    credential-bearing source component.
    """
    if "skills" not in data:
        return (), frozenset()
    raw = data["skills"]
    if not isinstance(raw, list):
        problems.add("skills", "'skills' must be a list of {source, include, ref?} entries")
        return None, frozenset()
    parsed: list[SkillBundleRequirement] = []
    seen_sources: dict[str, str] = {}
    seen_names: dict[str, str] = {}
    for index, entry in enumerate(raw):
        where = f"skills[{index}]"
        mapping = check_keys(problems, where, entry, SKILLS_FIELDS, SKILLS_REQUIRED)
        if mapping is None:
            continue
        entry_ok = True
        descs = described_map(SkillBundleRequirement)
        source = check_leaf(problems, mapping, where, descs["source"])
        normalised: str | None = None
        if source is None:
            entry_ok = False
        else:
            try:
                normalised = normalize_skill_source(source)
            except ValueError as exc:
                problems.add(f"{where}.source", str(exc))
                entry_ok = False
        names: list[str] = []
        include_raw = mapping.get("include")
        if not isinstance(include_raw, list) or not include_raw:
            problems.add(
                f"{where}.include", "'include' must be a non-empty list of skill names"
            )
            entry_ok = False
        else:
            for position, name in enumerate(include_raw):
                item_where = f"{where}.include[{position}]"
                if not isinstance(name, str) or not name:
                    problems.add(item_where, "skill name must be a non-empty string")
                    entry_ok = False
                    continue
                first = seen_names.get(name)
                if first is not None:
                    problems.add(
                        item_where,
                        f"skill {name!r} is already declared at {first}",
                    )
                    entry_ok = False
                    continue
                seen_names[name] = item_where
                names.append(name)
        ref = check_leaf(problems, mapping, where, descs["ref"])
        if "ref" in mapping and ref is None:
            entry_ok = False
        if not entry_ok or normalised is None:
            continue
        first_source = seen_sources.get(normalised)
        if first_source is not None:
            problems.add(
                where,
                f"duplicate skill source {normalised!r}: already declared at {first_source}",
            )
            continue
        seen_sources[normalised] = where
        parsed.append(SkillBundleRequirement(source=normalised, include=tuple(names), ref=ref))
    if problems:
        return None, frozenset(seen_names)
    return tuple(parsed), frozenset(seen_names)

def validate_configuration_text(
    text: str,
    source: Path,
    workflow_id: str | None = None,
) -> tuple[WorkflowConfiguration | None, list[WorkflowConfigError]]:
    """Validate already-read configuration text; the file stays unread."""
    problems = Problems()
    try:
        data = strict_load_yaml(text)
    except WorkflowConfigError as exc:
        detail = exc.detail
        if "anchors are not allowed" in detail or "aliases are not allowed" in detail:
            detail = "anchors/aliases are not allowed"
        problems.add(exc.path, detail)
        return None, problems.items
    if not isinstance(data, dict):
        problems.add("(root)", "must be a YAML mapping at the top level")
        return None, problems.items
    version = data.get("version")
    if type(version) is not int or version not in (4, 5):
        problems.add("version", f"unsupported version {version!r}: must be 4 or 5")
        return None, problems.items
    if version == 5:
        check_keys(problems, "", data, ROOT_FIELDS_V5, ROOT_REQUIRED_V5)
    else:
        check_keys(problems, "", data, ROOT_FIELDS_V4, ROOT_REQUIRED_V4)

    base = source.parent.resolve()
    skills, declared_names = validate_skills(problems, data)
    target: TargetRepository | TargetV5 | None
    if version == 5:
        target = validate_target_v5(problems, data, base)
    else:
        target = validate_target(problems, data, base)
    models = validate_models(problems, data)
    worker = validate_worker(problems, data)
    tracing = validate_tracing(problems, data)

    raw_workflows = data.get("workflows")
    workflows_mapping = mapping_at(raw_workflows, "workflows", problems, "'workflows'")
    if workflows_mapping is not None and not workflows_mapping:
        problems.add("workflows", "'workflows' must declare at least one workflow")
        workflows_mapping = None
    # The single read: each Workflow parses exactly once into its typed form.
    # A Workflow that is unusable (its mapping, steps, input or ceiling
    # unusable) yields no typed form; its phase-1 faults stand and phase 2
    # skips it.
    typed_workflows: dict[str, Workflow] = {}
    if workflows_mapping is not None:
        for wid in workflows_mapping:
            if check_id(wid, f"workflows.{wid}", problems, "workflow") is None:
                continue
            typed = validate_workflow(
                problems,
                str(wid),
                workflows_mapping[wid],
                models,
                base,
                declared_names,
                undeclared_skill_label=UNDECLARED_SKILL_LABEL,
            )
            if typed is not None:
                typed_workflows[str(wid)] = typed

    if workflow_id is not None and (
        workflows_mapping is None or workflow_id not in workflows_mapping
    ):
        available = ", ".join(sorted(workflows_mapping)) if workflows_mapping else ""
        problems.add(
            "workflows",
            f"unknown workflow {workflow_id!r}: available: {available}",
        )

    if target is not None and models is not None:
        check_model_table(problems, models, code_owned_tables())

    # Phase 2 proves the graph-wide rules over the typed Workflows. A
    # Workflow the single read refused carries its phase-1 faults already and
    # is skipped here. Every fault names its YAML path; there is no
    # re-parse and no "does not parse" fallback.
    for wid, workflow in typed_workflows.items():
        workflow_where = f"workflows.{wid}"
        # Pairing refusals run first and do not gate the checks below:
        # an unsupported option is named even when another rule also faults.
        check_jira_gitlab_unsupported(problems, workflow_where, workflow, target)
        before = len(problems)
        check_limits_arithmetic(problems, workflow_where, workflow)
        check_step_thresholds(problems, workflow_where, workflow, models)
        check_admission_floor(problems, workflow_where, workflow, models)
        check_reachability(problems, workflow_where, workflow)
        check_limit_exceeded_acyclic(problems, workflow_where, workflow)
        check_enable_auto_merge_placement(problems, workflow_where, workflow)
        check_hard_handoff_routes(problems, workflow_where, workflow)
        check_soft_handoff_routes(problems, workflow_where, workflow)
        if len(problems) != before:
            continue
        check_required_inputs(problems, workflow_where, workflow)
        check_relay_notes(problems, workflow_where, workflow)
        check_round_handoff_notes(problems, workflow_where, workflow)
        check_round_handoff_enablement(problems, workflow_where, workflow)
        check_ci_resume_enablement(problems, workflow_where, workflow)

    # End labels never equal a Selection Label in the same file (§3).
    selection_labels: dict[str, str] = {
        wid: workflow.input.label for wid, workflow in typed_workflows.items()
    }
    if selection_labels:
        claimed = set(selection_labels.values())
        for wid, workflow in typed_workflows.items():
            for outcome, labels in workflow.outcomes.items():
                for label in labels:
                    if label in claimed:
                        owner = next(
                            owner_id
                            for owner_id, owned in selection_labels.items()
                            if owned == label
                        )
                        problems.add(
                            f"workflows.{wid}.outcomes.{outcome}",
                            f"end label {label!r} equals the Selection Label of "
                            f"workflow {owner!r}: the Worker never applies "
                            "a Selection Label",
                        )
    # A Pickup Label never equals a Selection Label or end label (§8).
    pickup_labels: dict[str, str] = {
        wid: workflow.round_handoff.pickup_label
        for wid, workflow in typed_workflows.items()
        if workflow.round_handoff is not None
    }
    if pickup_labels:
        _claimed_selection = set(selection_labels.values())
        for wid, pickup in pickup_labels.items():
            for owner_id, owned in selection_labels.items():
                if pickup == owned:
                    problems.add(
                        f"workflows.{wid}.round-handoff.pickup-label",
                        f"pickup label {pickup!r} equals the Selection Label of "
                        f"workflow {owner_id!r}",
                    )
        for wid, workflow in typed_workflows.items():
            for outcome, labels in workflow.outcomes.items():
                for label in labels:
                    for owner_id, pickup in pickup_labels.items():
                        if label == pickup:
                            problems.add(
                                f"workflows.{wid}.outcomes.{outcome}",
                                f"end label {label!r} equals the Pickup Label of "
                                f"workflow {owner_id!r}",
                            )

    resume_labels: dict[str, str] = {
        wid: workflow.ci_resume.label
        for wid, workflow in typed_workflows.items()
        if workflow.ci_resume is not None
    }
    if resume_labels:
        # A Resume Label never equals a Selection Label or end label (§23).
        for wid, resume in resume_labels.items():
            for owner_id, owned in selection_labels.items():
                if resume == owned:
                    problems.add(
                        f"workflows.{wid}.ci-resume.label",
                        f"resume label {resume!r} equals the Selection Label of "
                        f"workflow {owner_id!r}",
                    )
            for other_wid, other in resume_labels.items():
                if other_wid != wid and resume == other:
                    problems.add(
                        f"workflows.{wid}.ci-resume.label",
                        f"resume label {resume!r} equals the Resume Label of "
                        f"workflow {other_wid!r}",
                    )
        for wid, workflow in typed_workflows.items():
            for outcome, labels in workflow.outcomes.items():
                for label in labels:
                    for owner_id, resume in resume_labels.items():
                        if label == resume:
                            problems.add(
                                f"workflows.{wid}.outcomes.{outcome}",
                                f"end label {label!r} equals the Resume Label of "
                                f"workflow {owner_id!r}: only the runtime applies "
                                "a Resume Label",
                            )
        # A Resume Label never equals a Pickup or Relay Label, nor an own filter.
        pickup_labels_all: dict[str, str] = {
            wid: workflow.round_handoff.pickup_label
            for wid, workflow in typed_workflows.items()
            if workflow.round_handoff is not None
        }
        relay_labels_all: dict[str, str] = {
            wid: workflow.input.relay_label
            for wid, workflow in typed_workflows.items()
            if workflow.input.relay_label is not None
        }
        for wid, resume in resume_labels.items():
            for owner_id, pickup in pickup_labels_all.items():
                if resume == pickup:
                    problems.add(
                        f"workflows.{wid}.ci-resume.label",
                        f"resume label {resume!r} equals the Pickup Label of "
                        f"workflow {owner_id!r}",
                    )
            for owner_id, relay_label in relay_labels_all.items():
                if resume == relay_label:
                    problems.add(
                        f"workflows.{wid}.ci-resume.label",
                        f"resume label {resume!r} equals the Relay Label of "
                        f"workflow {owner_id!r}",
                    )
            workflow = typed_workflows[wid]
            for field_name in ("require_all", "require_any", "exclude"):
                entries = getattr(workflow.input, field_name)
                if resume in entries:
                    problems.add(
                        f"workflows.{wid}.ci-resume.label",
                        f"resume label {resume!r} cannot also be a filter",
                    )

    check_relays(problems, typed_workflows)

    if problems or target is None or models is None or worker is None:
        return None, problems.items
    if workflows_mapping is None or skills is None:
        return None, problems.items
    config = WorkflowConfiguration(
        version=version,
        target=target,
        models=models,
        worker=worker,
        workflows=typed_workflows,
        skills=skills,
        source=source,
        tracing=tracing,
    )
    check_graph_compilation(problems, config)
    if problems:
        return None, problems.items
    return config, []
