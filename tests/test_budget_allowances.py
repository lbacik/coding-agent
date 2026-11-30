"""Ceiling and allowance arithmetic: the extracted pure concern.

Seam: ``coding_agent.runtime.budget_allowances`` — pure functions over the
Workflow and its Attempt Ceiling, no locks or ledger I/O.
"""

from __future__ import annotations

from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.budget_allowances import (
    ceiling_by_meter,
    effective_command_timeout,
    effective_model_timeout,
    is_reserved_step,
    meter_held,
    meter_spend,
    reserved_allowances,
    step_allowance,
    work_pool,
    worst_case_bound,
)
from coding_agent.runtime.ceilings import UsageTotals
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    FieldType,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)


def _step(
    step_id: str,
    *,
    limits: dict[str, float] | None = None,
    reserved: bool = False,
) -> WorkflowStep:
    results: dict[str, dict[str, FieldType]] = {}
    return WorkflowStep(
        id=step_id,
        agent=Agent(tools=("workspace-read",), results=results),
        max_executions=1,
        limits=dict(limits or {}),
        reserved=reserved,
        routes={
            "done": RouteTarget(end="completed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
            "error": RouteTarget(end="failed"),
        },
    )


def _workflow() -> Workflow:
    ceiling = AttemptCeiling(
        cost_usd=100.0,
        effective_tokens=1000.0,
        tool_calls=10.0,
        wall_clock_minutes=60.0,
    )
    return Workflow(
        id="wf",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:test"),
        ceiling=ceiling,
        start="main",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "main": _step("main", limits={"tool-calls": 4.0}),
            "reserve": _step(
                "reserve",
                limits={"cost-usd": 10.0, "effective-tokens": 100.0},
                reserved=True,
            ),
        },
    )


def test_reserved_allowances_cover_only_reserved_steps() -> None:
    workflow = _workflow()
    assert reserved_allowances(workflow) == {
        "reserve": {"cost-usd": 10.0, "effective-tokens": 100.0}
    }


def test_work_pool_subtracts_reserves_from_the_ceiling() -> None:
    workflow = _workflow()
    pool = work_pool(workflow)
    assert pool["cost-usd"] == 90.0
    assert pool["effective-tokens"] == 900.0
    assert pool["tool-calls"] == 10.0


def test_reserved_membership_and_step_allowance() -> None:
    workflow = _workflow()
    assert is_reserved_step(workflow, "reserve")
    assert not is_reserved_step(workflow, "main")
    assert not is_reserved_step(workflow, "missing")
    main = workflow.steps["main"]
    assert step_allowance(main) == {"tool-calls": 4.0}
    assert step_allowance(_step("bare")) is None


def test_ceiling_by_meter_reports_each_meter() -> None:
    workflow = _workflow()
    assert ceiling_by_meter(workflow.ceiling) == {
        "cost-usd": 100.0,
        "effective-tokens": 1000.0,
        "tool-calls": 10.0,
        "wall-clock-minutes": 60.0,
    }


def test_meter_spend_and_held_cover_the_four_meters() -> None:
    totals = UsageTotals(
        cost_usd=3.0, effective_tokens=40, tool_calls=2, input_tokens=40
    )
    assert meter_spend(totals, 120.0, "cost-usd") == 3.0
    assert meter_spend(totals, 120.0, "effective-tokens") == 40.0
    assert meter_spend(totals, 120.0, "tool-calls") == 2.0
    assert meter_spend(totals, 120.0, "wall-clock-minutes") == 2.0
    assert meter_held(7, 1.5, "effective-tokens") == 7.0
    assert meter_held(7, 1.5, "cost-usd") == 1.5
    assert meter_held(7, 1.5, "tool-calls") == 0.0
    assert meter_held(7, 1.5, "wall-clock-minutes") == 0.0


def test_worst_case_bound_needs_no_price_for_tokens() -> None:
    tokens, dollars = worst_case_bound(120, 30, None)
    assert tokens == 150
    assert dollars == 0.0


def test_worst_case_bound_prices_the_bound_where_pinned() -> None:
    prices = TokenPrices(input=1.0, output=2.0, cache_read=0.1, cache_write=1.0)
    tokens, dollars = worst_case_bound(10, 5, prices)
    assert tokens == 15
    assert dollars > 0.0


def test_timeouts_take_the_minimum_or_zero() -> None:
    assert effective_model_timeout(100.0, 300.0) == 100.0
    assert effective_model_timeout(500.0, 300.0) == 300.0
    assert effective_model_timeout(0.0, 300.0) == 0.0
    assert effective_command_timeout(100.0, 600.0) == 100.0
    assert effective_command_timeout(-1.0, 600.0) == 0.0
