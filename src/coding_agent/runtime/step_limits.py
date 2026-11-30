"""Step-workflow limits: four meters, Attempt Ceiling, allowances and admission.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (meters,
Attempt Ceiling and Step Allowances, Reserved Steps and the Work Pool,
admission with holds, the output cap, tool-call counting, deadlines,
operations still running after the ceiling, the ``limit-exceeded`` fact and
its precedence).

Slice S5 of ``docs/plan/step-workflow-implementation-plan.md``.

Matrix row ids: LIM-1 … LIM-17.

The four meters are cost (USD, per token bucket from the pinned prices),
effective tokens (cache reads excluded), tool calls and wall clock. There is
no model-request counter; repetition is bounded by Execution Ceilings (§8.3).
Usage is recorded durably as each response arrives; admission is checked
*before* every model request against the worst-case bound, which is held
while the request is in flight and settled with the actual usage on
response (§11.4).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.budget_allowances import (
    ceiling_by_meter as _allowance_ceiling_by_meter,
)
from coding_agent.runtime.budget_allowances import (
    effective_command_timeout as _allowance_effective_command_timeout,
)
from coding_agent.runtime.budget_allowances import (
    effective_model_timeout as _allowance_effective_model_timeout,
)
from coding_agent.runtime.budget_allowances import (
    is_reserved_step as _allowance_is_reserved_step,
)
from coding_agent.runtime.budget_allowances import (
    meter_held as _allowance_meter_held,
)
from coding_agent.runtime.budget_allowances import (
    meter_spend as _allowance_meter_spend,
)
from coding_agent.runtime.budget_allowances import (
    reserved_allowances as _allowance_reserved_allowances,
)
from coding_agent.runtime.budget_allowances import (
    step_allowance as _allowance_step_allowance,
)
from coding_agent.runtime.budget_allowances import (
    work_pool as _allowance_work_pool,
)
from coding_agent.runtime.budget_allowances import (
    worst_case_bound as _allowance_worst_case_bound,
)
from coding_agent.runtime.budget_charges import (
    MainContext,
)
from coding_agent.runtime.budget_charges import (
    as_count as _charges_as_count,
)
from coding_agent.runtime.budget_charges import (
    as_dollars as _charges_as_dollars,
)
from coding_agent.runtime.budget_charges import (
    by_origin_from_readable as _charges_by_origin_from_readable,
)
from coding_agent.runtime.budget_charges import (
    cell_from_totals as _charges_cell_from_totals,
)
from coding_agent.runtime.budget_charges import (
    restore_counter as _charges_restore_counter,
)
from coding_agent.runtime.budget_charges import (
    usage_totals_from_readable as _charges_usage_totals_from_readable,
)
from coding_agent.runtime.budget_holds import (
    AdmissionHold as _BudgetAdmissionHold,
)
from coding_agent.runtime.budget_holds import HoldRegistry
from coding_agent.runtime.budget_holds import (
    normalize_hold_origin as _hold_normalize_origin,
)
from coding_agent.runtime.ceilings import (
    ORIGINS,
    OriginCell,
    UsageOrigin,
    UsageTotals,
)
from coding_agent.workflow.schema import METERS, AttemptCeiling, Workflow, WorkflowStep

Clock = Callable[[], float]
"""A wall-clock source returning seconds (``time.monotonic`` by default)."""

DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS = 600.0
"""Code-owned per-command timeout (§11.5, §10)."""

DEFAULT_CODE_OWNED_MODEL_TIMEOUT_SECONDS = 300.0
"""Code-owned per-model-request timeout (§11.5)."""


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

_SCOPE_PRECEDENCE: dict[str, int] = {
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


def reserved_allowances(workflow: Workflow) -> dict[str, dict[str, float]]:
    """The complete allowance of every Reserved Step, per meter (§11.3)."""
    return _allowance_reserved_allowances(workflow)


def work_pool(workflow: Workflow) -> dict[str, float]:
    """The Work Pool: Attempt Ceiling minus Σ Reserved allowances (§11.3)."""
    return _allowance_work_pool(workflow)


def is_reserved_step(workflow: Workflow, step_id: str) -> bool:
    """Whether ``step_id`` draws only on its own allowance (§11.3)."""
    return _allowance_is_reserved_step(workflow, step_id)


def step_allowance(step: WorkflowStep) -> dict[str, float] | None:
    """The step's Step Allowance, or ``None`` where it declares none (§11.2)."""
    return _allowance_step_allowance(step)


def ceiling_by_meter(ceiling: AttemptCeiling) -> dict[str, float]:
    """The Attempt Ceiling as meter name to allowance."""
    return _allowance_ceiling_by_meter(ceiling)


def _meter_spend(
    totals: UsageTotals, elapsed_seconds: float, meter: str
) -> float:
    return _allowance_meter_spend(totals, elapsed_seconds, meter)


