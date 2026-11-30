"""Charging and snapshots: the extracted context-ledger concern.

Seam: ``coding_agent.runtime.budget_charges`` — the main-conversation
context ledger (:class:`MainContext`), the per-response charging cell
builder, and the readable-payload restore helpers. ``AttemptBudgets``
keeps its public snapshot methods and delegates here.
"""

from __future__ import annotations

from coding_agent.runtime.budget_charges import (
    MainContext,
    as_count,
    as_dollars,
    by_origin_from_readable,
    cell_from_totals,
    restore_counter,
    should_record_origin_cell,
    usage_totals_from_readable,
)
from coding_agent.runtime.ceilings import UsageTotals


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
    from coding_agent.runtime.ceilings import ORIGINS, OriginCell

    payload = {"by_origin": {origin: OriginCell().as_readable() for origin in ORIGINS}}
    restored = by_origin_from_readable(payload)
    assert restored is not None
    assert set(restored.keys()) == set(ORIGINS)
