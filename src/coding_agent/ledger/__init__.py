"""The Run Ledger: the only durable state a Worker keeps.

Contract: ``docs/contract/mvp-runtime-contract.md`` §10 (the review
snapshot is the first external write), §13 (the write sequence keyed by
``(attempt_id, write_kind)`` with ``intent`` or ``receipt`` status), §17
("Storage": one SQLite file on the state volume, WAL mode with
``synchronous=FULL``, tables created with ``CREATE TABLE IF NOT EXISTS``,
no schema version) and §14 ("Recording before publishing": every Terminal
Outcome is recorded before its first write, per ADR 0017).

MVP row ids: C-GRF-1 (the graph's durable side), REC-OUT-1, REC-OUT-2,
L3-DEL-19, L3-DEL-20, L3-ERR-9, L3-ERR-10.

``RunLedger`` moved here from ``coding_agent.runtime.progress`` in M1; that
module was removed in M2 when the step subgraph took over the progress,
soft-stall and verification-reserve policy.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "ADMISSION_HOLD_CHARGED",
    "ADMISSION_HOLD_HELD",
    "ADMISSION_HOLD_SETTLED",
    "CLAIM_CONFIRMED",
    "FINISHED",
    "LEDGER_SCHEMA_VERSION",
    "OPEN",
    "OUTCOME_RECORDED",
    "RELEASED",
    "STEP_EFFECT_STATUS_INTENT",
    "STEP_EFFECT_STATUS_NOT_PERFORMED",
    "STEP_EFFECT_STATUS_RECEIPT",
    "STEP_EXECUTION_ENDED",
    "STEP_EXECUTION_INTERRUPTED",
    "STEP_EXECUTION_OPEN",
    "STEP_TRANSITION_END",
    "STEP_TRANSITION_REFUSED",
    "STEP_TRANSITION_ROUTE",
    "AdmissionHoldRecord",
    "AttemptRecord",
    "BudgetSnapshot",
    "LedgerRecord",
    "OutcomeRecord",
    "RunLedger",
    "RunLedgerReader",
    "StepEffectRecord",
    "StepExecutionRecord",
    "StepTransitionRecord",
    "digest_effect_payload",
    "open_offline_ledger",
    "step_effect_key",
]

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "open_offline_ledger": ("coding_agent.ledger.offline", "open_offline_ledger"),
    "RunLedgerReader": ("coding_agent.ledger.reader", "RunLedgerReader"),
    "ADMISSION_HOLD_CHARGED": ("coding_agent.ledger.store", "ADMISSION_HOLD_CHARGED"),
    "ADMISSION_HOLD_HELD": ("coding_agent.ledger.store", "ADMISSION_HOLD_HELD"),
    "ADMISSION_HOLD_SETTLED": ("coding_agent.ledger.store", "ADMISSION_HOLD_SETTLED"),
    "CLAIM_CONFIRMED": ("coding_agent.ledger.store", "CLAIM_CONFIRMED"),
    "FINISHED": ("coding_agent.ledger.store", "FINISHED"),
    "LEDGER_SCHEMA_VERSION": ("coding_agent.ledger.store", "LEDGER_SCHEMA_VERSION"),
    "OPEN": ("coding_agent.ledger.store", "OPEN"),
    "OUTCOME_RECORDED": ("coding_agent.ledger.store", "OUTCOME_RECORDED"),
    "RELEASED": ("coding_agent.ledger.store", "RELEASED"),
    "STEP_EFFECT_STATUS_INTENT": (
        "coding_agent.ledger.store",
        "STEP_EFFECT_STATUS_INTENT",
    ),
    "STEP_EFFECT_STATUS_NOT_PERFORMED": (
        "coding_agent.ledger.store",
        "STEP_EFFECT_STATUS_NOT_PERFORMED",
    ),
    "STEP_EFFECT_STATUS_RECEIPT": (
        "coding_agent.ledger.store",
        "STEP_EFFECT_STATUS_RECEIPT",
    ),
    "STEP_EXECUTION_ENDED": ("coding_agent.ledger.store", "STEP_EXECUTION_ENDED"),
    "STEP_EXECUTION_INTERRUPTED": (
        "coding_agent.ledger.store",
        "STEP_EXECUTION_INTERRUPTED",
    ),
    "STEP_EXECUTION_OPEN": ("coding_agent.ledger.store", "STEP_EXECUTION_OPEN"),
    "STEP_TRANSITION_END": ("coding_agent.ledger.store", "STEP_TRANSITION_END"),
    "STEP_TRANSITION_REFUSED": ("coding_agent.ledger.store", "STEP_TRANSITION_REFUSED"),
    "STEP_TRANSITION_ROUTE": ("coding_agent.ledger.store", "STEP_TRANSITION_ROUTE"),
    "AdmissionHoldRecord": ("coding_agent.ledger.store", "AdmissionHoldRecord"),
    "AttemptRecord": ("coding_agent.ledger.store", "AttemptRecord"),
    "BudgetSnapshot": ("coding_agent.ledger.store", "BudgetSnapshot"),
    "LedgerRecord": ("coding_agent.ledger.store", "LedgerRecord"),
    "OutcomeRecord": ("coding_agent.ledger.store", "OutcomeRecord"),
    "RunLedger": ("coding_agent.ledger.store", "RunLedger"),
    "StepEffectRecord": ("coding_agent.ledger.store", "StepEffectRecord"),
    "StepExecutionRecord": ("coding_agent.ledger.store", "StepExecutionRecord"),
    "StepTransitionRecord": ("coding_agent.ledger.store", "StepTransitionRecord"),
    "digest_effect_payload": ("coding_agent.ledger.store", "digest_effect_payload"),
    "step_effect_key": ("coding_agent.ledger.store", "step_effect_key"),
}
"""Lazy attribute targets: importing this package stays light.

``coding_agent.ledger.reader`` (used by the operator read path) imports
without the write side: the eager ``store``/``offline`` imports used to run
on every ``import coding_agent.ledger.*`` because importing a submodule
executes the parent package first. Attributes resolve on first use (PEP
562), so ``from coding_agent.ledger import RunLedger`` keeps working.
"""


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
