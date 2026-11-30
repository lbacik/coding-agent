"""Charging and snapshots: the extracted context-ledger concern.

Seam: ``coding_agent.runtime.budget_charges`` — the :class:`SpendLedger`
booking settled spend, worst-case charges and tool calls, the
main-conversation context ledger (:class:`MainContext`), the per-response
charging cell builder, and the readable-payload restore helpers.
``AttemptBudgets`` keeps its public spend and snapshot methods and delegates
here.
"""

from __future__ import annotations

from coding_agent.runtime.budget_charges import (
    MainContext,
    SpendLedger,
    as_count,
    as_dollars,
    by_origin_from_readable,
    cell_from_totals,
    restore_counter,
    should_record_origin_cell,
    usage_totals_from_readable,
)
from coding_agent.runtime.ceilings import ORIGINS, OriginCell, UsageTotals
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    FieldType,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)


def test_context_estimate_used_and_peak() -> None:
    context = MainContext()
    context.note_estimate(120, "main", basis="anchored")
    assert context.snapshot()["estimate_basis"] == "anchored"
    context.note_estimate(90, "main", basis="bogus")
    assert context.snapshot()["estimate_basis"] == "estimated"
    context.note_used(100, "main")
    context.note_used(140, "main")
    assert context.snapshot()["used"] == 140
    assert context.snapshot()["peak"] == 140
    context.note_used(None, "main")
    assert context.snapshot()["used"] is None
    assert context.snapshot()["peak"] == 140


def test_context_cache_counters_and_reset_keep_the_peak() -> None:
    context = MainContext()
    context.note_used(50, "main")
    context.note_cache_hit(10, 40, "main")
    context.note_cache_missing("main")
    snapshot = context.snapshot()
    assert snapshot["cache_read"] == 10
    assert snapshot["cache_input"] == 40
    assert snapshot["responses_without_usage"] == 1
    context.reset("next")
    assert context.snapshot()["used"] is None
    assert context.snapshot()["estimate"] is None
    assert context.snapshot()["peak"] == 50
    assert context.snapshot()["conversation"] == "next"


def test_context_restore_keeps_peak_and_counters() -> None:
    context = MainContext()
    context.restore(
        {
            "used": 80,
            "peak": 90,
            "estimate": 70,
            "estimate_basis": "anchored",
            "conversation": "main",
            "cache_read": 5,
            "cache_input": 20,
            "responses_without_usage": 2,
        }
    )
    snapshot = context.snapshot()
    assert snapshot["used"] == 80
    assert snapshot["peak"] == 90
    assert snapshot["cache_read"] == 5
    context.restore(None)
    assert context.snapshot()["peak"] == 90


def test_charging_cell_records_only_real_spend() -> None:
    assert not should_record_origin_cell(UsageTotals())
    assert should_record_origin_cell(UsageTotals(), responses=1)
    assert should_record_origin_cell(UsageTotals(effective_tokens=3))
    cell = cell_from_totals(
        UsageTotals(input_tokens=4, output_tokens=6, effective_tokens=10),
        responses=1,
        responses_without_usage=0,
    )
    assert cell.input_tokens == 4
    assert cell.output_tokens == 6
    assert cell.effective_tokens == 10
    assert cell.responses == 1


def test_readable_helpers_default_to_zero() -> None:
    assert restore_counter(True) == 0
    assert restore_counter(-3) == 0
    assert restore_counter(4) == 4
    assert as_count(True) == 0
    assert as_count(7.9) == 7
    assert as_count("nope") == 0
    assert as_dollars(True) == 0.0
    assert as_dollars(3) == 3.0
    assert as_dollars("nope") == 0.0


