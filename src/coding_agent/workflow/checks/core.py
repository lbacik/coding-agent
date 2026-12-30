"""Shared validation primitives for the Workflow Configuration checks.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any, TypeGuard

from coding_agent.workflow._fields import (
    ID_BODY,
    FieldDescriptor,
    section_keys,
    section_required,
    sub_keys,
    sub_required,
)
from coding_agent.workflow.parser import (
    WorkflowConfigError,
)
from coding_agent.workflow.schema import (
    METERS,
    AttemptCeiling,
    InputDecl,
    ModelDecl,
    ModelPrices,
    TargetCodeHost,
    TargetRepository,
    TargetTracker,
    TargetV5,
    WorkerSettings,
    Workflow,
    WorkflowStep,
)

ROUND_HANDOFF_FIELDS = frozenset({"pickup-label", "max-automatic-pickups"})
"""Allowed `round-handoff` enablement keys (issue Workflows only, §8)."""

CI_RESUME_FIELDS = frozenset({"max-resumes", "label", "entry"})
"""Allowed `ci-resume` enablement keys (pull-request Workflows only, §23)."""

ID_RE = re.compile(ID_BODY)
"""What a model, Workflow, step, result or field id looks like (§2.7)."""

ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
"""What an environment-variable **name** looks like (§2.1).

Upper-snake on purpose: a secret-shaped value (``github_pat_…``,
``sk-ant-…``, anything with a dash, dot, slash, whitespace or lowercase
letter) never matches, so it is refused instead of being looked up.
"""

ROOT_FIELDS = frozenset({"version", "target", "models", "worker", "workflows"})
ROOT_REQUIRED = frozenset({"version", "target", "models", "workflows"})
TARGET_FIELDS = section_keys(TargetRepository)
"""Allowed `target` keys, derived from its field descriptors."""

TARGET_V5_FIELDS = section_keys(TargetV5)
"""Allowed ``version: 5`` ``target`` keys."""

CODE_HOST_FIELDS = section_keys(TargetCodeHost)
"""Allowed ``target.code-host`` keys."""

TRACKER_FIELDS = section_keys(TargetTracker)
"""Allowed ``target.tracker`` keys."""
MODEL_FIELDS = section_keys(ModelDecl)
"""Allowed `models.<id>` keys, derived from its field descriptors."""
MODEL_REQUIRED_COMMON = section_required(ModelDecl)
"""`models.<id>` keys required on both direct and gateway pins (§2.1)."""
GATEWAY_FIELDS = sub_keys(ModelDecl, "gateway.")
"""Allowed `gateway` keys, derived from the `gateway.*` descriptors."""
GATEWAY_REQUIRED = sub_required(ModelDecl, "gateway.")
"""Required `gateway` keys, derived from the `gateway.*` descriptors."""
PRICES_FIELDS = section_keys(ModelPrices)
"""Allowed `prices-usd-per-mtok` keys, derived from its descriptors."""
WORKER_FIELDS = section_keys(WorkerSettings)
"""Allowed `worker` keys, derived from its field descriptors."""
WORKFLOW_FIELDS = section_keys(Workflow)
"""Allowed `workflows.<id>` keys, derived from its field descriptors."""
WORKFLOW_REQUIRED = section_required(Workflow)
"""Required `workflows.<id>` keys, derived from its field descriptors."""
INPUT_FIELDS = section_keys(InputDecl)
"""Allowed `input` keys, derived from its field descriptors."""
INPUT_REQUIRED = section_required(InputDecl)
"""Required `input` keys, derived from its field descriptors."""
CEILING_FIELDS = section_keys(AttemptCeiling)
"""Allowed Attempt-Ceiling meters, derived from its field descriptors."""
CEILING_REQUIRED = section_required(AttemptCeiling)
"""Required Attempt-Ceiling meters, derived from its field descriptors."""
DEFAULTS_FIELDS = sub_keys(Workflow, "defaults.") | {"routes"}
"""Allowed `defaults` keys: the `defaults.*` descriptors plus the structural
`routes` map (route targets stay hand-written)."""
STEP_FIELDS = section_keys(WorkflowStep) | {"with"}
"""Allowed step keys: the step descriptors plus the structural `with` block
(per-operation `with` keys stay hand-written, so `with` has no descriptor)."""
STEP_REQUIRED = section_required(WorkflowStep)
"""Required step keys, derived from its field descriptors (`routes` only)."""
STEP_LIMITS_FIELDS = frozenset(METERS)
"""Allowed Step-Allowance meters: the closed code-owned meter vocabulary.

