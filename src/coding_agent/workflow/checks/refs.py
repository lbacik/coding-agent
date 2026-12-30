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
    if kind is not None and kind != "github":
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


def _canonical_https_provider_url(
    raw: str,
    subject: str,
    *,
    allow_insecure_http: bool = False,
    allow_http_hint: bool = False,
) -> str:
    """Canonicalise a literal provider root URL (Jira site, GitLab instance).

    ``https`` only (plus ``http`` where ``allow_insecure_http`` opts in,
    GitLab instances only) with a host, an optional port and an optional
    path prefix (GitLab sub-directory deployments). Userinfo, a query or
    a fragment is refused, as is any other scheme or a missing host. The
    canonical form lowercases the scheme and host and drops a trailing
    ``/``, so two spellings of one URL produce the same record.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ValueError(f"{subject} does not parse: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme == "http" and allow_insecure_http:
        pass
    elif scheme != "https":
        if scheme == "http" and allow_http_hint:
            raise ValueError(
                f"{subject} must use 'https' (set "
                "'target.code-host.allow-insecure-http: true' to allow 'http')"
            )
        raise ValueError(f"{subject} must use 'https'")
    if parts.username or parts.password:
        raise ValueError(f"{subject} must not include userinfo")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError(f"{subject} must include a host")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{subject} has a bad port: {exc}") from None
    if parts.query:
        raise ValueError(f"{subject} must not include a query")
    if parts.fragment:
        raise ValueError(f"{subject} must not include a fragment")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    path = parts.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


_GITLAB_PATH_SEGMENT = __import__("re").compile(r"[A-Za-z0-9_.\-]+")
_JIRA_PROJECT_KEY = __import__("re").compile(r"[A-Z][A-Z0-9_]*")
_JIRA_CLOUD_ID = __import__("re").compile(r"[A-Za-z0-9\-_]+")


def _is_valid_gitlab_repository(path: str) -> bool:
    """Whether ``path`` is a full namespace/project path (subgroups allowed)."""
    if not path or path.startswith("/") or path.endswith("/") or "//" in path:
        return False
    if any(ch.isspace() for ch in path):
        return False
    segments = path.split("/")
    if len(segments) < 2:
        return False
    for segment in segments:
        if not segment or len(segment) > 255:
            return False
        if segment in (".", ".."):
            return False
        if _GITLAB_PATH_SEGMENT.fullmatch(segment) is None:
            return False
        if segment.startswith(".") or segment.endswith("."):
            return False
    return True


def validate_target_v5(
    problems: Problems, data: Mapping[str, Any], base: Path
) -> TargetV5 | None:
    """Validate the ``version: 5`` target block (ADR 0038).

    Three arrangements are accepted: the GitHub arrangement (``github``
    Code Host with an omitted or explicit ``{kind: github}`` tracker
    sharing one repository, credential and Agent Identity), the GitLab-only
    arrangement (``gitlab`` Code Host with an omitted or explicit
    ``{kind: gitlab}`` tracker sharing one repository, credential and Agent
    Identity), and the Jira/GitLab arrangement (an explicit ``jira``
    tracker pinning one Jira Cloud project paired with a ``gitlab`` Code
    Host on distinct credentials). ``target.base-branch`` and optional
    ``target.profile`` stay at target level. Every fault names its YAML
    path; provider calls never run here.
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
            f"unsupported target kind {code_kind!r}: must be one of "
            f"{', '.join(sorted(TARGET_KINDS))}",
        )
    code_token_env = check_env_name(
        problems, "target.code-host.token-env", code_token_env
    )
    has_api_url = "api-url" in code_mapping
    has_api_url_env = "api-url-env" in code_mapping
    has_instance_url = "instance-url" in code_mapping
    has_instance_url_env = "instance-url-env" in code_mapping
    has_allow_insecure_http = "allow-insecure-http" in code_mapping
    code_allow_insecure_http: bool | None = None
    if has_allow_insecure_http:
        code_allow_insecure_http = check_leaf(
            problems,
            code_mapping,
            "target.code-host",
            code_descs["allow-insecure-http"],
        )
    code_api_url: str | None = None
    code_api_url_env: str | None = None
    code_instance_url: str | None = None
    code_instance_url_env: str | None = None
    api_ok = True
    if has_allow_insecure_http and code_allow_insecure_http is None:
        api_ok = False
    if code_kind == "github" or (code_kind is None):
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
        if has_instance_url or has_instance_url_env:
            problems.add(
                "target.code-host",
                "'instance-url' is a GitLab Code Host capability: "
                "a 'github' code-host must not set it",
            )
            api_ok = False
        if has_allow_insecure_http:
            problems.add(
                "target.code-host.allow-insecure-http",
                "'target.code-host.allow-insecure-http' is a GitLab "
                "Code Host capability: a 'github' code-host must not set it",
            )
            api_ok = False
        if code_repository is not None:
            owner, sep, repo = code_repository.partition("/")
            if not sep or not owner or not repo or "/" in repo:
                problems.add(
                    "target.code-host.repository",
                    "'target.code-host.repository' must be OWNER/REPO",
                )
                api_ok = False
    elif code_kind == "gitlab":
        if has_api_url or has_api_url_env:
            problems.add(
                "target.code-host",
                "'api-url' is a GitHub Code Host capability: "
                "a 'gitlab' code-host must use 'instance-url'",
            )
            api_ok = False
        if has_instance_url and has_instance_url_env:
            problems.add(
                "target.code-host",
                "only one of 'instance-url' or 'instance-url-env' may be set",
            )
            api_ok = False
        elif has_instance_url:
            raw_url = code_mapping.get("instance-url")
            if not isinstance(raw_url, str) or not raw_url:
                problems.add(
                    "target.code-host.instance-url",
                    "'target.code-host.instance-url' must be a non-empty string",
                )
                api_ok = False
            else:
                try:
                    code_instance_url = _canonical_https_provider_url(
                        raw_url,
                        f"target.code-host.instance-url {raw_url!r}",
                        allow_insecure_http=code_allow_insecure_http is True,
                        allow_http_hint=True,
                    )
                except ValueError as exc:
                    problems.add("target.code-host.instance-url", str(exc))
                    api_ok = False
        elif has_instance_url_env:
            raw_env = check_leaf(
                problems,
                code_mapping,
                "target.code-host",
                code_descs["instance-url-env"],
            )
            code_instance_url_env = check_env_name(
                problems, "target.code-host.instance-url-env", raw_env
            )
            if code_instance_url_env is None:
                api_ok = False
        else:
            problems.add(
                "target.code-host",
                "a 'gitlab' code-host requires 'instance-url' or 'instance-url-env'",
            )
            api_ok = False
        if code_repository is not None and not _is_valid_gitlab_repository(
            code_repository
        ):
            problems.add(
                "target.code-host.repository",
                "'target.code-host.repository' must be the full "
                "namespace/project path (subgroups allowed)",
            )
            api_ok = False
    # `tracker`: omitted means issues come from the Code Host (GitHub or
    # the GitLab-only arrangement); an explicit `{kind: gitlab}` means the
    # same on a GitLab Code Host.
    tracker: TargetTracker | None = None
    tracker_kind: str | None = None
    tracker_site_url: str | None = None
    tracker_cloud_id: str | None = None
    tracker_project_key: str | None = None
    tracker_email_env: str | None = None
    tracker_token_env: str | None = None
    tracker_ok = True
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
                f"unsupported tracker kind {tracker_kind!r}: must be one of "
                f"{', '.join(sorted(TRACKER_KINDS))}",
            )
            return None
        if tracker_kind is None:
            return None
        if tracker_kind == "github":
            for extra in ("site-url", "cloud-id", "project-key", "email-env", "token-env"):
                if extra in tracker_mapping:
                    problems.add(
                        "target.tracker",
                        f"'{extra}' is a Jira tracker capability: "
                        "a 'github' tracker carries only 'kind'",
                    )
                    tracker_ok = False
            tracker = TargetTracker(kind=tracker_kind)
        elif tracker_kind == "gitlab":
            for extra in ("site-url", "cloud-id", "project-key", "email-env", "token-env"):
                if extra in tracker_mapping:
                    problems.add(
                        "target.tracker",
                        f"'{extra}' is a Jira tracker capability: "
                        "a 'gitlab' tracker carries only 'kind'",
                    )
                    tracker_ok = False
            tracker = TargetTracker(kind=tracker_kind)
        elif tracker_kind == "jira":
            tracker_descs = described_map(TargetTracker)
            raw_site = tracker_mapping.get("site-url")
            if raw_site is None:
                problems.add(
                    "target.tracker.site-url", "missing required field 'site-url'"
                )
                tracker_ok = False
            elif not isinstance(raw_site, str) or not raw_site:
                problems.add(
                    "target.tracker.site-url",
                    "'target.tracker.site-url' must be a non-empty string",
                )
                tracker_ok = False
            else:
                try:
                    tracker_site_url = _canonical_https_provider_url(
                        raw_site, f"target.tracker.site-url {raw_site!r}"
                    )
                except ValueError as exc:
                    problems.add("target.tracker.site-url", str(exc))
                    tracker_ok = False
            if "cloud-id" not in tracker_mapping:
                problems.add(
                    "target.tracker.cloud-id", "missing required field 'cloud-id'"
                )
                tracker_ok = False
                tracker_cloud_id = None
            else:
                tracker_cloud_id = check_leaf(
                    problems, tracker_mapping, "target.tracker", tracker_descs["cloud-id"]
                )
                if tracker_cloud_id is None:
                    tracker_ok = False
                elif _JIRA_CLOUD_ID.fullmatch(tracker_cloud_id) is None:
                    problems.add(
                        "target.tracker.cloud-id",
                        "'target.tracker.cloud-id' must be a cloud id",
                    )
                    tracker_ok = False
                    tracker_cloud_id = None
            if "project-key" not in tracker_mapping:
                problems.add(
                    "target.tracker.project-key",
                    "missing required field 'project-key'",
                )
                tracker_ok = False
                tracker_project_key = None
            else:
                tracker_project_key = check_leaf(
                    problems,
                    tracker_mapping,
                    "target.tracker",
                    tracker_descs["project-key"],
                )
                if tracker_project_key is None:
                    tracker_ok = False
                elif _JIRA_PROJECT_KEY.fullmatch(tracker_project_key) is None:
                    problems.add(
                        "target.tracker.project-key",
                        "'target.tracker.project-key' must be an uppercase "
                        "Jira project key",
                    )
                    tracker_ok = False
                    tracker_project_key = None
            if "email-env" not in tracker_mapping:
                problems.add(
                    "target.tracker.email-env",
                    "missing required field 'email-env'",
                )
                tracker_ok = False
                tracker_email_env = None
            else:
                raw_email_env = check_leaf(
                    problems,
                    tracker_mapping,
                    "target.tracker",
                    tracker_descs["email-env"],
                )
                tracker_email_env = check_env_name(
                    problems, "target.tracker.email-env", raw_email_env
                )
                if tracker_email_env is None:
                    tracker_ok = False
            if "token-env" not in tracker_mapping:
                problems.add(
                    "target.tracker.token-env",
                    "missing required field 'token-env'",
                )
                tracker_ok = False
                tracker_token_env = None
            else:
                raw_tracker_token = check_leaf(
                    problems,
                    tracker_mapping,
                    "target.tracker",
                    tracker_descs["token-env"],
                )
                tracker_token_env = check_env_name(
                    problems, "target.tracker.token-env", raw_tracker_token
                )
                if tracker_token_env is None:
                    tracker_ok = False
            if (
                tracker_email_env is not None
                and tracker_token_env is not None
                and tracker_email_env == tracker_token_env
            ):
                problems.add(
                    "target.tracker",
                    "'email-env' and 'token-env' must name different variables",
                )
                tracker_ok = False
            if not tracker_ok:
                return None
            tracker = TargetTracker(
                kind=tracker_kind,
                site_url=tracker_site_url,
                cloud_id=tracker_cloud_id,
                project_key=tracker_project_key,
                email_env=tracker_email_env,
                token_env=tracker_token_env,
            )
    # Pairing rules: github<->github, gitlab<->gitlab (the GitLab-only
    # arrangement), gitlab<->jira. Every supported pairing is named.
    _supported_pairings = (
        "the supported pairings are a 'github' code-host with an omitted "
        "or 'github' tracker, a 'gitlab' code-host with an omitted or "
        "'gitlab' tracker, and a 'gitlab' code-host with a 'jira' tracker"
    )
    pairing_ok = True
    if code_kind == "gitlab":
        if tracker_kind == "github":
            problems.add(
                "target.tracker",
                "unsupported pairing: a 'gitlab' code-host does not pair "
                f"with a 'github' tracker; {_supported_pairings}",
            )
            pairing_ok = False
        if (
            tracker_token_env is not None
            and code_token_env is not None
            and tracker_token_env == code_token_env
        ):
            problems.add(
                "target.tracker.token-env",
                "the Jira and GitLab credentials must differ: "
                "'target.tracker.token-env' must not equal "
                "'target.code-host.token-env'",
            )
            pairing_ok = False
    elif code_kind == "github" and tracker_kind in ("jira", "gitlab"):
        problems.add(
            "target.tracker",
            f"unsupported pairing: a 'github' code-host does not pair "
            f"with a '{tracker_kind}' tracker; {_supported_pairings}",
        )
        pairing_ok = False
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
        or not tracker_ok
        or not pairing_ok
    ):
        return None
    code_host = TargetCodeHost(
        kind=code_kind,
        repository=code_repository,
        token_env=code_token_env,
        api_url=code_api_url,
        api_url_env=code_api_url_env,
        instance_url=code_instance_url,
        instance_url_env=code_instance_url_env,
        allow_insecure_http=code_allow_insecure_http,
    )
    return TargetV5(
        code_host=code_host,
        tracker=tracker,
        base_branch=base_branch,
        profile=profile,
    )