def test_usage_and_origin_round_trip() -> None:
    totals = usage_totals_from_readable(
        {
            "tokens": 9,
            "input_tokens": 4,
            "output_tokens": 5,
            "effective_tokens": 9,
            "cost_usd": 1.5,
            "tool_calls": 2,
        }
    )
    assert totals.input_tokens == 4
    assert totals.effective_tokens == 9
    assert totals.cost_usd == 1.5
    assert totals.tool_calls == 2
    assert by_origin_from_readable(None) is None
    assert by_origin_from_readable({}) is None
    assert by_origin_from_readable({"by_origin": {}}) is None
    # A well-formed readable payload restores every origin cell.
    payload = {"by_origin": {origin: OriginCell().as_readable() for origin in ORIGINS}}
    restored = by_origin_from_readable(payload)
    assert restored is not None
    assert set(restored.keys()) == set(ORIGINS)


def _workflow() -> Workflow:
    results: dict[str, dict[str, FieldType]] = {}

    def _step(step_id: str, *, reserved: bool) -> WorkflowStep:
        return WorkflowStep(
            id=step_id,
            agent=Agent(tools=("workspace-read",), results=results),
            max_executions=1,
            limits={"cost-usd": 1.0} if reserved else {},
            reserved=reserved,
            routes={"done": RouteTarget(end="completed")},
        )

    return Workflow(
        id="wf",
        model="sonnet",
        input=InputDecl(type="issue", label="agent:test"),
        ceiling=AttemptCeiling(
            cost_usd=10.0, effective_tokens=1000.0, tool_calls=10.0, wall_clock_minutes=60.0
        ),
        start="main",
        defaults_routes={"error": RouteTarget(end="failed")},
        steps={
            "main": _step("main", reserved=False),
            "reserve": _step("reserve", reserved=True),
        },
    )


def test_ledger_books_settled_spend_per_step_and_origin() -> None:
    spend = SpendLedger()
    delta = UsageTotals(input_tokens=10, effective_tokens=10, cost_usd=0.1)

    totals = spend.book_settled("main", delta, origin="subagent", responses=1)

    assert totals == delta
    assert spend.attempt == delta
    assert spend.step_totals("main") == delta
    assert spend.step_by_origin("main")["subagent"].responses == 1
    assert spend.step_by_origin("main")["main"] == OriginCell()


def test_ledger_skips_the_origin_cell_for_an_empty_settlement() -> None:
    spend = SpendLedger()
    spend.book_settled("main", UsageTotals(), origin="main")
    assert spend.per_step == {"main": UsageTotals()}
    assert spend.origin_cells == {}


def test_ledger_books_tool_calls_and_worst_cases() -> None:
    spend = SpendLedger()
    spend.book_tool_calls("main", 3, origin="nonsense")
    spend.book_worst_case(
        "main", origin="main", bound_tokens=50, bound_cost_usd=0.5, response_arrived=False
    )
    assert spend.attempt.tool_calls == 3
    assert spend.attempt.effective_tokens == 50
    cell = spend.step_by_origin("main")["main"]
    assert cell.tool_calls == 3
    assert cell.requests_without_response == 1


def test_pool_spend_excludes_reserved_steps() -> None:
    spend = SpendLedger()
    spend.book_settled("main", UsageTotals(cost_usd=1.0), origin="main")
    spend.book_settled("reserve", UsageTotals(cost_usd=2.0), origin="main")
    spend.book_settled("gone", UsageTotals(cost_usd=4.0), origin="main")
    assert spend.pool_spent(_workflow()).cost_usd == 5.0
    assert spend.attempt.cost_usd == 7.0


def test_ledger_restore_keeps_or_disables_origin_cells() -> None:
    spend = SpendLedger()
    spend.book_settled("main", UsageTotals(cost_usd=1.0), origin="main")
    restored_total = UsageTotals(cost_usd=3.0)
    cells = {origin: OriginCell(responses=2) for origin in ORIGINS}

    spend.restore(restored_total, cells)

    assert spend.attempt == restored_total
    assert spend.per_step == {}
    by_origin = spend.attempt_by_origin()
    assert by_origin is not None
    assert all(cell.responses == 2 for cell in by_origin.values())

    spend.restore(restored_total, None)
    assert not spend.origins_enabled
    assert spend.attempt_by_origin() is None
    spend.book_settled("main", UsageTotals(cost_usd=1.0), origin="main", responses=1)
    assert spend.origin_cells == {}