def _meter_held(held_tokens: int, held_cost: float, meter: str) -> float:
    return _allowance_meter_held(held_tokens, held_cost, meter)


def worst_case_bound(
    estimate_tokens: int,
    output_cap: int,
    prices: TokenPrices | None,
    *,
    is_gateway: bool = False,
) -> tuple[int, float]:
    """The admission bound for one model request (§11.4)."""
    return _allowance_worst_case_bound(
        estimate_tokens, output_cap, prices, is_gateway=is_gateway
    )


def effective_model_timeout(
    remaining_wall_seconds: float, code_owned_seconds: float
) -> float:
    """One model request's timeout: min(code-owned, remaining) (§11.5)."""
    return _allowance_effective_model_timeout(
        remaining_wall_seconds, code_owned_seconds
    )


def effective_command_timeout(
    remaining_wall_seconds: float, code_owned_seconds: float
) -> float:
    """One command's timeout: min(code-owned, remaining) (§11.5)."""
    return _allowance_effective_command_timeout(
        remaining_wall_seconds, code_owned_seconds
    )


HoldRecordSink = Callable[[str, int, str, int, float], None]
"""Mirror one admission to the Run Ledger: ``(step_id, seq, hold_id, bound_tokens, bound_cost)``."""

HoldSettleSink = Callable[[str, bool], None]
"""Mirror one settlement to the Run Ledger: ``(hold_id, charged)``."""

UsageFlushSink = Callable[[], None]
"""Flush the Attempt usage snapshot to the Run Ledger."""


def _normalize_origin(origin: object) -> UsageOrigin:
    """One origin, or ``main`` where the caller passed an unknown value."""
    return _hold_normalize_origin(origin)


AdmissionHold = _BudgetAdmissionHold



