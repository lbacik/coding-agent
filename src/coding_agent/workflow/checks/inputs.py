"""Workflow input, Attempt ceiling, outcomes and agent parts (phase 1).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from coding_agent.workflow._fields import (
    described_map,
    descriptors,
)
from coding_agent.workflow.checks.core import (
    ADVISOR_FIELDS,
    CEILING_FIELDS,
    CEILING_REQUIRED,
    INPUT_FIELDS,
    INPUT_REQUIRED,
    Problems,
    check_keys,
    check_leaf,
    check_leaves,
    mapping_at,
    str_list_at,
)
from coding_agent.workflow.checks.refs import (
    check_ref,
)
from coding_agent.workflow.prompt_files import (
    PromptFileError,
    read_prompt_text,
)
from coding_agent.workflow.schema import (
    ALL_OUTCOMES,
    ALWAYS_PRESENT_TOOLS,
    CI_RESULTS,
    INPUT_COMMENTS_REF,
    INPUT_DRAFTS,
    INPUT_LINKED_ISSUE_COMMENTS_REF,
    INPUT_LINKED_ISSUE_REF,
    INPUT_TYPES,
    RELAY_NOTE_REF,
    ROUND_HANDOFF_NOTE_REF,
    TOOL_GROUPS,
    YAML_ENDS,
    Advisor,
    AttemptCeiling,
    InputDecl,
    InputRef,
    Instruction,
    ModelDecl,
)

# --- Workflow phase 1 --------------------------------------------------------------


def validate_input(
    problems: Problems, workflow_where: str, raw: Any
) -> InputDecl | None:
    """Validate one Workflow's input selector and read its typed form (§2.2, §5).

    Shape-only parsing directly into the typed ``InputDecl``: the single parse
    of the input block. Every fault names its YAML path. Returns the typed
    input, or ``None`` where it is unusable (a fault is recorded).
    """
    input_where = f"{workflow_where}.input"
    mapping = check_keys(problems, input_where, raw, INPUT_FIELDS, INPUT_REQUIRED)
    if mapping is None:
        return None
    descs = described_map(InputDecl)
    # `type` is a `custom` leaf: its closed-membership check stays
    # hand-written here (in today's position). The generic leaves go through
    # the descriptor pass.
    input_type = mapping.get("type")
    if input_type not in INPUT_TYPES:
        problems.add(
            f"{workflow_where}.input.type",
            "must be `issue` or `pull-request` (exactly one input type per Workflow)",
        )
        input_type = None
    label = check_leaf(problems, mapping, input_where, descs["label"])
    filters: dict[str, tuple[str, ...]] = {}
    for field_name in ("require-all", "require-any", "exclude"):
        entries = check_leaf(problems, mapping, input_where, descs[field_name])
        filters[field_name] = tuple(entries) if entries is not None else ()
        if entries is not None and label is not None and label in entries:
            problems.add(
                f"{workflow_where}.input.{field_name}",
                f"the Selection Label {label!r} cannot also be a filter",
            )
    drafts: str | None = None
    if "drafts" in mapping:
        raw_drafts = mapping["drafts"]
        if raw_drafts not in INPUT_DRAFTS:
            problems.add(
                f"{workflow_where}.input.drafts", "`drafts` is `include` or `exclude`"
            )
        elif input_type is not None and input_type != "pull-request":
            problems.add(
                f"{workflow_where}.input.drafts",
                "`drafts` applies only to pull-request inputs",
            )
        else:
            drafts = raw_drafts
    skip = check_leaf(problems, mapping, input_where, descs["skip-open-agent-pr"])
    if skip is not None and input_type is not None and input_type != "issue":
        problems.add(
            f"{workflow_where}.input.skip-open-agent-pr",
            "`skip-open-agent-pr` applies only to issue inputs",
        )
        skip = None
    description_blockers = check_leaf(
        problems, mapping, input_where, descs["description-blockers"]
    )
    if (
        description_blockers is not None
        and input_type is not None
        and input_type != "issue"
    ):
        problems.add(
            f"{workflow_where}.input.description-blockers",
            "`description-blockers` applies only to issue inputs",
        )
        description_blockers = None
    relay_label = check_leaf(problems, mapping, input_where, descs["relay-label"])
    if (
        relay_label is not None
        and input_type is not None
        and input_type not in ("issue", "pull-request")
    ):
        problems.add(
            f"{workflow_where}.input.relay-label",
            "`relay-label` applies only to issue or pull-request inputs",
        )
        relay_label = None
    if relay_label is not None and label is not None:
        if relay_label == label:
            problems.add(
                f"{workflow_where}.input.relay-label",
                f"the Relay Label {relay_label!r} equals the Selection Label",
            )
        for field_name in ("require-all", "require-any", "exclude"):
            if relay_label in filters[field_name]:
                problems.add(
                    f"{workflow_where}.input.{field_name}",
                    f"the Relay Label {relay_label!r} cannot also be a filter",
                )
    ci_status: tuple[str, ...] | None = None
    if "ci-status" in mapping:
        raw_ci = mapping["ci-status"]
        if not isinstance(raw_ci, list) or not raw_ci or not all(
            isinstance(entry, str) for entry in raw_ci
        ):
            problems.add(
                f"{workflow_where}.input.ci-status",
                "`ci-status` is a non-empty list of CI Status results "
                "(`red`, `green`, `pending`, `none`)",
            )
        elif any(entry not in CI_RESULTS for entry in raw_ci):
            problems.add(
                f"{workflow_where}.input.ci-status",
                "`ci-status` entries are `red`, `green`, `pending` or `none`",
            )
        elif input_type is not None and input_type != "pull-request":
            problems.add(
                f"{workflow_where}.input.ci-status",
                "`ci-status` applies only to pull-request inputs",
            )
        else:
            ci_status = tuple(raw_ci)
    if not isinstance(input_type, str):
        input_type = None
    if input_type is None or label is None:
        return None
    return InputDecl(
        type=input_type,
        label=label,
        require_all=filters["require-all"],
        require_any=filters["require-any"],
        exclude=filters["exclude"],
        drafts=drafts,
        skip_open_agent_pr=skip,
        description_blockers=description_blockers,
        relay_label=relay_label,
        ci_status=ci_status,
    )

def validate_ceiling(
    problems: Problems, workflow_where: str, raw: Any
) -> AttemptCeiling | None:
    """Validate one Workflow's Attempt Ceiling and read its typed form (§2.2).

    Shape-only parsing directly into the typed ``AttemptCeiling``: the single
    parse of the limits block. Every fault names its YAML path. Returns the
    typed ceiling, or ``None`` where it is unusable (a fault is recorded).
    """
    mapping = check_keys(
        problems,
        f"{workflow_where}.limits",
        raw,
        CEILING_FIELDS,
        CEILING_REQUIRED,
    )
    if mapping is None:
        return None
    checked = check_leaves(
        problems,
        mapping,
        f"{workflow_where}.limits",
        descriptors(AttemptCeiling),
        stop_on_first=True,
    )
    if checked is None:
        return None
    return AttemptCeiling(
        cost_usd=float(checked["cost-usd"]),
        effective_tokens=float(checked["effective-tokens"]),
        tool_calls=float(checked["tool-calls"]),
        wall_clock_minutes=float(checked["wall-clock-minutes"]),
    )

def validate_outcomes(
    problems: Problems, workflow_where: str, raw: Any
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], dict[str, int], dict[str, str]]:
    """Parse ``outcomes`` into end labels and per-outcome Relay targets (§3, §22).

    ``relay`` is shape-checked here (a Workflow id or the mapping
    ``{to: <workflow-id>, max-rounds: <positive integer>, note:
    <document reference>}``, only on a YAML-selectable outcome); the
    cross-Workflow rules run over the typed file in :func:`check_relays`
    and the note's availability proof over the typed Workflow. The third
    return maps an outcome to its declared Relay bound, where one is
    declared; the fourth maps an outcome to its declared note reference.
    """
    if raw is None:
        return {}, {}, {}, {}
    mapping = mapping_at(raw, f"{workflow_where}.outcomes", problems, "'outcomes'")
    if mapping is None:
        return {}, {}, {}, {}
    parsed: dict[str, tuple[str, ...]] = {}
    relays: dict[str, str] = {}
    relay_bounds: dict[str, int] = {}
    relay_notes: dict[str, str] = {}
    for outcome, entry in mapping.items():
        outcome_where = f"{workflow_where}.outcomes.{outcome}"
        if outcome not in ALL_OUTCOMES:
            problems.add(
                outcome_where,
                f"unknown Terminal Outcome {outcome!r} "
                f"(one of {', '.join(ALL_OUTCOMES)})",
            )
            continue
        entry_mapping = check_keys(
            problems,
            outcome_where,
            entry,
            frozenset({"labels", "relay"}),
            frozenset({"labels"}),
        )
        if entry_mapping is None:
            continue
        if "relay" in entry_mapping:
            relay_where = f"{outcome_where}.relay"
            raw_target = entry_mapping["relay"]
            target: Any = raw_target
            max_rounds: Any = None
            note: Any = None
            if isinstance(raw_target, Mapping):
                relay_mapping = check_keys(
                    problems,
                    relay_where,
                    raw_target,
                    frozenset({"to", "max-rounds", "note"}),
                    frozenset({"to"}),
                )
                if relay_mapping is not None:
                    target = relay_mapping.get("to")
                    max_rounds = relay_mapping.get("max-rounds")
                    note = relay_mapping.get("note")
            if outcome not in YAML_ENDS:
                problems.add(
                    relay_where,
                    f"`relay` is not allowed on the runtime-only outcome "
                    f"{outcome!r}: only {', '.join(YAML_ENDS)} may relay",
                )
            elif not isinstance(target, str) or not target:
                problems.add(
                    relay_where,
                    "`relay` must name a receiving workflow id",
                )
            else:
                relays[str(outcome)] = target
                if max_rounds is not None:
                    if (
                        isinstance(max_rounds, bool)
                        or not isinstance(max_rounds, int)
                        or max_rounds < 1
                    ):
                        problems.add(
                            f"{relay_where}.max-rounds",
                            "`max-rounds` must be a positive integer",
                        )
                    else:
                        relay_bounds[str(outcome)] = int(max_rounds)
                if note is not None:
                    if not isinstance(note, str) or not note:
                        problems.add(
                            f"{relay_where}.note",
                            "`note` must name a `document` field "
                            "(`<step>.<result>.<field>`)",
                        )
                    else:
                        relay_notes[str(outcome)] = note
        labels = str_list_at(
            entry_mapping.get("labels"), f"{outcome_where}.labels", problems, "'labels'"
        )
        if labels is None:
            continue
        parsed[str(outcome)] = tuple(labels)
    return parsed, relays, relay_bounds, relay_notes

def validate_instructions(
    problems: Problems,
    step_where: str,
    raw: Any,
    base: Path,
    bundle_names: frozenset[str],
    *,
    undeclared_skill_label: str | None = None,
) -> list[Instruction] | None:
    """Validate one ``instructions`` list.

    ``bundle_names`` is the admissible skill set: the pinned Skill Bundle's
    names for ``version: 2`` files, the declared ``skills`` membership for
    ``version: 3`` files. ``undeclared_skill_label`` names the latter in the
    refusal (``None`` keeps the ``version: 2`` "pinned Skill Bundle" text).
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        problems.add(step_where, "'instructions' must be a list")
        return None
    parsed: list[Instruction] = []
    for index, item in enumerate(raw):
        item_where = f"{step_where}[{index}]"
        if (
            not isinstance(item, dict)
            or len(item) != 1
            or next(iter(item)) not in ("skill", "prompt")
        ):
            problems.add(
                item_where, "each instruction is `skill: <name>` or `prompt: <file>`"
            )
            continue
        if "skill" in item:
            skill = item["skill"]
            if not isinstance(skill, str) or not skill:
                problems.add(item_where, "'skill' must be a non-empty string")
                continue
            if skill not in bundle_names:
                if undeclared_skill_label is None:
                    problems.add(
                        item_where,
                        f"skill {skill!r} is not in the pinned Skill Bundle",
                    )
                else:
                    problems.add(
                        item_where,
                        f"skill {skill!r} is not declared in {undeclared_skill_label}",
                    )
                continue
            parsed.append(Instruction(skill=skill))
        else:
            prompt = item["prompt"]
            if not isinstance(prompt, str) or not prompt:
                problems.add(item_where, "'prompt' must be a non-empty string")
                continue
            try:
                read_prompt_text(base, prompt)
            except PromptFileError as exc:
                problems.add(item_where, str(exc))
                continue
            parsed.append(Instruction(prompt=prompt))
    return parsed

