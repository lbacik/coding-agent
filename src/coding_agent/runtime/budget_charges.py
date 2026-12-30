"""Charging and snapshots for the Attempt budgets (§11, §13.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (spend is
recorded durably as each response arrives; per-origin cells and the
main-conversation context ride the Attempt usage flush) and §13.2 (the Run
Ledger mirrors holds and per-execution usage durably).

This is the charging-and-snapshots concern of ``AttemptBudgets``: the
:class:`SpendLedger` booking settled spend, worst-case charges and tool
calls into the Attempt, per-step and per-origin totals; the
main-conversation context ledger (:class:`MainContext`, the estimate / used
/ peak / cache counters behind the context-threshold check and the usage
flush); and the readable-payload restore helpers. No admission checks, no
ceiling arithmetic and no locks live here: ``AttemptBudgets`` in
:mod:`coding_agent.runtime.step_limits` holds its lock around every call and
keeps its public interface unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from coding_agent.runtime.ceilings import (
    ORIGINS,
    OriginCell,
    UsageOrigin,
    UsageTotals,
    origin_cell_from_readable,
)
from coding_agent.workflow.schema import Workflow

__all__ = [
    "EstimateBasis",
    "MainContext",
    "SpendLedger",
    "as_count",
    "as_dollars",
    "by_origin_from_readable",
    "cell_from_totals",
    "normalize_origin",
    "restore_counter",
    "should_record_origin_cell",
    "usage_totals_from_readable",
    "worst_case_cell",
]


EstimateBasis = Literal["anchored", "estimated"]
"""How the main conversation's context estimate was derived (§11)."""


def normalize_origin(origin: object) -> UsageOrigin:
    """One origin, or ``main`` where the caller passed an unknown value."""
    if origin in ORIGINS:
        return str(origin)
    return "main"


def _estimate_basis(value: object) -> EstimateBasis:
    """A known estimate basis, or ``estimated`` where unknown."""
    if value == "anchored":
        return "anchored"
    return "estimated"