@dataclass
class AttemptBudgets:
    """The Attempt's live meter state: spend, holds and admission (§11).

    One instance per Attempt run, shared across the Workflow graph's nodes
    and across concurrent Sub-agent admissions under one lock. Spend is
    authoritative here; the Meter owns the hold lifecycle — admission,
    the Run Ledger mirror and the Attempt usage flush — as one scoped
    operation (:class:`AdmissionHold`), so the meter and its ledger mirror
    cannot diverge. The sinks stay optional constructor-injected callbacks
    defaulting to no-op, so the meter is unit-testable with no ledger;
    production wiring injects the real Run Ledger operations. The Run Ledger
    mirrors holds and per-execution usage durably (§13.2) so a crash charges
    every still-open hold its worst case (LIM-8).
    """

    def bind_meter_sinks(
        self,
        *,
        record_hold: HoldRecordSink | None = None,
        settle_hold: HoldSettleSink | None = None,
        flush_usage: UsageFlushSink | None = None,
    ) -> None:
        """Inject the Meter's ledger-mirror and usage-flush sinks.

        Production and test wiring binds the real Run Ledger operations
        after construction (the flush closure reads this same meter); the
        defaults mirror and flush nothing, so the meter stays unit-testable
        with no ledger.
        """
        with self._lock:
            self.record_hold_sink = record_hold
            self.settle_hold_sink = settle_hold
            self.flush_usage_sink = flush_usage

    def _mirror_record(
        self,
        step_id: str,
        seq: int,
        hold_id: str,
        bound_tokens: int,
        bound_cost: float,
    ) -> None:
        """Mirror one admission to the Run Ledger, never failing."""
        sink = self.record_hold_sink
        if sink is None:
            return
        try:
            sink(step_id, seq, hold_id, bound_tokens, bound_cost)
        except Exception:
            pass

    def _mirror_settle(self, hold_id: str, *, charged: bool) -> None:
        """Mirror one settlement to the Run Ledger, never failing."""
        sink = self.settle_hold_sink
        if sink is None:
            return
        try:
            sink(hold_id, charged)
        except Exception:
            pass

    def _mirror_flush(self) -> None:
        """Flush the Attempt usage snapshot, never failing."""
        sink = self.flush_usage_sink
        if sink is None:
            return
        try:
            sink()
        except Exception:
            pass

    ceiling: AttemptCeiling
    workflow: Workflow
    prices: TokenPrices | None = None
    output_cap: int = 0
    attempt_id: str = ""
    record_hold_sink: HoldRecordSink | None = field(
        default=None, repr=False, compare=False
    )
    """Mirror one admission to the Run Ledger; ``None`` mirrors nothing."""
    settle_hold_sink: HoldSettleSink | None = field(
        default=None, repr=False, compare=False
    )
    """Mirror one settlement to the Run Ledger; ``None`` mirrors nothing."""
    flush_usage_sink: UsageFlushSink | None = field(
        default=None, repr=False, compare=False
    )
    """Flush the Attempt usage snapshot; ``None`` flushes nothing."""
    is_gateway: bool = False
    """Whether the Attempt's pin reaches its model through a Model Gateway.

    A gateway pin's Admission bound prices its context estimate at
    max(input, cache-write) (§11.4); direct pins price at the input rate.
    """
    opened_at: float = field(default_factory=time.monotonic)
    clock: Clock = field(default_factory=lambda: time.monotonic)
    code_owned_command_timeout: float = DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS
    code_owned_model_timeout: float = DEFAULT_CODE_OWNED_MODEL_TIMEOUT_SECONDS
    _attempt: UsageTotals = field(default_factory=UsageTotals)
    _per_step: dict[str, UsageTotals] = field(default_factory=dict)
    _origin_cells: dict[tuple[str, str], OriginCell] = field(default_factory=dict)
    _origins_enabled: bool = field(default=True)
    _held: HoldRegistry = field(default_factory=HoldRegistry, repr=False)
    _step_seconds: dict[str, float] = field(default_factory=dict)
    _main_context: MainContext = field(default_factory=MainContext, repr=False)
    """The main conversation's context ledger (charging and snapshots)."""
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def note_main_context_estimate(
        self, estimate: int, conversation: str, *, basis: str = "estimated"
    ) -> None:
        """The step loop's latest Conversation Context for the main conversation.

        The value the context-threshold check compares against the Usable
        Threshold:
        the provider-anchored Conversation Context where a measured response
        anchors it (``basis="anchored"``), else the chars-based estimate of
        the next request (``basis="estimated"``). Only the main conversation
        records here — Sub-agent admissions never call this.
        """
        with self._lock:
            self._main_context.note_estimate(estimate, conversation, basis=basis)

    def note_main_context_used(self, used: int | None, conversation: str) -> None:
        """One settled main-conversation response's context size, if measured.

        ``used`` is ``input_tokens + output_tokens`` of the settled response,
        or ``None`` where the response carried no usable ``usage_metadata`` —
        unknown is never zero, so a missing reading clears the figure instead
        of reporting one. The peak only moves on a measured value and stays
        Attempt-wide across Step Executions. Only the main conversation records
        here — Sub-agent responses never call this.
        """
        with self._lock:
            self._main_context.note_used(used, conversation)

    def note_main_cache_hit(
        self, cache_read_tokens: int, input_tokens: int, conversation: str
    ) -> None:
        """Fold one settled main-conversation response's cache buckets in.

        ``cache_read_tokens`` over ``input_tokens`` is the response's share
        of the Attempt's main-conversation ``cache_hit_rate``. Only the main
        loop records here — never Sub-agent admissions — so the counters stay
        the main conversation's own.
        """
        with self._lock:
            self._main_context.note_cache_hit(
                cache_read_tokens, input_tokens, conversation
            )

    def note_main_cache_missing(self, conversation: str) -> None:
        """Count one settled main-conversation response without usage.

        Any main response without usable ``usage_metadata`` keeps the
        ``cache_hit_rate`` ``unavailable``: a ratio over partial data is
        never ``measured``. Sub-agent responses without usage never call
        this — the count is main-conversation only.
        """
        with self._lock:
            self._main_context.note_cache_missing(conversation)

    def reset_main_context(self, conversation: str) -> None:
        """A fresh main conversation: a new Step Execution.

        ``used`` and the estimate drop — the new conversation has settled
        nothing yet — while the Attempt-wide peak survives. The next flush
        after this reads ``unavailable`` until the loop estimates and a
        response settles. The main-conversation cache counters never reset
        here: ``cache_hit_rate`` sums every Step Execution's settled
        responses, so only the used figure drops.
        """
        with self._lock:
            self._main_context.reset(conversation)

    def main_context_snapshot(self) -> dict[str, Any]:
        """The main conversation's context for the Attempt usage flush.

        Always present with ``None`` for unknown values so the operator
        snapshot reports ``unavailable`` instead of inventing a number. The
        cache counters (``cache_read`` / ``cache_input`` /
        ``responses_without_usage``) travel next to the context values so
        ``status`` serves prepared state without reading the Transcript.
        """
        with self._lock:
            return self._main_context.snapshot()

    def restore_main_context(self, context: Mapping[str, Any] | None) -> None:
        """Resume the main-conversation context from the last flush (§11, C-LIM-1).

        A Worker restart rebuilds the live context the same way it rebuilds
        the spend meter: the peak survives, the cache counters keep
        accumulating, and the next flush continues instead of restarting
        from unknown.
        """
        if not isinstance(context, Mapping):
            return
        with self._lock:
            self._main_context.restore(context)

    @property
    def pool(self) -> dict[str, float]:
        """The Work Pool for this Attempt's Workflow (§11.3)."""
        return work_pool(self.workflow)

    @property
    def reserved(self) -> dict[str, dict[str, float]]:
        """Every Reserved Step's allowance (§11.3)."""
        return reserved_allowances(self.workflow)

    def elapsed_seconds(self) -> float:
        """Attempt wall clock from opening, including operation time (§11.6)."""
        return max(0.0, self.clock() - self.opened_at)

    def step_seconds(self, step_id: str) -> float:
        """The step's own wall clock: summed Step Execution durations (§11.2)."""
        with self._lock:
            return self._step_seconds.get(step_id, 0.0)

    def add_step_seconds(self, step_id: str, seconds: float) -> float:
        """Fold one finished Step Execution's duration into its step (§11.2)."""
        with self._lock:
            total = self._step_seconds.get(step_id, 0.0) + max(0.0, seconds)
            self._step_seconds[step_id] = total
            return total

    def open_hold_ids(self) -> tuple[str, ...]:
        """Every still-open admission hold, for crash charging (LIM-8).

        The inspection surface stays: only its use as a pre-settle guard
        is gone — a scoped hold settles itself idempotently.
        """
        with self._lock:
            return self._held.open_hold_ids()

    def open_hold(self, hold_id: str) -> AdmissionHold | None:
        """The still-open scoped hold for ``hold_id``, if one is held."""
        with self._lock:
            return self._held.open_hold(hold_id)

    def attempt_totals(self) -> UsageTotals:
        """Cumulative Attempt spend, excluding in-flight holds."""
        with self._lock:
            return self._attempt

    def origins_enabled(self) -> bool:
        """Whether per-origin cells are tracked (never restarted from zero)."""
        with self._lock:
            return self._origins_enabled

    def step_by_origin(self, step_id: str) -> dict[str, OriginCell]:
        """One step's cumulative spend per origin, zeros where nothing spent."""
        with self._lock:
            cells: dict[str, OriginCell] = {}
            for origin in ORIGINS:
                cells[origin] = self._origin_cells.get(
                    (step_id, origin), OriginCell()
                )
            return cells

    def attempt_by_origin(self) -> dict[str, OriginCell] | None:
        """The Attempt spend per origin, or ``None`` where not recorded.

        ``None`` where the last flush carried no ``by_origin`` (an archived
        ledger): per-origin figures then stay ``unavailable`` and later
        flushes carry none — ``by_origin`` is never restarted from zero
        against a restored total.
        """
        with self._lock:
            if not self._origins_enabled:
                return None
            summed: dict[str, OriginCell] = {origin: OriginCell() for origin in ORIGINS}
            for ( _step_id, origin), cell in self._origin_cells.items():
                if origin in summed:
                    summed[origin] = summed[origin] + cell
            return summed

    def restore_attempt_spend(
        self, totals: UsageTotals, by_origin: Mapping[str, OriginCell] | None = None
    ) -> None:
        """Resume the Attempt meter from the last ledger flush (§11, C-LIM-1).

        A Worker restart rebuilds live budgets from the durable usage
        flush instead of restarting from zero, so the next flush keeps
        accumulating rather than overwriting the settled spend. ``usage``
        and ``by_origin`` restore together: where the last flush has no
        ``by_origin``, per-origin tracking disables and later flushes carry
        none.
        """
        with self._lock:
            self._attempt = totals
            if by_origin is None:
                self._origins_enabled = False
                self._origin_cells = {}
                self._per_step = {}
                return
            self._origins_enabled = True
            restored: dict[tuple[str, str], OriginCell] = {}
            # The flush has no per-step data: only the Attempt sum restores,
            # kept under the empty step key so step deltas still sum to it.
            for origin in ORIGINS:
                cell = by_origin.get(origin)
                if isinstance(cell, OriginCell):
                    restored[("", origin)] = cell
            self._origin_cells = restored
            self._per_step = {}

    def step_totals(self, step_id: str) -> UsageTotals:
        """Cumulative spend of every Step Execution of ``step_id`` (§11.2)."""
        with self._lock:
            return self._per_step.get(step_id, UsageTotals())

    def _add_origin_cell(
        self, step_id: str, origin: UsageOrigin, delta: OriginCell
    ) -> None:
        """Fold one origin delta into the step × origin meter, if enabled."""
        if not self._origins_enabled:
            return
        key = (step_id, _normalize_origin(origin))
        self._origin_cells[key] = self._origin_cells.get(key, OriginCell()) + delta

    @staticmethod
    def _cell_from_totals(
        actual: UsageTotals,
        *,
        responses: int,
        responses_without_usage: int,
        requests_without_response: int = 0,
    ) -> OriginCell:
        """One origin delta from settled bucket totals plus response counts."""
        return _charges_cell_from_totals(
            actual,
            responses=responses,
            responses_without_usage=responses_without_usage,
            requests_without_response=requests_without_response,
        )

    def held_totals(self) -> tuple[int, float]:
        """The in-flight worst case currently held (tokens, dollars)."""
        with self._lock:
            return self._held.held_totals()

    def _pool_spent(self, step_id: str) -> tuple[UsageTotals, float]:
        """Spend counting against the Work Pool (non-reserved steps only)."""
        with self._lock:
            total = UsageTotals()
            for sid, totals in self._per_step.items():
                if not is_reserved_step(self.workflow, sid):
                    total = total + totals
            _ = step_id
            return total, self.elapsed_seconds()

    def _scope_limits_and_spent(
        self, step_id: str
    ) -> list[tuple[str, dict[str, float], UsageTotals, float]]:
        """Every scope constraining ``step_id``: (scope, limit, spent, elapsed).

        A Reserved Step draws only on its own allowance; every other agent
        step draws on the shared Work Pool (§11.3). Every step additionally
        draws on the Attempt Ceiling (§11.2, §11.6).
        """
        scopes: list[tuple[str, dict[str, float], UsageTotals, float]] = []
        elapsed = self.elapsed_seconds()
        step = self.workflow.steps.get(step_id)
        reserved = step is not None and step.reserved
        if reserved:
            assert step is not None
            scopes.append(
                (RESERVE_SCOPE, dict(step.limits), self.step_totals(step_id), elapsed)
            )
        else:
            pool_spent, _ = self._pool_spent(step_id)
            scopes.append((WORK_POOL_SCOPE, self.pool, pool_spent, elapsed))
            if step is not None and step.limits:
                scopes.append(
                    (STEP_SCOPE, dict(step.limits), self.step_totals(step_id), elapsed)
                )
        scopes.append(
            (ATTEMPT_SCOPE, self.ceiling.by_meter(), self.attempt_totals(), elapsed)
        )
        return scopes

    def _crossed(
        self,
        step_id: str,
        *,
        extra_tokens: int = 0,
        extra_cost: float = 0.0,
        extra_tools: int = 0,
        extra_seconds: float = 0.0,
        moment: str,
    ) -> LimitFact | None:
        """The primary fact where ``extra_*`` would cross any scope, else None.

        ``extra_*`` is the prospective spend (the worst-case bound for
        admission, ``1`` tool for tool-call counting, the elapsed overrun for
        deadlines). Every crossed meter in every crossed scope is collected;
        the primary scope follows §11.7 precedence and the fact carries every
        crossed dimension with that scope's limit and the current spend.
        """
        held_tokens, held_cost = self.held_totals()
        attempt_elapsed = self.elapsed_seconds()
        candidates: list[tuple[str, str, float, float]] = []
        for scope, limit, spent, _ in self._scope_limits_and_spent(step_id):
            # Step wall clock (§11.2) is the sum of the step's own Step
            # Execution durations; every other scope runs on the Attempt
            # clock from opening (§11.6).
            if scope in (STEP_SCOPE, RESERVE_SCOPE):
                scope_elapsed = self.step_seconds(step_id)
                scope_spent_elapsed = self.step_seconds(step_id)
            else:
                scope_elapsed = attempt_elapsed
                scope_spent_elapsed = attempt_elapsed
            for meter in METERS:
                allowance = float(limit.get(meter, float("inf")))
                if allowance == float("inf"):
                    continue
                used = _meter_spend(spent, scope_elapsed + extra_seconds, meter)
                held = _meter_held(held_tokens, held_cost, meter)
                if meter == "effective-tokens":
                    used += extra_tokens + held
                elif meter == "cost-usd":
                    used += extra_cost + held
                elif meter == "tool-calls":
                    used += extra_tools + held
                elif meter == "wall-clock-minutes":
                    if scope == WORK_POOL_SCOPE and not is_reserved_step(
                        self.workflow, step_id
                    ):
                        allowance = self._non_reserved_deadline_minutes()
                    if scope == STEP_SCOPE:
                        step = self.workflow.steps.get(step_id)
                        if step is not None and "wall-clock-minutes" not in step.limits:
                            continue
                if used > allowance:
                    spend_now = _meter_spend(spent, scope_spent_elapsed, meter)
                    candidates.append((scope, meter, allowance, spend_now))
        if not candidates:
            return None
        candidates.sort(key=lambda item: _SCOPE_PRECEDENCE.get(item[0], 99))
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

    def _non_reserved_deadline_minutes(self) -> float:
        """Non-reserved model work stops at the deadline minus reserves (§11.3)."""
        ceiling = self.ceiling.by_meter()["wall-clock-minutes"]
        reserved_minutes = sum(
            allow.get("wall-clock-minutes", 0.0) for allow in self.reserved.values()
        )
        return ceiling - reserved_minutes

    def check_entry(self, step_id: str, *, is_operation: bool = False) -> LimitFact | None:
        """Refuse an ``agent`` step whose budgets are already spent (§11.6).

        Operations still execute under their own code-owned timeouts, so a
        YAML Hard Handoff runs after the ceiling (LIM-11). Returns the
        ``entry-refusal`` fact, or ``None`` where the step may open.
        """
        if is_operation:
            return None
        step = self.workflow.steps.get(step_id)
        if step is None or step.agent is None:
            return None
        return self._crossed(step_id, moment=ENTRY_REFUSAL)

    def admit_request(
        self,
        step_id: str,
        estimate_tokens: int,
        *,
        output_cap: int | None = None,
        prices: TokenPrices | None = None,
        is_gateway: bool | None = None,
        origin: UsageOrigin = "main",
    ) -> tuple[LimitFact | None, str | None]:
        """Admit one model request, holding its worst case (§11.4, LIM-6).

        Returns ``(None, hold_id)`` where the bound fits every applicable
        remaining allowance, pool or reserve and the Attempt Ceiling;
        otherwise the ``before-request`` fact and no hold — the request is
        not sent and the Step Execution ends ``limit-exceeded``.

        ``output_cap`` is this one request's output cap for its bound (the
        Attempt's cap where omitted). ``prices`` and ``is_gateway`` are the
        requesting conversation's pin settlement (the Attempt's where
        omitted): a conversation on another pin holds and settles at that
        pin's prices, with a gateway pin pricing its context estimate at
        max(input, cache-write). ``origin`` is the request's Usage Origin, always
        known; provider retries count under the origin of the request they
        retry.
        """
        bound_tokens, bound_cost = worst_case_bound(
            estimate_tokens,
            self.output_cap if output_cap is None else output_cap,
            self.prices if prices is None else prices,
            is_gateway=self.is_gateway if is_gateway is None else is_gateway,
        )
        fact = self._crossed(
            step_id,
            extra_tokens=bound_tokens,
            extra_cost=bound_cost,
            moment=BEFORE_REQUEST,
        )
        if fact is not None:
            return fact, None
        hold_id = f"hold-{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._held.register(hold_id, AdmissionHold(
                self,
                hold_id=hold_id,
                step_id=step_id,
                seq=None,
                bound_tokens=bound_tokens,
                bound_cost_usd=bound_cost,
                origin=_normalize_origin(origin),
            )
        )
        return None, hold_id

    def admit_hold(
        self,
        step_id: str,
        estimate_tokens: int,
        *,
        seq: int | None = None,
        output_cap: int | None = None,
        prices: TokenPrices | None = None,
        is_gateway: bool | None = None,
        origin: UsageOrigin = "main",
    ) -> tuple[LimitFact | None, AdmissionHold | None]:
        """Admit one model request, returning a scoped hold (§11.4, LIM-6).

        The same worst-case admission as :meth:`admit_request` — the bound,
        the allowance checks and the origin tagging are identical — but the
        hold owns its whole lifecycle: settling, charging, or closing it
        updates authoritative spend first, then mirrors to the Run Ledger,
        then flushes Attempt usage, all internally. Where ``seq`` is known
        the admission itself mirrors to the Run Ledger; without it (the
        :meth:`admit_request` shim) only settlement mirrors. Mirror and
        flush are best-effort and never fail admission.

        Returns ``(None, hold)`` where the bound fits, else the
        ``before-request`` fact and no hold.
        """
        fact, hold_id = self.admit_request(
            step_id,
            estimate_tokens,
            output_cap=output_cap,
            prices=prices,
            is_gateway=is_gateway,
            origin=origin,
        )
        if fact is not None or hold_id is None:
            return fact, None
        with self._lock:
            hold = self._held.get(hold_id)
        if hold is None:
            return fact, None
        hold.seq = seq
        if seq is not None:
            self._mirror_record(
                step_id, seq, hold_id, hold.bound_tokens, hold.bound_cost_usd
            )
        return None, hold

    def hold_bound(self, hold_id: str) -> tuple[int, float] | None:
        """The worst-case bound one open hold carries, if still held."""
        with self._lock:
            return self._held.hold_bound(hold_id)

    def settle_hold(
        self,
        hold_id: str,
        step_id: str,
        actual: UsageTotals,
        *,
        origin: UsageOrigin | None = None,
        responses: int = 0,
        responses_without_usage: int = 0,
    ) -> UsageTotals:
        """Settle a hold with the actual usage on response (§11.4).

        A thin shim over the scoped hold: settling an already-closed hold
        is a safe no-op returning current totals — the historic double-settle
        re-booking does not survive.
        """
        with self._lock:
            hold = self._held.get(hold_id)
        if hold is not None:
            return hold.settle(
                actual,
                step_id,
                origin=origin,
                responses=responses,
                responses_without_usage=responses_without_usage,
            )
        # Never admitted here: book once the historic way, then mirror and
        # flush, leaving a closed tombstone so a repeat settles empty.
        with self._lock:
            self._attempt = self._attempt + actual
            if step_id:
                self._per_step[step_id] = (
                    self._per_step.get(step_id, UsageTotals()) + actual
                )
            if responses or responses_without_usage or (
                actual.input_tokens
                or actual.output_tokens
                or actual.cache_read_tokens
                or actual.cache_write_tokens
                or actual.effective_tokens
                or actual.cost_usd
                or actual.tool_calls
            ):
                self._add_origin_cell(
                    step_id,
                    _normalize_origin(origin),
                    self._cell_from_totals(
                        actual,
                        responses=responses,
                        responses_without_usage=responses_without_usage,
                    ),
                )
            totals = self._attempt
            self._held.register(hold_id, AdmissionHold(
                self,
                hold_id=hold_id,
                step_id=step_id,
                seq=None,
                bound_tokens=0,
                bound_cost_usd=0.0,
                origin=_normalize_origin(origin),
                closed=True,
            )
        )
        self._mirror_settle(hold_id, charged=False)
        self._mirror_flush()
        return totals

    def charge_hold(
        self,
        hold_id: str,
        *,
        origin: UsageOrigin | None = None,
        response_arrived: bool = False,
    ) -> UsageTotals:
        """Charge a hold's admitted worst case (LIM-8).

        A response without usage (successful or failed), and a hold still
        open after a crash, are each charged their admitted worst case
        (§11.4, §13.2). The charge goes to the origin of the request, booked
        in the input bucket (tokens and ``cost_input``), and counted in that
        origin's responses without usage.

        ``response_arrived`` marks a worst-case charge for a response that
        did arrive but carried no (or partial) usage: a real turn, so the
        request counts toward the operator snapshot's ``turns``. A failed
        request that never responded — a model error, a failed attempt a
        provider retry repeats, a per-request timeout, or a hold charged
        after a crash — leaves the default ``False`` and never counts as a
        turn, while still counting toward spend as today.

        A thin shim over the scoped hold: charging an already-closed hold
        is a safe no-op returning current totals.
        """
        with self._lock:
            hold = self._held.get(hold_id)
        if hold is not None:
            return hold.charge(origin=origin, response_arrived=response_arrived)
        # Never admitted here: the historic path booked nothing, so book
        # nothing — but still mirror and flush — leaving a closed tombstone.
        with self._lock:
            totals = self._attempt
            self._held.register(hold_id, AdmissionHold(
                self,
                hold_id=hold_id,
                step_id="",
                seq=None,
                bound_tokens=0,
                bound_cost_usd=0.0,
                origin=_normalize_origin(origin),
                closed=True,
            )
        )
        self._mirror_settle(hold_id, charged=True)
        self._mirror_flush()
        return totals

    def note_tool_calls(
        self, step_id: str, count: int = 1, *, origin: UsageOrigin = "main"
    ) -> LimitFact | None:
        """Count requested tool calls; refuse past the limit (§11.5, LIM-9).

        Calls are counted when requested. Where the count crosses any
        applicable limit the calls are not executed and the Step Execution
        ends ``limit-exceeded`` with moment ``tool-call`` — but the requested
        calls still count toward the spend the fact reports. A Sub-agent's
        own tool calls carry origin ``subagent``; the caller's
        ``spawn_subagent`` call carries ``main``.
        """
        with self._lock:
            delta = UsageTotals(tool_calls=count)
            self._attempt = self._attempt + delta
            self._per_step[step_id] = self._per_step.get(step_id, UsageTotals()) + delta
            self._add_origin_cell(
                step_id, _normalize_origin(origin), OriginCell(tool_calls=count)
            )
        return self._crossed_after_spend(step_id, moment=TOOL_CALL_MOMENT)

    def add_spend(
        self,
        step_id: str,
        delta: UsageTotals,
        *,
        origin: UsageOrigin = "main",
        responses: int = 0,
        responses_without_usage: int = 0,
    ) -> None:
        """Fold one settled response (or Sub-agent spend) in (§11.2)."""
        with self._lock:
            self._attempt = self._attempt + delta
            self._per_step[step_id] = self._per_step.get(step_id, UsageTotals()) + delta
            if responses or responses_without_usage or (
                delta.input_tokens
                or delta.output_tokens
                or delta.cache_read_tokens
                or delta.cache_write_tokens
                or delta.effective_tokens
                or delta.cost_usd
                or delta.tool_calls
            ):
                self._add_origin_cell(
                    step_id,
                    _normalize_origin(origin),
                    self._cell_from_totals(
                        delta,
                        responses=responses,
                        responses_without_usage=responses_without_usage,
                    ),
                )

    def _crossed_after_spend(self, step_id: str, *, moment: str) -> LimitFact | None:
        return self._crossed(step_id, moment=moment)

    def check_after_spend(self, step_id: str, *, moment: str = BEFORE_REQUEST) -> LimitFact | None:
        """Where settled spend crossed any applicable limit, the primary fact."""
        return self._crossed(step_id, moment=moment)

    def remaining_tool_calls(self, step_id: str) -> int:
        """Remaining billable tool calls for ``step_id`` (§11.5).

        The minimum remaining ``tool-calls`` room over every scope that
        constrains the step: its Step Allowance where one is declared, the
        Work Pool for non-reserved steps or the step's own reserve for
        Reserved Steps, and the Attempt Ceiling. A scope declaring no
        ``tool-calls`` allowance does not constrain the count; the Attempt
        Ceiling always declares it (§11.2), so the bound is finite.
        """
        candidates: list[float] = []
        for _scope, limit, spent, _ in self._scope_limits_and_spent(step_id):
            if "tool-calls" not in limit:
                continue
            allowance = float(limit["tool-calls"])
            candidates.append(max(0.0, allowance - float(spent.tool_calls)))
        if not candidates:
            return 0
        return int(min(candidates))

    def remaining_wall_seconds(self, step_id: str) -> float:
        """Remaining model-work time for ``step_id`` in seconds (§11.5).

        The minimum over the applicable scopes; non-reserved steps stop at
        the Attempt deadline minus the reserved minutes (§11.3, LIM-16).
        """
        attempt_elapsed = self.elapsed_seconds()
        candidates: list[float] = []
        for scope, limit, _spent, _ in self._scope_limits_and_spent(step_id):
            if "wall-clock-minutes" not in limit:
                continue
            allowance = float(limit["wall-clock-minutes"])
            if scope == WORK_POOL_SCOPE and not is_reserved_step(self.workflow, step_id):
                allowance = self._non_reserved_deadline_minutes()
            if scope in (STEP_SCOPE, RESERVE_SCOPE):
                elapsed = self.step_seconds(step_id)
            else:
                elapsed = attempt_elapsed
            candidates.append(max(0.0, allowance * 60.0 - elapsed))
        if not candidates:
            return float("inf")
        return min(candidates)

    def model_timeout_for(self, step_id: str) -> float:
        """One model request's timeout for ``step_id`` (§11.5, LIM-10)."""
        return effective_model_timeout(
            self.remaining_wall_seconds(step_id), self.code_owned_model_timeout
        )

    def command_timeout_for(self, step_id: str) -> float:
        """One command's timeout for ``step_id`` (§11.5, LIM-10)."""
        return effective_command_timeout(
            self.remaining_wall_seconds(step_id), self.code_owned_command_timeout
        )


