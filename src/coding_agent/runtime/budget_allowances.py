"""Ceiling and allowance arithmetic for the Attempt budgets (§11).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (Attempt
Ceiling and Step Allowances, Reserved Steps and the Work Pool, admission
with holds, deadlines and the output cap).

This is the ceiling-and-allowance concern of ``AttemptBudgets``: pure
arithmetic over the Workflow and its Attempt Ceiling — Reserved allowances,
the Work Pool, per-step allowances, meter spend and held-cost helpers, the
worst-case admission bound, the code-owned timeout floors, and the
crossed-limit evaluation over one :class:`MeterReading` (which scopes
constrain a step, which of them a prospective spend crosses, and the room
left in each). No locks, no Run Ledger I/O, no mutable meter state:
``AttemptBudgets`` in :mod:`coding_agent.runtime.step_limits` takes one
consistent reading under its lock and delegates here for the arithmetic,
keeping its public interface unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.ceilings import UsageTotals
from coding_agent.workflow.schema import METERS, AttemptCeiling, Workflow, WorkflowStep

__all__ = [
    "ATTEMPT_SCOPE",
    "BEFORE_REQUEST",
    "DEADLINE_MOMENT",
    "ENTRY_REFUSAL",
    "RESERVE_SCOPE",
    "SCOPE_PRECEDENCE",
    "STEP_SCOPE",
    "TOOL_CALL_MOMENT",
    "WORK_POOL_SCOPE",
    "LimitFact",
    "LimitMoment",
    "LimitScope",
    "MeterReading",
    "ScopeSpend",
    "ceiling_by_meter",
    "constraining_scopes",
    "crossed_limit",
    "effective_command_timeout",
    "effective_model_timeout",
    "is_reserved_step",
    "meter_held",
    "meter_spend",
    "non_reserved_deadline_minutes",
    "remaining_tool_calls",
    "remaining_wall_seconds",
    "reserved_allowances",
    "step_allowance",
    "work_pool",
    "worst_case_bound",
]


LimitScope = str
"""One of ``step``, ``work-pool``, ``reserve``, ``attempt-ceiling``."""

LimitMoment = str
"""One of ``before-request``, ``tool-call``, ``deadline``, ``entry-refusal``."""

BEFORE_REQUEST: LimitMoment = "before-request"
TOOL_CALL_MOMENT: LimitMoment = "tool-call"
DEADLINE_MOMENT: LimitMoment = "deadline"
ENTRY_REFUSAL: LimitMoment = "entry-refusal"

STEP_SCOPE: LimitScope = "step"
WORK_POOL_SCOPE: LimitScope = "work-pool"
RESERVE_SCOPE: LimitScope = "reserve"
ATTEMPT_SCOPE: LimitScope = "attempt-ceiling"

SCOPE_PRECEDENCE: dict[str, int] = {
    ATTEMPT_SCOPE: 0,
    WORK_POOL_SCOPE: 1,
    RESERVE_SCOPE: 1,
    STEP_SCOPE: 2,
    "execution-ceiling": 3,
}
"""Primary-reason order (§11.7): process interruption outranks everything and
is decided outside this module; among limits the Attempt Ceiling beats the
Work Pool / reserve, which beats the Step Allowance, which beats the
Execution Ceiling."""


@dataclass(frozen=True)
class LimitFact:
    """One ``limit-exceeded`` fact (§11.7).

    ``scope`` is the primary scope (precedence order above); ``dimensions``
    names every meter crossed; ``limit`` carries the crossed limit value per
    crossed meter; ``spend`` carries the spend per crossed meter;
    ``moment`` is one of the four admission moments.
    """

    scope: str
    dimensions: tuple[str, ...]
    limit: dict[str, float]
    spend: dict[str, float]
    moment: str

    def to_dict(self) -> dict[str, object]:
        """The JSON-stable record stored on the Step Execution (§13.2)."""
        return {
            "scope": self.scope,
            "dimensions": list(self.dimensions),
            "limit": dict(self.limit),
            "spend": dict(self.spend),
            "moment": self.moment,
        }


@dataclass(frozen=True)
class ScopeSpend:
    """One scope constraining a step: its allowance per meter and its spend."""

    scope: LimitScope
    limit: Mapping[str, float]
    spent: UsageTotals


@dataclass(frozen=True)
class MeterReading:
    """One consistent reading of everything constraining one step (§11.2–§11.6).

    Taken under the meter lock, so every scope, the in-flight holds and both
    clocks describe the same instant. ``step_elapsed`` is the step's own
    summed Step Execution durations (§11.2); every other scope runs on
    ``attempt_elapsed`` from opening (§11.6). ``non_reserved_deadline_minutes``
    is where non-reserved model work stops: the Attempt deadline minus the
    reserved minutes (§11.3).
    """

    scopes: tuple[ScopeSpend, ...]
    held_tokens: int
    held_cost: float
    attempt_elapsed: float
    step_elapsed: float
    step_reserved: bool
    non_reserved_deadline_minutes: float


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


def non_reserved_deadline_minutes(
    ceiling: AttemptCeiling, workflow: Workflow
) -> float:
    """Non-reserved model work stops at the deadline minus reserves (§11.3)."""
    reserved_minutes = sum(
        allow.get("wall-clock-minutes", 0.0)
        for allow in reserved_allowances(workflow).values()
    )
    return ceiling.by_meter()["wall-clock-minutes"] - reserved_minutes


def constraining_scopes(
    workflow: Workflow,
    ceiling: AttemptCeiling,
    step_id: str,
    *,
    step_spent: UsageTotals,
    pool_spent: UsageTotals,
    attempt_spent: UsageTotals,
) -> tuple[ScopeSpend, ...]:
    """Every scope constraining ``step_id``, with its spend (§11.2, §11.3).

    A Reserved Step draws only on its own allowance; every other step draws
    on the shared Work Pool, plus its Step Allowance where it declares one.
    Every step additionally draws on the Attempt Ceiling (§11.6).
    """
    step = workflow.steps.get(step_id)
    scopes: list[ScopeSpend] = []
    if step is not None and step.reserved:
        scopes.append(ScopeSpend(RESERVE_SCOPE, dict(step.limits), step_spent))
    else:
        scopes.append(ScopeSpend(WORK_POOL_SCOPE, work_pool(workflow), pool_spent))
        if step is not None and step.limits:
            scopes.append(ScopeSpend(STEP_SCOPE, dict(step.limits), step_spent))
    scopes.append(ScopeSpend(ATTEMPT_SCOPE, ceiling.by_meter(), attempt_spent))
    return tuple(scopes)


def _scope_elapsed(reading: MeterReading, scope: LimitScope) -> float:
    """The clock a scope runs on: the step's own, or the Attempt's (§11.2)."""
    if scope in (STEP_SCOPE, RESERVE_SCOPE):
        return reading.step_elapsed
    return reading.attempt_elapsed


def _wall_clock_allowance(
    reading: MeterReading, scope: LimitScope, allowance: float
) -> float:
    """A non-reserved step's Work Pool deadline excludes the reserves (§11.3)."""
    if scope == WORK_POOL_SCOPE and not reading.step_reserved:
        return reading.non_reserved_deadline_minutes
    return allowance


