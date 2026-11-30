"""Admission and holds: the extracted hold lifecycle concern.

Seam: ``coding_agent.runtime.budget_holds`` — the scoped
:class:`AdmissionHold` plus the :class:`HoldRegistry` owning the live
holds. Hold behaviour is observed through the ``AttemptBudgets`` public
interface (``admit_hold`` / ``settle_hold`` / ``charge_hold``); registry
mechanics are tested directly.
"""

from __future__ import annotations

import time

from coding_agent.runtime.budget_holds import (
    HoldRegistry,
    normalize_hold_origin,
)
from coding_agent.runtime.ceilings import UsageTotals
from coding_agent.runtime.step_limits import build_budgets
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    FieldType,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)


def _workflow() -> Workflow:
    results: dict[str, dict[str, FieldType]] = {}
    ceiling = AttemptCeiling(
        cost_usd=100000.0,
        effective_tokens=100000.0,
        tool_calls=10000.0,
        wall_clock_minutes=600.0,
    )
    step = WorkflowStep(
        id="main",
        agent=Agent(tools=("workspace-read",), results=results),
        max_executions=1,
        limits={},
        reserved=False,
        routes={
            "done": RouteTarget(end="completed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
            "error": RouteTarget(end="failed"),
        },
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
        steps={"main": step},
    )


def test_unknown_origin_falls_back_to_main() -> None:
    assert normalize_hold_origin("main") == "main"
    assert normalize_hold_origin("subagent") == "subagent"
    assert normalize_hold_origin("mystery") == "main"
    assert normalize_hold_origin(None) == "main"


def test_registry_tracks_only_open_holds() -> None:
    from coding_agent.runtime.budget_holds import AdmissionHold

    registry = HoldRegistry()
    assert registry.open_hold_ids() == ()
    assert registry.hold_bound("missing") is None

    budgets = build_budgets(
        _workflow(), prices=None, opened_at=time.monotonic(), clock=time.monotonic
    )
    fact, hold = budgets.admit_hold("main", 10)
    assert fact is None
    assert hold is not None
    registry.register(hold.hold_id, hold)
    assert registry.open_hold_ids() == (hold.hold_id,)
    assert registry.open_hold(hold.hold_id) is hold
    assert registry.hold_bound(hold.hold_id) == (
        hold.bound_tokens,
        hold.bound_cost_usd,
    )
    tokens, _ = registry.held_totals()
    assert tokens == hold.bound_tokens
    hold.close()
    assert registry.open_hold_ids() == ()
    assert registry.open_hold(hold.hold_id) is None
    assert registry.hold_bound(hold.hold_id) is None
    assert isinstance(hold, AdmissionHold)


def test_admitted_hold_settles_actual_and_repeats_are_noops() -> None:
    budgets = build_budgets(
        _workflow(), prices=None, opened_at=time.monotonic(), clock=time.monotonic
    )
    fact, hold = budgets.admit_hold("main", 10)
    assert fact is None
    assert hold is not None
    before = budgets.attempt_totals()
    after = hold.settle(UsageTotals(input_tokens=3, output_tokens=2, effective_tokens=5))
    assert after.effective_tokens == before.effective_tokens + 5
    repeated = hold.settle(UsageTotals(effective_tokens=99))
    assert repeated == after


def test_closed_hold_settles_empty_and_charges_only_once() -> None:
    budgets = build_budgets(
        _workflow(), prices=None, opened_at=time.monotonic(), clock=time.monotonic
    )
    _, hold = budgets.admit_hold("main", 10)
    assert hold is not None
    bound = (hold.bound_tokens, hold.bound_cost_usd)
    assert bound[0] > 0
    closed = hold.close()
    assert closed == budgets.attempt_totals()
    # Charging after close is a safe no-op: the worst case is not booked twice.
    assert hold.charge() == closed