def _plain_int(value: object) -> int | None:
    """``value`` where it is a real integer (never a bool), else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def should_record_origin_cell(
    actual: UsageTotals, *, responses: int = 0, responses_without_usage: int = 0
) -> bool:
    """Whether settling ``actual`` records a per-origin cell (§11, C-LIM-1).

    A settlement with no response counted and every bucket zero leaves the
    per-origin cells untouched.
    """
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


def worst_case_cell(
    bound_tokens: int,
    bound_cost_usd: float,
    *,
    response_arrived: bool,
) -> OriginCell:
    """Build the per-origin cell charging one admitted worst case (§11.4).

    Booked in the input bucket and counted in responses without usage; a
    request that never responded also counts as a request without response.
    The one construction shared by :meth:`SpendLedger.book_worst_case` and a
    caller attributing settled spend per member (a concurrent Sub-agent's
    own cell, §13.2).
    """
    return OriginCell(
        input_tokens=bound_tokens,
        cost_input_usd=bound_cost_usd,
        effective_tokens=bound_tokens,
        responses=1,
        responses_without_usage=1,
        requests_without_response=0 if response_arrived else 1,
    )


@dataclass
class SpendLedger:
    """The Attempt's settled spend: Attempt, per step and per origin (§11.2).

    Spend is authoritative here; in-flight holds are not (they live with
    the admission concern). Per-origin cells are keyed ``(step_id, origin)``
    and stay disabled after a restore from a flush without ``by_origin`` —
    they are never restarted from zero against a restored total.
    """

    attempt: UsageTotals = field(default_factory=UsageTotals)
    per_step: dict[str, UsageTotals] = field(default_factory=dict)
    origin_cells: dict[tuple[str, str], OriginCell] = field(default_factory=dict)
    origins_enabled: bool = True

    def _add_step(self, step_id: str, delta: UsageTotals) -> None:
        self.per_step[step_id] = self.per_step.get(step_id, UsageTotals()) + delta

    def _add_origin_cell(
        self, step_id: str, origin: object, delta: OriginCell
    ) -> None:
        """Fold one origin delta into the step × origin cells, if enabled."""
        if not self.origins_enabled:
            return
        key = (step_id, normalize_origin(origin))
        self.origin_cells[key] = self.origin_cells.get(key, OriginCell()) + delta

    def book_settled(
        self,
        step_id: str,
        actual: UsageTotals,
        *,
        origin: object,
        responses: int = 0,
        responses_without_usage: int = 0,
        per_step: bool = True,
    ) -> UsageTotals:
        """Book one settled response (or Sub-agent spend); the new Attempt total.

        ``per_step=False`` books no step row (a settlement without a step);
        the per-origin cell is still keyed under ``step_id``.
        """
        self.attempt = self.attempt + actual
        if per_step:
            self._add_step(step_id, actual)
        if should_record_origin_cell(
            actual, responses=responses, responses_without_usage=responses_without_usage
        ):
            self._add_origin_cell(
                step_id,
                origin,
                cell_from_totals(
                    actual,
                    responses=responses,
                    responses_without_usage=responses_without_usage,
                ),
            )
        return self.attempt

    def book_worst_case(
        self,
        step_id: str,
        *,
        origin: object,
        bound_tokens: int,
        bound_cost_usd: float,
        response_arrived: bool,
    ) -> UsageTotals:
        """Charge one admitted worst case (LIM-8); the new Attempt total.

        Booked in the input bucket (tokens and ``cost_input``) and counted
        in the origin's responses without usage; a request that never
        responded also counts as a request without response.
        """
        worst = UsageTotals(
            tokens=bound_tokens,
            effective_tokens=bound_tokens,
            cost_usd=bound_cost_usd,
            input_tokens=bound_tokens,
            output_tokens=0,
            cost_input_usd=bound_cost_usd,
        )
        self.attempt = self.attempt + worst
        self._add_step(step_id, worst)
        self._add_origin_cell(
            step_id,
            origin,
            worst_case_cell(
                bound_tokens,
                bound_cost_usd,
                response_arrived=response_arrived,
            ),
        )
        return self.attempt

    def book_tool_calls(self, step_id: str, count: int, *, origin: object) -> None:
        """Count requested tool calls under ``step_id`` and ``origin`` (§11.5)."""
        delta = UsageTotals(tool_calls=count)
        self.attempt = self.attempt + delta
        self._add_step(step_id, delta)
        self._add_origin_cell(step_id, origin, OriginCell(tool_calls=count))

    def step_totals(self, step_id: str) -> UsageTotals:
        """Cumulative spend of every Step Execution of ``step_id``."""
        return self.per_step.get(step_id, UsageTotals())

    def pool_spent(self, workflow: Workflow) -> UsageTotals:
        """Spend counting against the Work Pool: non-reserved steps only."""
        total = UsageTotals()
        for step_id, totals in self.per_step.items():
            step = workflow.steps.get(step_id)
            if not (step is not None and step.reserved):
                total = total + totals
        return total

    def step_by_origin(self, step_id: str) -> dict[str, OriginCell]:
        """One step's spend per origin, zeros where nothing spent."""
        return {
            origin: self.origin_cells.get((step_id, origin), OriginCell())
            for origin in ORIGINS
        }

    def attempt_by_origin(self) -> dict[str, OriginCell] | None:
        """The Attempt spend per origin, or ``None`` where not recorded."""
        if not self.origins_enabled:
            return None
        summed: dict[str, OriginCell] = {origin: OriginCell() for origin in ORIGINS}
        for (_step_id, origin), cell in self.origin_cells.items():
            if origin in summed:
                summed[origin] = summed[origin] + cell
        return summed

    def restore(
        self, totals: UsageTotals, by_origin: Mapping[str, OriginCell] | None
    ) -> None:
        """Resume from the last ledger flush (§11, C-LIM-1).

        The flush has no per-step data: only the Attempt sum restores, kept
        under the empty step key so step deltas still sum to it. Where the
        flush has no ``by_origin``, per-origin tracking disables.
        """
        self.attempt = totals
        self.per_step = {}
        if by_origin is None:
            self.origins_enabled = False
            self.origin_cells = {}
            return
        self.origins_enabled = True
        restored: dict[tuple[str, str], OriginCell] = {}
        for origin in ORIGINS:
            cell = by_origin.get(origin)
            if isinstance(cell, OriginCell):
                restored[("", origin)] = cell
        self.origin_cells = restored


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
    estimate_basis: EstimateBasis = "estimated"
    conversation: str | None = None
    cache_read: int = 0
    cache_input: int = 0
    responses_without_usage: int = 0

    def note_estimate(
        self, estimate: int, conversation: str, *, basis: str = "estimated"
    ) -> None:
        """Record the step loop's latest Conversation Context estimate."""
        self.estimate = estimate
        self.estimate_basis = _estimate_basis(basis)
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
        conversation = context.get("conversation")
        self.used = _plain_int(context.get("used"))
        self.peak = _plain_int(context.get("peak"))
        self.estimate = _plain_int(context.get("estimate"))
        self.estimate_basis = _estimate_basis(context.get("estimate_basis"))
        self.conversation = conversation if isinstance(conversation, str) else None
        self.cache_read = restore_counter(context.get("cache_read"))
        self.cache_input = restore_counter(context.get("cache_input"))
        self.responses_without_usage = restore_counter(
            context.get("responses_without_usage")
        )


def restore_counter(value: Any) -> int:
    """A restored cache counter, or zero where the payload lacks it."""
    count = _plain_int(value)
    if count is not None and count >= 0:
        return count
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
