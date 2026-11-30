"""Charging and snapshots for the Attempt budgets (§11, §13.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (spend is
recorded durably as each response arrives; per-origin cells and the
main-conversation context ride the Attempt usage flush) and §13.2 (the Run
Ledger mirrors holds and per-execution usage durably).

This is the charging-and-snapshots concern of ``AttemptBudgets``: the
main-conversation context ledger (:class:`MainContext`, the estimate / used
/ peak / cache counters behind the context-threshold check and the usage
flush), the per-response charging cell builder, and the readable-payload
restore helpers. No admission checks and no ceiling arithmetic live here:
``AttemptBudgets`` in :mod:`coding_agent.runtime.step_limits` owns the live
spend totals and delegates here for context state and snapshot shapes,
keeping its public interface unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from coding_agent.runtime.ceilings import OriginCell, UsageTotals

__all__ = [
    "MainContext",
    "as_count",
    "as_dollars",
    "by_origin_from_readable",
    "cell_from_totals",
    "restore_counter",
    "should_record_origin_cell",
    "usage_totals_from_readable",
]


@dataclass
class MainContext:
    """The main conversation's context ledger (§11, C-LIM-1).

    Only the main conversation records here — Sub-agent admissions never
    call these — so the counters stay the main conversation's own. The
    peak only moves on a measured value and stays Attempt-wide across Step
    Executions; unknown is never zero, so a missing reading clears the
    figure instead of reporting one. No locks: the owning
    ``AttemptBudgets`` holds its lock around every call.
    """

    used: int | None = None
    peak: int | None = None
    estimate: int | None = None
    estimate_basis: str = "estimated"
    conversation: str | None = None
    cache_read: int = 0
    cache_input: int = 0
    responses_without_usage: int = 0

    def note_estimate(
        self, estimate: int, conversation: str, *, basis: str = "estimated"
    ) -> None:
        """Record the step loop's latest Conversation Context estimate."""
        self.estimate = estimate
        self.estimate_basis = basis if basis in ("anchored", "estimated") else "estimated"
        self.conversation = conversation

    def note_used(self, used: int | None, conversation: str) -> None:
        """Record one settled main-conversation response's context size."""
        self.conversation = conversation
        if used is None:
            self.used = None
            return
        self.used = used
        if self.peak is None or used > self.peak:
            self.peak = used

    def note_cache_hit(
        self, cache_read_tokens: int, input_tokens: int, conversation: str
    ) -> None:
        """Fold one settled response's cache buckets into the hit rate."""
        self.conversation = conversation
        self.cache_read += max(0, cache_read_tokens)
        self.cache_input += max(0, input_tokens)

    def note_cache_missing(self, conversation: str) -> None:
        """Count one settled main-conversation response without usage."""
        self.conversation = conversation
        self.responses_without_usage += 1

    def reset(self, conversation: str) -> None:
        """Start a fresh main conversation: a new Step Execution."""
        self.conversation = conversation
        self.used = None
        self.estimate = None

    def snapshot(self) -> dict[str, Any]:
        """The context for the Attempt usage flush (``None`` is unknown)."""
        return {
            "used": self.used,
            "peak": self.peak,
            "estimate": self.estimate,
            "estimate_basis": self.estimate_basis,
            "conversation": self.conversation,
            "cache_read": self.cache_read,
            "cache_input": self.cache_input,
            "responses_without_usage": self.responses_without_usage,
        }

    def restore(self, context: Mapping[str, Any] | None) -> None:
        """Resume the context from the last flush (peak and counters keep)."""
        if not isinstance(context, Mapping):
            return
        used = context.get("used")
        peak = context.get("peak")
        estimate = context.get("estimate")
        conversation = context.get("conversation")
        self.used = used if isinstance(used, int) and not isinstance(used, bool) else None
        self.peak = peak if isinstance(peak, int) and not isinstance(peak, bool) else None
        self.estimate = (
            estimate if isinstance(estimate, int) and not isinstance(estimate, bool) else None
        )
        basis = context.get("estimate_basis")
        self.estimate_basis = basis if basis in ("anchored", "estimated") else "estimated"
        self.conversation = conversation if isinstance(conversation, str) else None
        self.cache_read = restore_counter(context.get("cache_read"))
        self.cache_input = restore_counter(context.get("cache_input"))
        self.responses_without_usage = restore_counter(
            context.get("responses_without_usage")
        )


