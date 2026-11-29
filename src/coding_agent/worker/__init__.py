"""The Worker: intake, Selection-and-Claim and the poll loop.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §4 (the
Worker's lifecycle: startup in order, then the poll loop), §5 (Selection),
§6 (the Claim) and §16 (recovery and halts: unfinished Attempts settle
before the first selection, legacy unfinished Attempts refuse startup).

Matrix row ids: REC-11, OPC-8, OP-15, OP-16.

This package is lazy (PEP 562): importing it — including implicitly, by
importing any :mod:`coding_agent.worker` submodule — must not start the
poll loop's heavy imports. Attributes resolve from their defining
submodule on first use, so ``from coding_agent.worker import run_worker_loop``
keeps working.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "CREDENTIAL_REASON",
    "HALT_PIN_VIOLATION",
    "INFRASTRUCTURE_PREFIX",
    "MAX_CONSECUTIVE_INFRASTRUCTURE_FAILURES",
    "HaltPolicy",
    "HaltVerdict",
    "WorkerLoopConfig",
    "is_credential_reason",
    "is_infrastructure_reason",
    "is_pin_violation_reason",
    "run_worker_loop",
]

_HALT_POLICY_ATTRS = {"HaltPolicy", "HaltVerdict"}

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    **{n: ("coding_agent.worker.halt_policy", n) for n in _HALT_POLICY_ATTRS},
    **{
        n: ("coding_agent.worker.run", n)
        for n in __all__
        if n not in _HALT_POLICY_ATTRS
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