def crossed_limit(
    reading: MeterReading,
    *,
    moment: LimitMoment,
    extra_tokens: int = 0,
    extra_cost: float = 0.0,
    extra_tools: int = 0,
    extra_seconds: float = 0.0,
) -> LimitFact | None:
    """The primary fact where ``extra_*`` would cross any scope, else None.

    ``extra_*`` is the prospective spend (the worst-case bound for
    admission, the elapsed overrun for deadlines); in-flight holds count
    against the token and dollar meters. Every crossed meter in every
    crossed scope is collected; the primary scope follows §11.7 precedence
    and the fact carries every crossed dimension with that scope's limit
    and the current spend.
    """
    candidates: list[tuple[str, str, float, float]] = []
    for scope_spend in reading.scopes:
        scope = scope_spend.scope
        elapsed = _scope_elapsed(reading, scope)
        for meter in METERS:
            allowance = float(scope_spend.limit.get(meter, float("inf")))
            if allowance == float("inf"):
                continue
            used = meter_spend(scope_spend.spent, elapsed + extra_seconds, meter)
            held = meter_held(reading.held_tokens, reading.held_cost, meter)
            if meter == "effective-tokens":
                used += extra_tokens + held
            elif meter == "cost-usd":
                used += extra_cost + held
            elif meter == "tool-calls":
                used += extra_tools + held
            elif meter == "wall-clock-minutes":
                allowance = _wall_clock_allowance(reading, scope, allowance)
            if used > allowance:
                spend_now = meter_spend(scope_spend.spent, elapsed, meter)
                candidates.append((scope, meter, allowance, spend_now))
    if not candidates:
        return None
    candidates.sort(key=lambda item: SCOPE_PRECEDENCE.get(item[0], 99))
    primary = candidates[0][0]
    dimensions = tuple(sorted({meter for _, meter, _, _ in candidates}))
    limit_map = {meter: lim for scope, meter, lim, _ in candidates if scope == primary}
    for _, meter, lim, _ in candidates:
        if meter in dimensions and meter not in limit_map:
            limit_map[meter] = lim
    spend_map = {meter: spent for _, meter, _, spent in candidates if meter in dimensions}
    return LimitFact(
        scope=primary,
        dimensions=dimensions,
        limit=limit_map,
        spend=spend_map,
        moment=moment,
    )


def remaining_tool_calls(reading: MeterReading) -> int:
    """The minimum remaining ``tool-calls`` room over every scope (§11.5).

    A scope declaring no ``tool-calls`` allowance does not constrain the
    count; the Attempt Ceiling always declares it (§11.2), so the bound is
    finite.
    """
    candidates: list[float] = []
    for scope_spend in reading.scopes:
        if "tool-calls" not in scope_spend.limit:
            continue
        allowance = float(scope_spend.limit["tool-calls"])
        candidates.append(max(0.0, allowance - float(scope_spend.spent.tool_calls)))
    if not candidates:
        return 0
    return int(min(candidates))


def remaining_wall_seconds(reading: MeterReading) -> float:
    """The minimum remaining model-work time over every scope, in seconds.

    Non-reserved steps stop at the Attempt deadline minus the reserved
    minutes (§11.3, LIM-16).
    """
    candidates: list[float] = []
    for scope_spend in reading.scopes:
        if "wall-clock-minutes" not in scope_spend.limit:
            continue
        allowance = _wall_clock_allowance(
            reading,
            scope_spend.scope,
            float(scope_spend.limit["wall-clock-minutes"]),
        )
        elapsed = _scope_elapsed(reading, scope_spend.scope)
        candidates.append(max(0.0, allowance * 60.0 - elapsed))
    if not candidates:
        return float("inf")
    return min(candidates)