def build_budgets(
    workflow: Workflow,
    *,
    prices: TokenPrices | None = None,
    output_cap: int = 0,
    attempt_id: str = "",
    opened_at: float | None = None,
    clock: Clock | None = None,
    is_gateway: bool = False,
    record_hold_sink: HoldRecordSink | None = None,
    settle_hold_sink: HoldSettleSink | None = None,
    flush_usage_sink: UsageFlushSink | None = None,
    code_owned_command_timeout: float | None = None,
) -> AttemptBudgets:
    """One Attempt's live budgets for ``workflow`` (§11.2–§11.3)."""
    resolved_clock: Clock = clock if clock is not None else time.monotonic
    return AttemptBudgets(
        ceiling=workflow.ceiling,
        workflow=workflow,
        prices=prices,
        output_cap=output_cap,
        attempt_id=attempt_id,
        record_hold_sink=record_hold_sink,
        settle_hold_sink=settle_hold_sink,
        flush_usage_sink=flush_usage_sink,
        opened_at=resolved_clock() if opened_at is None else opened_at,
        clock=resolved_clock,
        is_gateway=is_gateway,
        code_owned_command_timeout=(
            DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS
            if code_owned_command_timeout is None
            else code_owned_command_timeout
        ),
    )


def attempt_opened_at_now() -> datetime:
    """The Attempt opening timestamp (§11.6: wall clock runs from opening)."""
    return datetime.now(UTC)


