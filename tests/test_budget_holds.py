"""Admission and holds: the extracted hold lifecycle concern.

Seam: ``coding_agent.runtime.budget_holds`` — the :class:`HoldRegistry`
opening and retaining holds, and the scoped :class:`AdmissionHold`, both
driven against a bare ``SpendLedger``, a meter lock and a recording
``on_closed`` callback, with no ``AttemptBudgets`` facade.
"""

from __future__ import annotations

import threading

import pytest

from coding_agent.runtime.budget_charges import SpendLedger
from coding_agent.runtime.budget_holds import HoldRegistry, call_sink_quietly
from coding_agent.runtime.ceilings import OriginCell, UsageTotals


def _registry() -> tuple[HoldRegistry, SpendLedger, list[tuple[str, bool]]]:
    spend = SpendLedger()
    closed: list[tuple[str, bool]] = []
    registry = HoldRegistry(
        spend=spend,
        lock=threading.RLock(),
        on_closed=lambda hold_id, charged: closed.append((hold_id, charged)),
    )
    return registry, spend, closed


def test_open_holds_count_toward_the_held_worst_case() -> None:
    registry, _spend, _closed = _registry()
    first = registry.open("main", bound_tokens=100, bound_cost_usd=0.5, origin="main")
    second = registry.open("main", bound_tokens=20, bound_cost_usd=0.25, origin="main")
    assert first.hold_id != second.hold_id
    assert first.hold_id.startswith("hold-")
    assert registry.held_totals() == (120, 0.75)
    assert set(registry.open_hold_ids()) == {first.hold_id, second.hold_id}
    assert registry.hold_bound(first.hold_id) == (100, 0.5)

    first.close()
    assert registry.held_totals() == (20, 0.25)
    assert registry.open_hold_ids() == (second.hold_id,)
    assert registry.open_hold(first.hold_id) is None
    assert registry.hold_bound(first.hold_id) is None
    assert registry.find(first.hold_id) is first


def test_unknown_origin_falls_back_to_main() -> None:
    registry, _spend, _closed = _registry()
    hold = registry.open("main", bound_tokens=1, bound_cost_usd=0.0, origin="bogus")
    assert hold.origin == "main"


def test_settle_books_actual_spend_then_reports_the_closing() -> None:
    registry, spend, closed = _registry()
    hold = registry.open("main", bound_tokens=100, bound_cost_usd=1.0, origin="subagent")
    actual = UsageTotals(input_tokens=30, effective_tokens=30, cost_usd=0.2)

    totals = hold.settle(actual, responses=1)

    assert totals == actual
    assert spend.attempt == actual
    assert spend.step_totals("main") == actual
    assert spend.step_by_origin("main")["subagent"].responses == 1
    assert closed == [(hold.hold_id, False)]
    assert hold.closed


def test_settle_without_a_step_books_no_step_row() -> None:
    registry, spend, _closed = _registry()
    hold = registry.open("", bound_tokens=10, bound_cost_usd=0.0, origin="main")
    hold.settle(UsageTotals(effective_tokens=5))
    assert spend.attempt.effective_tokens == 5
    assert spend.per_step == {}
    assert spend.origin_cells[("", "main")].effective_tokens == 5


def test_charge_books_the_admitted_worst_case_once() -> None:
    registry, spend, closed = _registry()
    hold = registry.open("main", bound_tokens=100, bound_cost_usd=1.0, origin="main")

    hold.charge()
    hold.charge()
    hold.settle(UsageTotals(effective_tokens=999))

    assert spend.attempt.effective_tokens == 100
    assert spend.attempt.cost_input_usd == 1.0
    assert spend.step_by_origin("main")["main"] == OriginCell(
        input_tokens=100,
        cost_input_usd=1.0,
        effective_tokens=100,
        responses=1,
        responses_without_usage=1,
        requests_without_response=1,
    )
    assert closed == [(hold.hold_id, True)]


def test_charge_for_an_arrived_response_counts_no_missing_response() -> None:
    registry, spend, _closed = _registry()
    hold = registry.open("main", bound_tokens=10, bound_cost_usd=0.0, origin="main")
    hold.charge(response_arrived=True)
    assert spend.step_by_origin("main")["main"].requests_without_response == 0


def test_scope_exit_settles_empty_and_still_reports() -> None:
    registry, spend, closed = _registry()
    with registry.open("main", bound_tokens=10, bound_cost_usd=0.1, origin="main") as hold:
        assert not hold.closed
    assert hold.closed
    assert spend.attempt == UsageTotals()
    assert closed == [(hold.hold_id, False)]
    assert registry.held_totals() == (0, 0.0)


def test_unknown_hold_leaves_a_closed_tombstone() -> None:
    registry, spend, closed = _registry()
    registry.close_unknown("hold-elsewhere", "main", origin=None)
    tombstone = registry.find("hold-elsewhere")
    assert tombstone is not None and tombstone.closed
    assert tombstone.settle(UsageTotals(effective_tokens=7)) == UsageTotals()
    assert spend.attempt == UsageTotals()
    assert closed == []
    assert registry.open_hold_ids() == ()


def test_sink_calls_never_fail() -> None:
    seen: list[tuple[object, ...]] = []
    call_sink_quietly(None, "ignored")
    call_sink_quietly(lambda *args: seen.append(args), "hold-1", True)

    def _boom(*_args: object) -> None:
        raise RuntimeError("ledger down")

    call_sink_quietly(_boom, "hold-2")
    assert seen == [("hold-1", True)]


def test_sink_calls_let_base_exceptions_through() -> None:
    def _interrupt() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        call_sink_quietly(_interrupt)