def validate_agent_tools(
    problems: Problems, step_where: str, raw: Any
) -> list[str] | None:
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(entry, str) for entry in raw):
        problems.add(step_where, "'tools' must be a list of tool-group names")
        return None
    for tool in raw:
        if tool in ALWAYS_PRESENT_TOOLS:
            problems.add(
                step_where, f"{tool!r} is always present and cannot be declared"
            )
        elif tool not in TOOL_GROUPS:
            problems.add(
                step_where,
                f"unknown tool group {tool!r} "
                "(GitHub writes are Runtime Operations, never model tools)",
            )
    return [str(tool) for tool in raw]

def validate_advisor(
    problems: Problems,
    step_where: str,
    raw: Any,
    base: Path,
    models: Mapping[str, ModelDecl] | None,
) -> Advisor | None:
    """Validate one `agent.advisor` mapping (§9).

    The mapping carries exactly `prompt` (required: one operator prompt
    file under the §2.8 trust and path rules) and `model` (optional: a
    `models` id answering the Advisor, else the Pinned Model). Unknown keys,
    a missing or untrusted prompt file, an unknown model id and an
    instructions list or skill activation are refused. Returns the Advisor,
    or `None` where the raw form carries no usable declaration.
    """
    advisor_where = f"{step_where}.agent.advisor"
    if raw is None:
        return None
    mapping = check_keys(problems, advisor_where, raw, ADVISOR_FIELDS, frozenset({"prompt"}))
    if mapping is None:
        return None
    prompt = mapping.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        problems.add(f"{advisor_where}.prompt", "'prompt' must be a non-empty string")
        return None
    try:
        read_prompt_text(base, prompt)
    except PromptFileError as exc:
        problems.add(f"{advisor_where}.prompt", str(exc))
        return None
    model: str | None = None
    if mapping.get("model") is not None:
        model_raw = mapping["model"]
        if not isinstance(model_raw, str) or not model_raw:
            problems.add(f"{advisor_where}.model", "'model' must be a `models` id")
            return None
        if models is not None and model_raw not in models:
            problems.add(
                f"{advisor_where}.model",
                f"unknown model {model_raw!r}: "
                f"available: {', '.join(sorted(models))}",
            )
            return None
        model = model_raw
    return Advisor(prompt=prompt, model=model)

