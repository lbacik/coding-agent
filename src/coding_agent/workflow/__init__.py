"""The Workflow Configuration: schema, static validation and JSON Schema.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2 (the
``version: 4`` configuration file; ``version: 3`` and ``version: 2`` are
refused with migration diagnostics), §2.7 (strict parsing), §2.8 (trust and
paths) and §3 (static validation).

``configuration`` is the single entry point
(``load_workflow_configuration``): ``version: 4`` validates, anything else
is refused naming the ``version`` path. ``schema`` holds the validated
types and vocabulary, ``_checks`` the private static-validation phases and
``jsonschema`` the editor-aid JSON Schema builder. ``parser`` is the shared
strict structural loader. ``effective`` pins the Effective Configuration.

This package is lazy (PEP 562): importing it — including implicitly, by
importing the light :mod:`coding_agent.workflow.effective_reads` module the
operator read path uses — must not import the provider adapters, the Skill
Bundle or ``langchain``. Attributes resolve from their defining submodule
on first use, so ``from coding_agent.workflow import Workflow`` keeps
working.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "ALL_OUTCOMES",
    "ALWAYS_PRESENT_TOOLS",
    "CONDITIONAL_RESULTS",
    "DEFAULT_MAX_PARALLEL_SUBAGENTS",
    "EFFORTS",
    "END_NODE_PREFIX",
    "FIELD_TYPES",
    "INPUT_DRAFTS",
    "INPUT_TYPES",
    "METERS",
    "OPERATIONS",
    "REQUIRABLE",
    "RESERVED_RESULTS",
    "RUNTIME_ONLY_OUTCOMES",
    "TARGET_KINDS",
    "TOOL_GROUPS",
    "YAML_ENDS",
    "Advisor",
    "Agent",
    "AttemptCeiling",
    "EnumType",
    "FieldType",
    "InputDecl",
    "InputRef",
    "Instruction",
    "ListType",
    "LoadedWorkflowConfiguration",
    "ModelDecl",
    "ModelPrices",
    "OperationSpec",
    "RouteTarget",
    "SkillBundleRequirement",
    "TargetRepository",
    "TracingSettings",
    "WorkerSettings",
    "Workflow",
    "WorkflowConfigError",
    "WorkflowConfiguration",
    "WorkflowStep",
    "build_workflow_json_schema",
    "dump_workflow_json_schema",
    "load_workflow_configuration",
    "normalize_skill_source",
    "skill_membership",
    "strict_load_yaml",
]

_CONFIGURATION_ATTRS = {"LoadedWorkflowConfiguration", "load_workflow_configuration"}
_JSONSCHEMA_ATTRS = {"build_workflow_json_schema", "dump_workflow_json_schema"}
_PARSER_ATTRS = {"WorkflowConfigError", "strict_load_yaml"}

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    **{n: ("coding_agent.workflow.configuration", n) for n in _CONFIGURATION_ATTRS},
    **{n: ("coding_agent.workflow.jsonschema", n) for n in _JSONSCHEMA_ATTRS},
    **{n: ("coding_agent.workflow.parser", n) for n in _PARSER_ATTRS},
    **{
        n: ("coding_agent.workflow.schema", n)
        for n in __all__
        if n not in _CONFIGURATION_ATTRS | _JSONSCHEMA_ATTRS | _PARSER_ATTRS
    },
}
"""Lazy attribute targets (PEP 562); see the module docstring."""


def __getattr__(name: str) -> Any:
    """Resolve a package attribute from its defining submodule on first use."""
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module_name, attr_name = target
    return getattr(importlib.import_module(module_name), attr_name)


def __dir__() -> list[str]:
    """List the package's public attributes (the lazy ``__all__``)."""
    return sorted(__all__)
