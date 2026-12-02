"""Operator contract 1.2.1: ``by_origin`` uncached ``input_tokens`` (#786)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from support.effective_config import make_test_record

from coding_agent.ledger.records import BudgetSnapshot
from coding_agent.ledger.store import RunLedger
from coding_agent.operator import listener as operator_listener
from coding_agent.operator.live import LiveView
from coding_agent.operator.snapshots import (
    _by_origin_for_attempt,
    _cache_hit_rate_figure_from_cell,
)
from coding_agent.runtime.ceilings import OriginCell, UsageTotals


def test_issue_figures_project_uncached_input() -> None:
    """Provider 6,866,911 with read 6,438,866 projects to 428,045."""
    source = {
        "main": {
            "input_tokens": 6866911,
            "cache_read_tokens": 6438866,
            "cache_write_tokens": 0,
            "output_tokens": 30638,
            "effective_tokens": 458683,
            "cost_input_usd": 1.0,
            "cost_output_usd": 0.5,
            "cost_cache_read_usd": 0.2,
            "cost_cache_write_usd": 0.0,
            "tool_calls": 0,
            "responses": 10,
            "responses_without_usage": 0,
            "requests_without_response": 0,
        },
        "subagent": {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "effective_tokens": 0,
            "cost_input_usd": 0.0,
            "cost_output_usd": 0.0,
            "cost_cache_read_usd": 0.0,
            "cost_cache_write_usd": 0.0,
            "tool_calls": 0,
            "responses": 0,
            "responses_without_usage": 0,
            "requests_without_response": 0,
        },
    }
    figures = _by_origin_for_attempt(source)
    assert figures["main"]["input_tokens"]["value"] == 428045
    assert figures["main"]["cache_read_tokens"]["value"] == 6438866
    assert figures["main"]["cache_write_tokens"]["value"] == 0
    assert figures["main"]["output_tokens"]["value"] == 30638
    # raw_tokens stays provider input + output.
    raw = 6866911 + 30638
    assert raw == 6897549
    total = (
        figures["main"]["input_tokens"]["value"]
        + figures["main"]["cache_read_tokens"]["value"]
        + figures["main"]["cache_write_tokens"]["value"]
        + figures["main"]["output_tokens"]["value"]
    )
    assert total == raw
    # cache_hit_rate stays read / provider input.
    rate = _cache_hit_rate_figure_from_cell(source["main"])
    assert rate["value"] == 6438866 / 6866911
    assert rate["basis"] == "measured"


def test_clamped_input_reports_zero_estimated() -> None:
    """Cache larger than input never reports a negative ``input_tokens``."""
    source = {
        "main": {
            "input_tokens": 100,
            "cache_read_tokens": 80,
            "cache_write_tokens": 50,
            "output_tokens": 10,
            "effective_tokens": 30,
            "cost_input_usd": 0.1,
            "cost_output_usd": 0.1,
            "cost_cache_read_usd": 0.1,
            "cost_cache_write_usd": 0.1,
            "tool_calls": 0,
            "responses": 1,
            "responses_without_usage": 0,
            "requests_without_response": 0,
        },
        "subagent": {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "effective_tokens": 0,
            "cost_input_usd": 0.0,
            "cost_output_usd": 0.0,
            "cost_cache_read_usd": 0.0,
            "cost_cache_write_usd": 0.0,
            "tool_calls": 0,
            "responses": 0,
            "responses_without_usage": 0,
            "requests_without_response": 0,
        },
    }
    figures = _by_origin_for_attempt(source)
    cell = figures["main"]["input_tokens"]
    assert cell["value"] == 0
    assert cell["basis"] == "estimated"
    assert "clamped" in str(cell.get("reason"))


def _live() -> LiveView:
    live = LiveView(
        process_started_at=datetime(2026, 11, 6, 8, 0, 0, tzinfo=UTC)
    )
    live.set_ready()
    return live


def test_status_reports_uncached_input_with_unchanged_raw_and_hit_rate(
    tmp_path: Path,
) -> None:
    """``status`` projects uncached ``input_tokens``; raw and hit rate stay."""
    ledger = RunLedger(tmp_path / "run-ledger.sqlite3")
    try:
        attempt_id = "#40/1"
        ledger.open_attempt(
            attempt_id,
            effective_configuration=make_test_record(),
        )
        usage = UsageTotals(
            tokens=6897549,
            effective_tokens=458683,
            cost_usd=1.7,
            tool_calls=0,
            input_tokens=6866911,
            output_tokens=30638,
            cache_read_tokens=6438866,
            cache_write_tokens=0,
            cost_input_usd=1.0,
            cost_output_usd=0.5,
            cost_cache_read_usd=0.2,
            cost_cache_write_usd=0.0,
        )
        by_origin: dict[str, OriginCell] = {
            "main": OriginCell(
                input_tokens=6866911,
                cache_read_tokens=6438866,
                cache_write_tokens=0,
                output_tokens=30638,
                cost_input_usd=1.0,
                cost_output_usd=0.5,
                cost_cache_read_usd=0.2,
                cost_cache_write_usd=0.0,
                effective_tokens=458683,
            ),
            "subagent": OriginCell(),
        }
        ledger.record_usage(
            attempt_id,
            BudgetSnapshot(
                elapsed_seconds=90.0,
                usage=usage,
                by_origin=by_origin,
            ),
        )
        live = _live()
        live.set_claim(attempt_id, 40, "Add a greeting")
        live.set_phase("run_step")
        result = operator_listener.build_status_result(ledger.path, live)
        current: dict[str, Any] = result["current_attempt"]
        assert current is not None
        by_origin_figs: dict[str, Any] = current["budget"]["by_origin"]
        assert by_origin_figs["main"]["input_tokens"]["value"] == 428045
        assert by_origin_figs["main"]["cache_read_tokens"]["value"] == 6438866
        assert by_origin_figs["main"]["cache_write_tokens"]["value"] == 0
        assert by_origin_figs["main"]["output_tokens"]["value"] == 30638
        assert by_origin_figs["subagent"]["input_tokens"]["value"] == 0
        # raw_tokens stays provider input + output.
        assert current["budget"]["raw_tokens"]["value"] == 6897549
        # cache_hit_rate stays read / provider input.
        rate: dict[str, Any] = current["figures"]["cache_hit_rate"]
        assert rate["basis"] == "measured"
        assert rate["value"] == 6438866 / 6866911
        # Summed over origins, the four buckets equal raw_tokens.
        total = 0
        for origin in ("main", "subagent"):
            for key in (
                "input_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "output_tokens",
            ):
                total += by_origin_figs[origin][key]["value"]
        assert total == 6897549
    finally:
        ledger.close()