The meters can never gain a field without changing limit arithmetic, so --
unlike file sections -- they stay a constant, not descriptors. Each meter's
leaf check and schema fragment still match the generic `positive_number`
kind.
"""

STEP_THRESHOLD_FIELDS = frozenset({"hard-tokens", "soft-tokens"})
"""Allowed `context-thresholds` keys: the required hard bound plus the
optional soft bound (§3)."""
AGENT_FIELDS = frozenset({"instructions", "tools", "inputs", "results", "advisor"})
ADVISOR_FIELDS = frozenset({"prompt", "model"})
"""Allowed `agent.advisor` keys: the Advisor's prompt file and its pin (§9)."""
WITH_FIELDS = frozenset({"body", "draft", "method", "requires", "report-inherited-work"})

UNSUPPORTED_STEP_KEYS = {
    "model": "a per-step `model` is reserved for a later release; "
    "the Attempt has one Pinned Model",
    "when": "conditions/expressions are not supported; "
    "declare distinct Step Results instead",
    "if": "conditions/expressions are not supported; "
    "declare distinct Step Results instead",
    "condition": "conditions/expressions are not supported; "
    "declare distinct Step Results instead",
    "parallel": "fan-out/fan-in is deferred to a later release",
    "fan-out": "fan-out/fan-in is deferred to a later release",
    "fan-in": "fan-out/fan-in is deferred to a later release",
    "join": "fan-out/fan-in is deferred to a later release",
    "workflow": "nested Workflows are deferred to a later release",
    "retry": "there is no retry construct; route the result back to the step "
    "(bounded by max-executions)",
    "on-limit": "limit handlers are Routes: route `limit-exceeded`",
}
"""Supported-syntax refusals with a targeted message (§2.7)."""

class Problems:
    """The collected faults of one file; every fault names its YAML path."""

    def __init__(self) -> None:
        self.items: list[WorkflowConfigError] = []

    def add(self, path: str, detail: str) -> None:
        self.items.append(WorkflowConfigError(path, detail))

    def __len__(self) -> int:
        return len(self.items)

    def __bool__(self) -> bool:
        return bool(self.items)

def code_owned_tables() -> dict[str, frozenset[str]]:
    """The code-owned provider → endpoint table, imported lazily so this
    offline module pays no provider-adapter import at load time.

    A direct pin's ``model`` is free-form and never checked against a table:
    only the provider must be known and the endpoint must be the one the
    per-provider table (``PROVIDER_ENDPOINTS``) admits for it. A model that
    does not exist, or that answers as another model, is refused at startup
    by the Provider Capability Assertion and the per-response identity check.
    """
    from coding_agent.provider.pinned_model import PROVIDER_ENDPOINTS

    return {
        str(provider): frozenset({str(endpoint)})
        for provider, endpoint in PROVIDER_ENDPOINTS.items()
    }

def gateway_code_owned() -> tuple[
    frozenset[str], dict[str, str], int, int, Callable[[str], str]
]:
    """The code-owned gateway tables, imported lazily like the provider pair.

    Returns the admissible gateway kinds, the admissible endpoint per kind,
    the safety margin, the request overhead and the URL canonicaliser. The validator stays free of the provider-adapter import at
    load time.
    """
    from coding_agent.provider.pinned_model import (
        GATEWAY_ENDPOINTS,
        GATEWAY_KINDS,
        REQUEST_OVERHEAD_TOKENS,
        SAFETY_MARGIN_TOKENS,
        canonical_gateway_url,
    )

    kinds: frozenset[str] = frozenset(str(kind) for kind in GATEWAY_KINDS)
    endpoints: dict[str, str] = {
        str(kind): str(endpoint) for kind, endpoint in GATEWAY_ENDPOINTS.items()
    }
    return (
        kinds,
        endpoints,
        SAFETY_MARGIN_TOKENS,
        REQUEST_OVERHEAD_TOKENS,
        canonical_gateway_url,
    )


