"""Reference, payload and route-target parsing for configuration checks.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from coding_agent.workflow._fields import (
    described_map,
    section_required,
)
from coding_agent.workflow.checks.core import (
    CODE_HOST_FIELDS,
    ID_RE,
    TARGET_FIELDS,
    TARGET_V5_FIELDS,
    TRACKER_FIELDS,
    Problems,
    check_env_name,
    check_id,
    check_keys,
    check_leaf,
    mapping_at,
    nonempty_str_at,
)
from coding_agent.workflow.instance_profile import (
    InstanceProfileError,
    read_instance_profile_text,
)
from coding_agent.workflow.schema import (
    CONDITIONAL_RESULTS,
    FIELD_TYPES,
    HARD_CONTEXT_RESULT,
    RESERVED_RESULTS,
    ROUND_HANDOFF_KINDS,
    SOFT_CONTEXT_RESULT,
    TARGET_KINDS,
    TRACKER_KINDS,
    EnumType,
    FieldType,
    ListType,
    RoundHandoffAnnotation,
    RouteTarget,
    TargetCodeHost,
    TargetRepository,
    TargetTracker,
    TargetV5,
)

# --- References ----------------------------------------------------------------


def parse_ref(value: Any) -> tuple[str, str, str | None] | None:
    """`<step>.facts` or `<step>.<result>.<field>`; None when not a reference."""
    if not isinstance(value, str):
        return None
    parts = value.split(".")
    if not parts or any(ID_RE.fullmatch(part) is None for part in parts):
        return None
    if len(parts) == 2 and parts[1] == "facts":
        return (parts[0], "facts", None)
    if len(parts) == 3:
        return (parts[0], parts[1], parts[2])
    return None

def agent_field_type(
    steps: Mapping[str, Any], step_id: str, result: str, field_name: str
) -> FieldType | None:
    step = steps.get(step_id)
    if not isinstance(step, dict) or "agent" not in step:
        return None
    agent = step.get("agent")
    if not isinstance(agent, dict):
        return None
    results = agent.get("results")
    if not isinstance(results, dict):
        return None
    fields = results.get(result)
    if not isinstance(fields, dict):
        return None
    raw = fields.get(field_name)
    if isinstance(raw, str):
        return raw if raw in FIELD_TYPES else None
    if isinstance(raw, dict) and set(raw) == {"list"} and raw["list"] in FIELD_TYPES:
        return ListType(item=str(raw["list"]))
    if (
        isinstance(raw, dict)
        and set(raw) == {"enum"}
        and isinstance(raw["enum"], list)
        and raw["enum"]
        and all(isinstance(entry, str) for entry in raw["enum"])
    ):
        return EnumType(values=tuple(raw["enum"]))
    return None

def check_ref(
    problems: Problems,
    where: str,
    steps: Mapping[str, Any],
    ref: Any,
    *,
    document_only: bool,
) -> tuple[str, str, str | None] | None:
    parsed = parse_ref(ref)
    if parsed is None:
        problems.add(
            where,
            f"{ref!r} is not a reference "
            "(`<step>.facts` or `<step>.<result>.<field>`); "
            "expressions are not supported",
        )
        return None
    step_id, result, field_name = parsed
    if step_id not in steps:
        problems.add(where, f"{ref!r} names unknown step {step_id!r}")
        return None
    if result == "facts":
        if document_only:
            problems.add(
                where,
                f"{ref!r}: an Execution Summary cannot be published; "
                "use a `document` field",
            )
            return None
        return parsed
    if field_name is None:
        problems.add(where, f"{ref!r} is not a payload field of {step_id!r}")
        return None
    field_type = agent_field_type(steps, step_id, result, field_name)
    if field_type is None:
        problems.add(
            where,
            f"{ref!r} is not a payload field of a model-declared result of {step_id!r}",
        )
        return None
    if document_only and field_type != "document":
        type_name = (
            field_type
            if isinstance(field_type, str)
            else ("{list: ...}" if isinstance(field_type, ListType) else "{enum: [...]}")
        )
        problems.add(
            where,
            f"{ref!r} has type {type_name!r}; publication bodies come only "
            "from `document` fields (Step Artifacts)",
        )
        return None
    return parsed


# --- Results and payloads --------------------------------------------------------

# --- Results and payloads --------------------------------------------------------


def check_payload(
    problems: Problems,
    where: str,
    results: Any,
    *,
    opted_in: bool = False,
) -> dict[str, dict[str, FieldType]] | None:
    """Validate one agent step's declared Step Results (§3).

    ``opted_in`` is whether the step carries a ``context-thresholds`` policy:
    on such a step both threshold spellings are reserved to the runtime and
    cannot be declared, while steps without the policy keep them as ordinary
    business results (``soft-context-threshold`` is reserved only where the
    policy configures ``soft-tokens``, but a declaration is refused on any
    opted-in step so the spelling can never shadow the runtime result).
    """
    if not isinstance(results, dict) or not results:
        problems.add(where, "an agent step declares at least one Step Result")
        return None
    parsed: dict[str, dict[str, FieldType]] = {}
    for name, fields in results.items():
        result_where = f"{where}.{name}"
        if name in RESERVED_RESULTS or name in CONDITIONAL_RESULTS:
            problems.add(
                result_where,
                f"{name!r} is a runtime-reserved result and cannot be declared",
            )
            continue
        if opted_in and name in (HARD_CONTEXT_RESULT, SOFT_CONTEXT_RESULT):
            problems.add(
                result_where,
                f"{name!r} is reserved to the runtime on a step with "
                "`context-thresholds` and cannot be declared",
            )
            continue
        if check_id(name, result_where, problems, "result") is None:
            continue
        if fields is None:
            fields = {}
        if not isinstance(fields, dict):
            problems.add(result_where, "a result payload is a mapping of field -> type")
            continue
        parsed_fields: dict[str, FieldType] = {}
        for field_name, field_type in fields.items():
            field_where = f"{result_where}.{field_name}"
            if check_id(field_name, field_where, problems, "field") is None:
                continue
            if isinstance(field_type, str) and field_type in FIELD_TYPES:
                parsed_fields[field_name] = field_type
            elif (
                isinstance(field_type, dict)
                and set(field_type) == {"list"}
                and field_type["list"] in FIELD_TYPES
            ):
                parsed_fields[field_name] = ListType(item=str(field_type["list"]))
            elif (
                isinstance(field_type, dict)
                and set(field_type) == {"enum"}
                and isinstance(field_type["enum"], list)
                and field_type["enum"]
                and all(isinstance(entry, str) for entry in field_type["enum"])
            ):
                parsed_fields[field_name] = EnumType(values=tuple(field_type["enum"]))
            else:
                problems.add(
                    field_where,
                    f"unknown field type {field_type!r} (use one of "
                    f"{', '.join(FIELD_TYPES)}, {{list: T}}, {{enum: [...]}})",
                )
        parsed[str(name)] = parsed_fields
    return parsed

def parse_round_handoff_annotation(
    problems: Problems, where: str, raw: Any
) -> RoundHandoffAnnotation | None:
    """Parse the structural shape of a step-local `round-handoff` annotation.

    Checks the mapping shape only (a mapping, known keys, a known kind, a
    note exactly where the kind requires one). Placement (issue Workflow,
    `commit-and-push` step, `pushed`/`no-changes` result, `unfinished` end)
    and the note's document proof stay with the step validator, which knows
    the step's context.
    """
    mapping = mapping_at(raw, where, problems, "'round-handoff'")
    if mapping is None:
        return None
    for key in mapping:
        if key not in ("kind", "note"):
            problems.add(where, f"unsupported field {key!r} in 'round-handoff'")
    kind = mapping.get("kind")
    if kind not in ROUND_HANDOFF_KINDS:
        problems.add(
            where,
            f"'round-handoff' kind must be one of "
            f"{', '.join(sorted(ROUND_HANDOFF_KINDS))}, got {kind!r}",
        )
        return None
    assert isinstance(kind, str)
    if kind == "hard":
        if "note" in mapping:
            problems.add(
                where, "'note' is only for `ai-assisted` round handoffs, not `hard`"
            )
            return None
        return RoundHandoffAnnotation(kind="hard")
    note = mapping.get("note")
    if not isinstance(note, str) or not note:
        problems.add(
            where, "'note' must be a non-empty `document` field reference "
            "(`<step>.<result>.<field>`) for `ai-assisted` round handoffs"
        )
        return None
    return RoundHandoffAnnotation(kind="ai-assisted", note=note)

def parse_route_target(
    problems: Problems, where: str, target: Any
) -> RouteTarget | None:
    if isinstance(target, list):
        problems.add(where, "a Route has exactly one target; fan-out is deferred")
        return None
    if isinstance(target, dict):
        keys = set(target)
        if keys == {"end"} or keys == {"end", "round-handoff"}:
            category = target["end"]
            if not isinstance(category, str):
                problems.add(where, f"unknown end category {category!r}")
                return None
            annotation: RoundHandoffAnnotation | None = None
            if "round-handoff" in target:
                annotation = parse_round_handoff_annotation(
                    problems, f"{where}.round-handoff", target["round-handoff"]
                )
                if annotation is None:
                    return None
            return RouteTarget(end=category, round_handoff=annotation)
        if "round-handoff" in keys:
            problems.add(
                where,
                "'round-handoff' annotates only an `unfinished` Workflow End "
                "(`{end: unfinished, round-handoff: {...}}`)",
            )
            return None
        if "step" in keys:
            if keys - {"step", "inherit-conversation"}:
                problems.add(
                    where,
                    "a step Route is a step id or "
                    "`{step: <id>, inherit-conversation: <bool>}`",
                )
                return None
            step_id = target["step"]
            if not isinstance(step_id, str):
                problems.add(where, f"unknown target {target!r}")
                return None
            if "inherit-conversation" not in target:
                return RouteTarget(step=step_id)
            flag = target["inherit-conversation"]
            if type(flag) is not bool:
                problems.add(
                    where,
                    f"'inherit-conversation' must be a boolean, got {flag!r}",
                )
                return None
            return RouteTarget(step=step_id, inherit_conversation=flag)
        problems.add(where, "a Workflow End is written `{end: <category>}`")
        return None
    if isinstance(target, str):
        return RouteTarget(step=target)
    problems.add(where, f"unknown target {target!r}")
    return None


# --- File-level blocks -----------------------------------------------------------

# --- File-level blocks -----------------------------------------------------------


def validate_target(
    problems: Problems, data: Mapping[str, Any], base: Path
) -> TargetRepository | None:
    raw = data.get("target")
    mapping = check_keys(
        problems, "target", raw, TARGET_FIELDS, section_required(TargetRepository)
    )
    if mapping is None:
        return None
    descs = described_map(TargetRepository)
    # `kind` is a `custom` leaf: its non-empty check stays hand-written here
    # (in today's position), with the membership refusal below. Only the
    # generic leaves go through the descriptor pass.
    kind = nonempty_str_at(
        mapping.get("kind"), "target.kind", problems, "'target.kind'"
    )
    repository = check_leaf(problems, mapping, "target", descs["repository"])
    base_branch = check_leaf(problems, mapping, "target", descs["base-branch"])
    token_env = check_leaf(problems, mapping, "target", descs["token-env"])
    if kind is not None and kind not in TARGET_KINDS:
        problems.add(
            "target.kind", f"unsupported target kind {kind!r}: must be 'github'"
        )
    token_env = check_env_name(problems, "target.token-env", token_env)
    # `api-url` / `api-url-env` are optional and mutually exclusive: where
    # both are absent the public API is used. A literal is canonicalised
    # here (lowercase scheme and host, no trailing `/`); an env name is
    # only a name - the variable is never read here, so offline commands
    # pass with it unset. A value-shaped name is refused like any other
    # secret-shaped name.
    from coding_agent.inputs.github import canonical_github_api_url

    has_api_url = "api-url" in mapping
    has_api_url_env = "api-url-env" in mapping
    api_url: str | None = None
    api_url_env: str | None = None
    api_ok = True
    if has_api_url and has_api_url_env:
        problems.add(
            "target",
            "only one of 'api-url' or 'api-url-env' may be set",
        )
        api_ok = False
    elif has_api_url:
        raw_url = mapping.get("api-url")
        if not isinstance(raw_url, str) or not raw_url:
            problems.add(
                "target.api-url", "'target.api-url' must be a non-empty string"
            )
            api_ok = False
        else:
            try:
                api_url = canonical_github_api_url(raw_url)
            except ValueError as exc:
                problems.add("target.api-url", str(exc))
                api_ok = False
    elif has_api_url_env:
        raw_env = check_leaf(problems, mapping, "target", descs["api-url-env"])
        api_url_env = check_env_name(problems, "target.api-url-env", raw_env)
        if api_url_env is None:
            api_ok = False
    # `profile` is optional: where present it must name a readable
    # strict-UTF-8 file inside the configuration directory, by the same
    # path rules as `prompt:` locators (ADR 0030). Parsing and the
    # toolchain check belong to `config validate` and the startup
    # `project-profile` phase, not to this shape pass.
    profile: str | None = None
    profile_ok = True
    if "profile" in mapping:
        profile = check_leaf(problems, mapping, "target", descs["profile"])
        if profile is None:
            profile_ok = False
        else:
            try:
                read_instance_profile_text(base, profile)
            except InstanceProfileError as exc:
                problems.add("target.profile", str(exc))
                profile_ok = False
    if (
        kind is None
        or repository is None
        or base_branch is None
        or token_env is None
        or not profile_ok
        or not api_ok
    ):
        return None
    return TargetRepository(
        kind=kind,
        repository=repository,
        base_branch=base_branch,
        token_env=token_env,
        api_url=api_url,
        api_url_env=api_url_env,
        profile=profile,
    )


def validate_target_v5(
    problems: Problems, data: Mapping[str, Any], base: Path
) -> TargetV5 | None:
    """Validate the ``version: 5`` target block (ADR 0038).

    ``target.code-host`` carries the GitHub repository, credential and
    optional API base; ``target.tracker`` is omitted or exactly
    ``{kind: github}`` using the Code Host repository and token reference;
    ``target.base-branch`` and optional ``target.profile`` stay at target
    level. Both roles share one repository, credential and Agent Identity.
    """
    from coding_agent.inputs.github import canonical_github_api_url

    raw = data.get("target")
    mapping = check_keys(
        problems, "target", raw, TARGET_V5_FIELDS, section_required(TargetV5)
    )
    if mapping is None:
        return None
    # `code-host` is required.
    code_raw = mapping.get("code-host")
    code_mapping = check_keys(
        problems,
        "target.code-host",
        code_raw,
        CODE_HOST_FIELDS,
        section_required(TargetCodeHost),
    )
    if code_mapping is None:
        return None
    code_descs = described_map(TargetCodeHost)
    code_kind = nonempty_str_at(
        code_mapping.get("kind"),
        "target.code-host.kind",
        problems,
        "'target.code-host.kind'",
    )
    code_repository = check_leaf(
        problems, code_mapping, "target.code-host", code_descs["repository"]
    )
    code_token_env = check_leaf(
        problems, code_mapping, "target.code-host", code_descs["token-env"]
    )
    if code_kind is not None and code_kind not in TARGET_KINDS:
        problems.add(
            "target.code-host.kind",
            f"unsupported target kind {code_kind!r}: must be 'github'",
        )
    code_token_env = check_env_name(
        problems, "target.code-host.token-env", code_token_env
    )
    has_api_url = "api-url" in code_mapping
    has_api_url_env = "api-url-env" in code_mapping
    code_api_url: str | None = None
    code_api_url_env: str | None = None
    api_ok = True
    if has_api_url and has_api_url_env:
        problems.add(
            "target.code-host",
            "only one of 'api-url' or 'api-url-env' may be set",
        )
        api_ok = False
    elif has_api_url:
        raw_url = code_mapping.get("api-url")
        if not isinstance(raw_url, str) or not raw_url:
            problems.add(
                "target.code-host.api-url",
                "'target.code-host.api-url' must be a non-empty string",
            )
            api_ok = False
        else:
            try:
                code_api_url = canonical_github_api_url(raw_url)
            except ValueError as exc:
                problems.add("target.code-host.api-url", str(exc))
                api_ok = False
    elif has_api_url_env:
        raw_env = check_leaf(
            problems, code_mapping, "target.code-host", code_descs["api-url-env"]
        )
        code_api_url_env = check_env_name(
            problems, "target.code-host.api-url-env", raw_env
        )
        if code_api_url_env is None:
            api_ok = False
    # `tracker` is optional: omitted means issues come from the Code Host.
    tracker: TargetTracker | None = None
    if "tracker" in mapping:
        tracker_raw = mapping.get("tracker")
        tracker_mapping = check_keys(
            problems,
            "target.tracker",
            tracker_raw,
            TRACKER_FIELDS,
            section_required(TargetTracker),
        )
        if tracker_mapping is None:
            return None
        tracker_kind = nonempty_str_at(
            tracker_mapping.get("kind"),
            "target.tracker.kind",
            problems,
            "'target.tracker.kind'",
        )
        if tracker_kind is not None and tracker_kind not in TRACKER_KINDS:
            problems.add(
                "target.tracker.kind",
                f"unsupported tracker kind {tracker_kind!r}: must be 'github'",
            )
            return None
        if tracker_kind is None:
            return None
        tracker = TargetTracker(kind=tracker_kind)
    # `base-branch` and optional `profile` stay at target level.
    v5_descs = described_map(TargetV5)
    base_branch = check_leaf(problems, mapping, "target", v5_descs["base-branch"])
    profile: str | None = None
    profile_ok = True
    if "profile" in mapping:
        profile = check_leaf(problems, mapping, "target", v5_descs["profile"])
        if profile is None:
            profile_ok = False
        else:
            try:
                read_instance_profile_text(base, profile)
            except InstanceProfileError as exc:
                problems.add("target.profile", str(exc))
                profile_ok = False
    if (
        code_kind is None
        or code_repository is None
        or code_token_env is None
        or base_branch is None
        or not profile_ok
        or not api_ok
    ):
        return None
    code_host = TargetCodeHost(
        kind=code_kind,
        repository=code_repository,
        token_env=code_token_env,
        api_url=code_api_url,
        api_url_env=code_api_url_env,
    )
    return TargetV5(
        code_host=code_host,
        tracker=tracker,
        base_branch=base_branch,
        profile=profile,
    )