def _restore_counter(value: Any) -> int:
    """A restored main-conversation cache counter, or zero where absent."""
    return _charges_restore_counter(value)


def _as_count(value: Any) -> int:
    """A readable token count, or zero where the payload lacks it."""
    return _charges_as_count(value)


def _as_dollars(value: Any) -> float:
    """A readable dollar amount, or zero where the payload lacks it."""
    return _charges_as_dollars(value)


def usage_totals_from_readable(usage: Mapping[str, Any]) -> UsageTotals:
    """Rebuild Attempt spend from a flushed usage payload (§11, C-LIM-1)."""
    return _charges_usage_totals_from_readable(usage)


def by_origin_from_readable(
    payload: Mapping[str, Any] | None,
) -> dict[str, OriginCell] | None:
    """One flush payload's ``by_origin`` cells, or ``None`` where not recorded."""
    return _charges_by_origin_from_readable(payload)


def restore_budgets_from_usage(
    budgets: AttemptBudgets, payload: Mapping[str, Any] | None
) -> None:
    """Resume ``budgets`` from the last flushed usage payload, if any."""
    if not isinstance(payload, Mapping):
        return
    context = payload.get("context")
    budgets.restore_main_context(context if isinstance(context, Mapping) else None)
    raw = payload.get("usage")
    if not isinstance(raw, Mapping):
        return
    budgets.restore_attempt_spend(
        usage_totals_from_readable(raw), by_origin_from_readable(payload)
    )