def validate_agent_inputs(
    problems: Problems,
    step_where: str,
    steps: Mapping[str, Any],
    raw: Any,
    *,
    input_type: str | None,
    relay_label_declared: bool = False,
) -> tuple[InputRef, ...] | None:
    """Validate one agent step's declared inputs (§2.5).

    Returns the typed inputs in declaration order, or ``None`` where the
    list itself is unusable. The required-input proof runs in phase 2 over
    the typed Workflow; the special note and trusted-comments references
    validate here, and every fault names its YAML path.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        problems.add(step_where, "'inputs' must be a list of references")
        return None
    typed: list[InputRef] = []
    for index, item in enumerate(raw):
        item_where = f"{step_where}[{index}]"
        optional = False
        ref: Any = item
        if isinstance(item, dict) and set(item) == {"optional"}:
            optional = True
            ref = item["optional"]
        elif isinstance(item, dict):
            problems.add(
                item_where,
                f"{item!r} is not a reference "
                "(`<step>.facts` or `<step>.<result>.<field>`); "
                "expressions are not supported",
            )
            continue
        if isinstance(ref, str) and ref.split(".")[0] == "relay":
            if ref != RELAY_NOTE_REF or not optional:
                problems.add(
                    item_where,
                    f"{ref!r} is not the Relay note input; declare "
                    f"`{{optional: {RELAY_NOTE_REF}}}`",
                )
                continue
            if input_type != "pull-request":
                problems.add(
                    item_where,
                    f"{ref!r} is available only in pull-request Workflows, "
                    "not issue Workflows",
                )
                continue
            if not relay_label_declared:
                problems.add(
                    item_where,
                    f"{ref!r} requires the Workflow to declare "
                    "`input.relay-label` (a Workflow with no Relay Label "
                    "never receives a Relay, so it never carries a note)",
                )
                continue
            typed.append(InputRef(reference=ref, optional=True))
            continue
        if isinstance(ref, str) and ref.split(".")[0] == "round-handoff":
            if input_type == "pull-request":
                problems.add(
                    item_where,
                    f"{ref!r} is available only in issue Workflows, "
                    "not pull-request Workflows",
                )
                continue
            if ref != ROUND_HANDOFF_NOTE_REF or not optional:
                problems.add(
                    item_where,
                    f"{ref!r} is not the Round Handoff note input; declare "
                    f"`{{optional: {ROUND_HANDOFF_NOTE_REF}}}`",
                )
                continue
            typed.append(InputRef(reference=ref, optional=True))
            continue
        if ref == INPUT_COMMENTS_REF:
            if input_type == "pull-request":
                problems.add(
                    item_where,
                    f"{ref!r} is available only in issue Workflows, "
                    "not pull-request Workflows",
                )
                continue
            # The input is always present — required and `{optional: ...}`
            # both validate, and neither constrains the step's path.
            typed.append(InputRef(reference=ref, optional=optional))
            continue
        if ref == INPUT_LINKED_ISSUE_COMMENTS_REF:
            if input_type != "pull-request":
                problems.add(
                    item_where,
                    f"{ref!r} is available only in pull-request Workflows, "
                    "not issue Workflows",
                )
                continue
            if not optional:
                problems.add(
                    item_where,
                    f"{ref!r} is not a required input; declare "
                    f"`{{optional: {INPUT_LINKED_ISSUE_COMMENTS_REF}}}` — the "
                    "linked issue's comments may be unavailable, with "
                    "their reason (§7.4)",
                )
                continue
            typed.append(InputRef(reference=ref, optional=True))
            continue
        if ref == INPUT_LINKED_ISSUE_REF:
            if input_type != "pull-request":
                problems.add(
                    item_where,
                    f"{ref!r} is available only in pull-request Workflows, "
                    "not issue Workflows",
                )
                continue
            if not optional:
                problems.add(
                    item_where,
                    f"{ref!r} is not a required input; declare "
                    f"`{{optional: {INPUT_LINKED_ISSUE_REF}}}` — the linked "
                    "issue may be absent, with its reason (§7.4)",
                )
                continue
            typed.append(InputRef(reference=ref, optional=True))
            continue
        check_ref(problems, item_where, steps, ref, document_only=False)
        if isinstance(ref, str):
            typed.append(InputRef(reference=ref, optional=optional))
    return tuple(typed)
