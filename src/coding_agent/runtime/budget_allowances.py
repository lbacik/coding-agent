"""Ceiling and allowance arithmetic for the Attempt budgets (§11).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (Attempt
Ceiling and Step Allowances, Reserved Steps and the Work Pool, admission
with holds, deadlines and the output cap).

This is the ceiling-and-allowance concern of ``AttemptBudgets``: pure
arithmetic over the Workflow and its Attempt Ceiling — Reserved allowances,
the Work Pool, per-step allowances, meter spend and held-cost helpers, the
worst-case admission bound and the code-owned timeout floors. No locks, no
Run Ledger I/O, no mutable meter state: ``AttemptBudgets`` in
:mod:`coding_agent.runtime.step_limits` owns the live totals and delegates
here for the arithmetic, keeping its public interface unchanged.
"""

from __future__ import annotations

from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.ceilings import UsageTotals
from coding_agent.workflow.schema import METERS, AttemptCeiling, Workflow, WorkflowStep

__all__ = [
    "ceiling_by_meter",
    "effective_command_timeout",
    "effective_model_timeout",
    "is_reserved_step",
    "meter_held",
    "meter_spend",
    "reserved_allowances",
    "step_allowance",
    "work_pool",
    "worst_case_bound",
]


def reserved_allowances(workflow: Workflow) -> dict[str, dict[str, float]]:
    """The complete allowance of every Reserved Step, per meter (§11.3)."""
    return {
        step_id: dict(step.limits)
        for step_id, step in workflow.steps.items()
        if step.reserved
    }


def work_pool(workflow: Workflow) -> dict[str, float]:
    """The Work Pool: Attempt Ceiling minus Σ Reserved allowances (§11.3)."""
    ceiling = workflow.ceiling.by_meter()
    reserved = reserved_allowances(workflow)
    pool: dict[str, float] = {}
    for meter in METERS:
        pool[meter] = ceiling[meter] - sum(
            allow.get(meter, 0.0) for allow in reserved.values()
        )
    return pool


def is_reserved_step(workflow: Workflow, step_id: str) -> bool:
    """Whether ``step_id`` draws only on its own allowance (§11.3)."""
    step = workflow.steps.get(step_id)
    return step is not None and step.reserved


def step_allowance(step: WorkflowStep) -> dict[str, float] | None:
    """The step's Step Allowance, or ``None`` where it declares none (§11.2)."""
    if not step.limits:
        return None
    return dict(step.limits)


def ceiling_by_meter(ceiling: AttemptCeiling) -> dict[str, float]:
    """The Attempt Ceiling as meter name to allowance."""
    return ceiling.by_meter()


def meter_spend(totals: UsageTotals, elapsed_seconds: float, meter: str) -> float:
    """Spend on ``meter`` for settled totals plus a wall-clock reading."""
    if meter == "cost-usd":
        return totals.cost_usd
    if meter == "effective-tokens":
        return float(totals.effective_tokens)
    if meter == "tool-calls":
        return float(totals.tool_calls)
    if meter == "wall-clock-minutes":
        return elapsed_seconds / 60.0
    raise ValueError(f"unknown meter {meter!r}")


def meter_held(held_tokens: int, held_cost: float, meter: str) -> float:
    """In-flight held spend counting on ``meter``."""
    if meter == "cost-usd":
        return held_cost
    if meter == "effective-tokens":
        return float(held_tokens)
    if meter == "tool-calls":
        return 0.0
    if meter == "wall-clock-minutes":
        return 0.0
    raise ValueError(f"unknown meter {meter!r}")


def worst_case_bound(
    estimate_tokens: int,
    output_cap: int,
    prices: TokenPrices | None,
    *,
    is_gateway: bool = False,
) -> tuple[int, float]:
    """The admission bound for one model request (§11.4).

    The local context estimate priced as uncached input, plus the request's
    output cap. Returns ``(bound_tokens, bound_cost_usd)``: the token bound
    counts against the ``effective-tokens`` meter, the dollar bound against
    ``cost-usd``. Where no price is bound (the unit-test seam) the dollar
    bound is zero but the token bound still applies.

    A gateway pin prices its context estimate at max(input, cache-write)
    (step-workflow contract §11.4), so Admission and settlement agree: the
    estimate may include an unreported cache write. Direct pins price the
    estimate at the plain input rate, unchanged. The arithmetic lives in
    :mod:`coding_agent.runtime.context_budget` (the single pricing core);
    this keeps the ``TokenPrices | None`` seam.
    """
    from coding_agent.runtime.context_budget import priced_bound

    if prices is None:
        bound_tokens, _ = priced_bound(
            estimate_tokens,
            output_cap,
            input_price=0.0,
            output_price=0.0,
            cache_write_price=0.0,
            is_gateway=False,
        )
        return bound_tokens, 0.0
    return priced_bound(
        estimate_tokens,
        output_cap,
        input_price=prices.input,
        output_price=prices.output,
        cache_write_price=prices.cache_write,
        is_gateway=is_gateway,
    )


def effective_model_timeout(
    remaining_wall_seconds: float, code_owned_seconds: float
) -> float:
    """One model request's timeout: min(code-owned, remaining) (§11.5)."""
    if remaining_wall_seconds <= 0:
        return 0.0
    return min(code_owned_seconds, remaining_wall_seconds)


def effective_command_timeout(
    remaining_wall_seconds: float, code_owned_seconds: float
) -> float:
    """One command's timeout: min(code-owned, remaining) (§11.5)."""
    if remaining_wall_seconds <= 0:
        return 0.0
    return min(code_owned_seconds, remaining_wall_seconds)