def should_record_origin_cell(
    actual: UsageTotals, *, responses: int = 0, responses_without_usage: int = 0
) -> bool:
    """Whether settling ``actual`` records a per-origin cell (§11, C-LIM-1)."""
    return bool(
        responses
        or responses_without_usage
        or (
            actual.input_tokens
            or actual.output_tokens
            or actual.cache_read_tokens
            or actual.cache_write_tokens
            or actual.effective_tokens
            or actual.cost_usd
            or actual.tool_calls
        )
    )


def cell_from_totals(
    actual: UsageTotals,
    *,
    responses: int = 0,
    responses_without_usage: int = 0,
    requests_without_response: int = 0,
) -> OriginCell:
    """Build the per-origin cell charging one settled response (§11)."""
    return OriginCell(
        input_tokens=actual.input_tokens,
        cache_read_tokens=actual.cache_read_tokens,
        cache_write_tokens=actual.cache_write_tokens,
        output_tokens=actual.output_tokens,
        cost_input_usd=actual.cost_input_usd,
        cost_output_usd=actual.cost_output_usd,
        cost_cache_read_usd=actual.cost_cache_read_usd,
        cost_cache_write_usd=actual.cost_cache_write_usd,
        effective_tokens=actual.effective_tokens,
        tool_calls=actual.tool_calls,
        responses=responses,
        responses_without_usage=responses_without_usage,
        requests_without_response=requests_without_response,
    )


def restore_counter(value: Any) -> int:
    """A restored cache counter, or zero where the payload lacks it."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int) and value >= 0:
        return value
    return 0


def as_count(value: Any) -> int:
    """A readable token count, or zero where the payload lacks it."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def as_dollars(value: Any) -> float:
    """A readable dollar amount, or zero where the payload lacks it."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def usage_totals_from_readable(usage: Mapping[str, Any]) -> UsageTotals:
    """Rebuild settled spend totals from a readable usage payload (§13.2)."""
    return UsageTotals(
        tokens=as_count(usage.get("tokens")),
        input_tokens=as_count(usage.get("input_tokens")),
        cache_read_tokens=as_count(usage.get("cache_read_tokens")),
        cache_write_tokens=as_count(usage.get("cache_write_tokens")),
        output_tokens=as_count(usage.get("output_tokens")),
        cost_usd=as_dollars(usage.get("cost_usd")),
        cost_input_usd=as_dollars(usage.get("cost_input_usd")),
        cost_output_usd=as_dollars(usage.get("cost_output_usd")),
        cost_cache_read_usd=as_dollars(usage.get("cost_cache_read_usd")),
        cost_cache_write_usd=as_dollars(usage.get("cost_cache_write_usd")),
        effective_tokens=as_count(usage.get("effective_tokens")),
        tool_calls=as_count(usage.get("tool_calls")),
    )


def by_origin_from_readable(
    payload: Mapping[str, Any] | None,
) -> dict[str, OriginCell] | None:
    """Rebuild per-origin cells from a readable flush payload, if present."""
    from coding_agent.runtime.ceilings import ORIGINS, origin_cell_from_readable

    if not isinstance(payload, Mapping):
        return None
    raw = payload.get("by_origin")
    if not isinstance(raw, Mapping):
        return None
    cells: dict[str, OriginCell] = {}
    for origin in ORIGINS:
        value = raw.get(origin)
        if not isinstance(value, Mapping):
            return None
        cells[origin] = origin_cell_from_readable(value)
    return cells

