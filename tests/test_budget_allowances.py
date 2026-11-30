"""Ceiling and allowance arithmetic: the extracted pure concern.

Seam: ``coding_agent.runtime.budget_allowances`` — pure functions over the
Workflow and its Attempt Ceiling, no locks or ledger I/O. The crossed-limit
evaluation and the remaining room run on a hand-built ``MeterReading``.
"""

from __future__ import annotations

from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.budget_allowances import (
    ATTEMPT_SCOPE,
    BEFORE_REQUEST,
    RESERVE_SCOPE,
    STEP_SCOPE,
    WORK_POOL_SCOPE,
    MeterReading,
    ceiling_by_meter,
    constraining_scopes,
    crossed_limit,
    effective_command_timeout,
    effective_model_timeout,
    is_reserved_step,
    meter_held,
    meter_spend,
    non_reserved_deadline_minutes,
    remaining_tool_calls,
    remaining_wall_seconds,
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


def _reading(
    workflow: Workflow,
    step_id: str,
    *,
    step_spent: UsageTotals | None = None,
    pool_spent: UsageTotals | None = None,
    attempt_spent: UsageTotals | None = None,
    held_tokens: int = 0,
    held_cost: float = 0.0,
    attempt_elapsed: float = 0.0,
    step_elapsed: float = 0.0,
) -> MeterReading:
    return MeterReading(
        scopes=constraining_scopes(
            workflow,
            workflow.ceiling,
            step_id,
            step_spent=step_spent or UsageTotals(),
            pool_spent=pool_spent or UsageTotals(),
            attempt_spent=attempt_spent or UsageTotals(),
        ),
        held_tokens=held_tokens,
        held_cost=held_cost,
        attempt_elapsed=attempt_elapsed,
        step_elapsed=step_elapsed,
        step_reserved=is_reserved_step(workflow, step_id),
        non_reserved_deadline_minutes=non_reserved_deadline_minutes(
            workflow.ceiling, workflow
        ),
    )


def test_scopes_follow_reserved_membership() -> None:
    workflow = _workflow()
    main = [scope.scope for scope in _reading(workflow, "main").scopes]
    reserve = [scope.scope for scope in _reading(workflow, "reserve").scopes]
    bare = [scope.scope for scope in _reading(workflow, "missing").scopes]
    assert main == [WORK_POOL_SCOPE, STEP_SCOPE, ATTEMPT_SCOPE]
    assert reserve == [RESERVE_SCOPE, ATTEMPT_SCOPE]
    assert bare == [WORK_POOL_SCOPE, ATTEMPT_SCOPE]


def test_non_reserved_deadline_excludes_reserved_minutes() -> None:
    workflow = _workflow()
    workflow.steps["reserve"].limits["wall-clock-minutes"] = 15.0
    assert non_reserved_deadline_minutes(workflow.ceiling, workflow) == 45.0


def test_nothing_crossed_within_every_scope() -> None:
    reading = _reading(_workflow(), "main", step_spent=UsageTotals(tool_calls=3))
    assert crossed_limit(reading, moment=BEFORE_REQUEST) is None


def test_held_and_extra_spend_count_toward_the_pool() -> None:
    workflow = _workflow()
    reading = _reading(
        workflow, "main", pool_spent=UsageTotals(effective_tokens=800), held_tokens=50
    )
    assert crossed_limit(reading, moment=BEFORE_REQUEST, extra_tokens=50) is None
    fact = crossed_limit(reading, moment=BEFORE_REQUEST, extra_tokens=51)
    assert fact is not None
    assert fact.scope == WORK_POOL_SCOPE
    assert fact.dimensions == ("effective-tokens",)
    assert fact.limit == {"effective-tokens": 900.0}
    assert fact.spend == {"effective-tokens": 800.0}
    assert fact.moment == BEFORE_REQUEST


def test_attempt_ceiling_outranks_every_other_scope() -> None:
    spent = UsageTotals(tool_calls=11)
    reading = _reading(
        _workflow(), "main", step_spent=spent, pool_spent=spent, attempt_spent=spent
    )
    fact = crossed_limit(reading, moment="tool-call")
    assert fact is not None
    assert fact.scope == ATTEMPT_SCOPE
    assert fact.limit == {"tool-calls": 10.0}
    assert fact.spend == {"tool-calls": 11.0}


def test_step_scope_runs_on_the_step_clock() -> None:
    workflow = _workflow()
    workflow.steps["main"].limits["wall-clock-minutes"] = 1.0
    late_attempt = _reading(workflow, "main", attempt_elapsed=50.0 * 60)
    assert crossed_limit(late_attempt, moment="deadline") is None
    late_step = _reading(workflow, "main", step_elapsed=61.0)
    fact = crossed_limit(late_step, moment="deadline")
    assert fact is not None
    assert fact.scope == STEP_SCOPE
    assert fact.dimensions == ("wall-clock-minutes",)


def test_remaining_tool_calls_take_the_tightest_scope() -> None:
    workflow = _workflow()
    reading = _reading(
        workflow,
        "main",
        step_spent=UsageTotals(tool_calls=1),
        pool_spent=UsageTotals(tool_calls=1),
        attempt_spent=UsageTotals(tool_calls=8),
    )
    assert remaining_tool_calls(reading) == 2
    assert remaining_tool_calls(_reading(workflow, "main")) == 4


def test_remaining_wall_seconds_stop_non_reserved_work_before_reserves() -> None:
    workflow = _workflow()
    workflow.steps["reserve"].limits["wall-clock-minutes"] = 15.0
    main = _reading(workflow, "main", attempt_elapsed=600.0)
    assert remaining_wall_seconds(main) == 45.0 * 60 - 600.0
    reserve = _reading(workflow, "reserve", attempt_elapsed=600.0, step_elapsed=60.0)
    assert remaining_wall_seconds(reserve) == 15.0 * 60 - 60.0