# --- Scalar helpers ------------------------------------------------------------

# --- Scalar helpers ------------------------------------------------------------


def is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)

def mapping_at(
    value: Any, where: str, problems: Problems, what: str
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        problems.add(where, f"expected a mapping, got {type(value).__name__}")
        return None
    return value

def nonempty_str_at(
    value: Any, where: str, problems: Problems, what: str
) -> str | None:
    if not isinstance(value, str) or not value:
        problems.add(where, f"{what} must be a non-empty string")
        return None
    return value

def bool_at(value: Any, where: str, problems: Problems, what: str) -> bool | None:
    if not isinstance(value, bool):
        problems.add(where, f"{what} must be a boolean, got {value!r}")
        return None
    return value

def positive_number_at(
    value: Any, where: str, problems: Problems, what: str
) -> float | None:
    if not is_number(value) or float(value) <= 0:
        problems.add(where, f"{what} must be a positive number, got {value!r}")
        return None
    return float(value)


def command_timeout_at(
    value: Any, where: str, problems: Problems, what: str
) -> float | None:
    """A per-command timeout: positive and within the code-owned maximum."""
    from coding_agent.workflow.schema import MAX_COMMAND_TIMEOUT_SECONDS

    if not is_number(value) or float(value) <= 0:
        problems.add(where, f"{what} must be a positive number, got {value!r}")
        return None
    if float(value) > MAX_COMMAND_TIMEOUT_SECONDS:
        problems.add(
            where,
            f"{what} must not exceed the code-owned maximum "
            f"({MAX_COMMAND_TIMEOUT_SECONDS:g} seconds), got {value!r}",
        )
        return None
    return float(value)


def _is_plain_int(value: Any) -> TypeGuard[int]:
    """Whether ``value`` is a plain ``int``: bools are never integers here."""
    return type(value) is int

def positive_int_at(value: Any, where: str, problems: Problems, what: str) -> int | None:
    if not _is_plain_int(value) or value < 1:
        problems.add(where, f"{what} must be a positive integer, got {value!r}")
        return None
    return value

def int_ge_1_at(value: Any, where: str, problems: Problems, what: str) -> int | None:
    """An integer `>= 1` that is never a bool, float or string (CFG-46)."""
    if not _is_plain_int(value) or value < 1:
        problems.add(where, f"{what} must be an integer >= 1, got {value!r}")
        return None
    return value

def int_1_to_cap_at(value: Any, where: str, problems: Problems, what: str) -> int | None:
    """A pin round bound: a plain integer between 1 and the code-owned cap.

    Bools, floats and strings are refused as type errors; every
    out-of-range value, on either side of the range, names the full
    ``1``-to-cap range, so ``0`` and a value above the cap both read as
    range violations rather than type errors.
    """
    from coding_agent.provider.pinned_model import MAX_ROUNDS_CAP

    if not _is_plain_int(value):
        problems.add(
            where,
            f"{what} must be an integer between 1 and {MAX_ROUNDS_CAP}, "
            f"got {value!r}",
        )
        return None
    if value < 1:
        problems.add(
            where,
            f"{what} must be an integer between 1 and {MAX_ROUNDS_CAP}, "
            f"got {value!r}",
        )
        return None
    if value > MAX_ROUNDS_CAP:
        problems.add(
            where,
            f"{what} must be an integer between 1 and {MAX_ROUNDS_CAP}, "
            f"got {value!r}",
        )
        return None
    return value

def str_list_at(
    value: Any, where: str, problems: Problems, what: str
) -> list[str] | None:
    if not isinstance(value, list) or any(
        not isinstance(entry, str) or not entry for entry in value
    ):
        problems.add(where, f"{what} must be a list of non-empty strings")
        return None
    return list(value)

def check_value(
    problems: Problems, where: str, value: Any, desc: FieldDescriptor
) -> Any | None:
    """Check one present leaf value against its descriptor kind.

    ``custom`` fields never reach this helper: their check stays
    hand-written in the section validator, in its exact position.
    """
    if desc.kind == "nonempty_str":
        return nonempty_str_at(value, where, problems, desc.label)
    if desc.kind == "bool":
        return bool_at(value, where, problems, desc.label)
    if desc.kind == "positive_number":
        return positive_number_at(value, where, problems, desc.label)
    if desc.kind == "positive_int":
        return positive_int_at(value, where, problems, desc.label)
    if desc.kind == "int_ge_1":
        return int_ge_1_at(value, where, problems, desc.label)
    if desc.kind == "int_1_to_cap":
        return int_1_to_cap_at(value, where, problems, desc.label)
    if desc.kind == "command_timeout":
        return command_timeout_at(value, where, problems, desc.label)
    if desc.kind == "str_list":
        return str_list_at(value, where, problems, desc.label)
    raise AssertionError(
        f"custom field {desc.key!r} is checked by hand-written code, "
        "never by the generic leaf pass"
    )

def check_leaf(
    problems: Problems,
    mapping: Mapping[str, Any],
    where: str,
    desc: FieldDescriptor,
) -> Any | None:
    """Check one leaf of a validated mapping against its descriptor.

    A missing optional leaf is skipped (``None``, no fault): its default
    applies. Anything else runs :func:`check_value` — including a missing
    required leaf, whose ``None`` fails exactly like any bad value (after
    :func:`check_keys` has recorded the missing-field fault itself).
    """
    leaf = desc.key.split(".")[-1]
    if leaf not in mapping and not desc.required:
        return None
    path = f"{where}.{leaf}" if where else leaf
    return check_value(problems, path, mapping.get(leaf), desc)

def check_leaves(
    problems: Problems,
    mapping: Mapping[str, Any],
    where: str,
    descs: tuple[FieldDescriptor, ...],
    *,
    stop_on_first: bool,
) -> dict[str, Any] | None:
    """Check leaf fields in descriptor order, keyed by descriptor key.

    ``stop_on_first`` mirrors the section's short-circuit behaviour:
    worker, prices and the Attempt ceiling stop at the first bad leaf,
    while target and model leaves collect every fault. Returns ``None``
    when any leaf failed.
    """
    checked: dict[str, Any] = {}
    failed = False
    for desc in descs:
        leaf = desc.key.split(".")[-1]
        value = check_leaf(problems, mapping, where, desc)
        if value is None:
            if leaf not in mapping and not desc.required:
                continue
            failed = True
            if stop_on_first:
                return None
            continue
        checked[desc.key] = value
    return None if failed else checked

def check_env_name(
    problems: Problems, where: str, value: str | None
) -> str | None:
    """Refuse a secret-shaped value where an env-var name belongs (§2.1).

    Runs after the leaf's own check, in the section's exact position: the
    ``target.kind``/``effort`` membership faults precede it, exactly as
    before.
    """
    if value is None:
        return None
    if ENV_NAME_RE.fullmatch(value) is None:
        problems.add(
            where,
            "looks like a secret value, not an environment-variable name",
        )
        return None
    return value

def check_keys(
    problems: Problems,
    where: str,
    obj: Any,
    allowed: frozenset[str],
    required: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Refuse unknown fields (with targeted hints at step level) and report
    missing required fields. Returns the mapping, or None when it is not one."""
    mapping = mapping_at(problems=problems, value=obj, what="expected a mapping", where=where)
    if mapping is None:
        return None
    for key in mapping:
        if not isinstance(key, str) or key not in allowed:
            hint = UNSUPPORTED_STEP_KEYS.get(key) if isinstance(key, str) else None
            problems.add(
                where,
                f"unsupported field {key!r}" + (f" ({hint})" if hint else ""),
            )
    for key in sorted(required):
        if key not in mapping:
            key_path = f"{where}.{key}" if where else key
            problems.add(key_path, f"missing required field {key!r}")
    return mapping

def check_id(value: Any, where: str, problems: Problems, what: str) -> str | None:
    if not isinstance(value, str) or ID_RE.fullmatch(value) is None:
        problems.add(where, f"{what} id {value!r} must match [a-z0-9]+(-[a-z0-9]+)*")
        return None
    return value


# --- References ----------------------------------------------------------------
