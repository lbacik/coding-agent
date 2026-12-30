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

:class:`AttemptBudgets` is the public facade over three separately testable
parts: ceiling and allowance arithmetic
(:mod:`coding_agent.runtime.budget_allowances`), admission and holds
(:mod:`coding_agent.runtime.budget_holds`), and charging and snapshots
(:mod:`coding_agent.runtime.budget_charges`). The facade owns the lock,
the Run Ledger sinks and the clocks; every public name below keeps its
import path here.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.budget_allowances import (
    ATTEMPT_SCOPE,
    BEFORE_REQUEST,
    DEADLINE_MOMENT,
    ENTRY_REFUSAL,
    RESERVE_SCOPE,
    STEP_SCOPE,
    TOOL_CALL_MOMENT,
    WORK_POOL_SCOPE,
    LimitFact,
    LimitMoment,
    LimitScope,
    MeterReading,
    ceiling_by_meter,
    constraining_scopes,
    crossed_limit,
    effective_command_timeout,
    effective_model_timeout,
    is_reserved_step,
    non_reserved_deadline_minutes,
    remaining_tool_calls,
    remaining_wall_seconds,
    reserved_allowances,
    step_allowance,
    work_pool,
    worst_case_bound,
)
from coding_agent.runtime.budget_charges import (
    MainContext,
    SpendLedger,
    by_origin_from_readable,
    usage_totals_from_readable,
)
from coding_agent.runtime.budget_holds import (
    AdmissionHold,
    HoldRegistry,
    call_sink_quietly,
)
from coding_agent.runtime.ceilings import OriginCell, UsageOrigin, UsageTotals
from coding_agent.workflow.schema import AttemptCeiling, Workflow

__all__ = [
    "ATTEMPT_SCOPE",
    "BEFORE_REQUEST",
    "DEADLINE_MOMENT",
    "DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS",
    "DEFAULT_CODE_OWNED_MODEL_TIMEOUT_SECONDS",
    "ENTRY_REFUSAL",
    "RESERVE_SCOPE",
    "STEP_SCOPE",
    "TOOL_CALL_MOMENT",
    "WORK_POOL_SCOPE",
    "AdmissionHold",
    "AttemptBudgets",
    "Clock",
    "HoldRecordSink",
    "HoldSettleSink",
    "LimitFact",
    "LimitMoment",
    "LimitScope",
    "UsageFlushSink",
    "attempt_opened_at_now",
    "build_budgets",
    "by_origin_from_readable",
    "ceiling_by_meter",
    "effective_command_timeout",
    "effective_model_timeout",
    "is_reserved_step",
    "reserved_allowances",
    "restore_budgets_from_usage",
    "step_allowance",
    "usage_totals_from_readable",
    "work_pool",
    "worst_case_bound",
]

Clock = Callable[[], float]
"""A wall-clock source returning seconds (``time.monotonic`` by default)."""

DEFAULT_CODE_OWNED_COMMAND_TIMEOUT_SECONDS = 600.0
"""Code-owned per-command timeout (§11.5, §10)."""

DEFAULT_CODE_OWNED_MODEL_TIMEOUT_SECONDS = 300.0
"""Code-owned per-model-request timeout (§11.5)."""


HoldRecordSink = Callable[[str, int, str, int, float], None]
"""Mirror one admission to the Run Ledger: ``(step_id, seq, hold_id, bound_tokens, bound_cost)``."""

HoldSettleSink = Callable[[str, bool], None]
"""Mirror one settlement to the Run Ledger: ``(hold_id, charged)``."""

UsageFlushSink = Callable[[], None]
"""Flush the Attempt usage snapshot to the Run Ledger."""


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

    The facade owns the lock, the sinks and the clocks; arithmetic, holds
    and charging live in their own modules (see the module docstring).
    """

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
    _spend: SpendLedger = field(default_factory=SpendLedger, repr=False)
    """Settled spend: Attempt, per step and per origin (charging)."""
    _main_context: MainContext = field(default_factory=MainContext, repr=False)
    """The main conversation's context ledger (charging and snapshots)."""
    _step_seconds: dict[str, float] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _flush_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    """Serialises Attempt usage flushes so no flush lands after a newer one."""
    _held: HoldRegistry = field(init=False, repr=False)
    """Every admission hold, open and closed (admission and holds)."""

    def __post_init__(self) -> None:
        self._held = HoldRegistry(
            spend=self._spend, lock=self._lock, on_closed=self._hold_closed
        )

    # -- Run Ledger sinks ---------------------------------------------------

    @property
    def flush_lock(self) -> threading.Lock:
        """The lock serialising Attempt usage flushes (capture + write)."""
        return self._flush_lock

    def capture_usage_snapshot(
        self,
    ) -> tuple[float, UsageTotals, dict[str, Any], dict[str, OriginCell] | None]:
        """One internally consistent flush snapshot, captured under the lock.

        Elapsed seconds, Attempt totals, the main-context counters and the
        per-origin cells read at one moment — never a mix of readings from
        different moments, which concurrent settlements could otherwise
        interleave into a snapshot that never existed.
        """
        with self._lock:
            return (
                self.elapsed_seconds(),
                self._spend.attempt,
                self._main_context.snapshot(),
                self._spend.attempt_by_origin(),
            )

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

    def _hold_closed(self, hold_id: str, charged: bool) -> None:
        """Mirror one settlement, then flush Attempt usage, never failing."""
        call_sink_quietly(self.settle_hold_sink, hold_id, charged)
        call_sink_quietly(self.flush_usage_sink)

    # -- main-conversation context (charging and snapshots) -----------------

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

    # -- ceilings and clocks (arithmetic) ------------------------------------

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

    def _reading(self, step_id: str) -> MeterReading:
        """One consistent reading of everything constraining ``step_id``."""
        with self._lock:
            held_tokens, held_cost = self._held.held_totals()
            return MeterReading(
                scopes=constraining_scopes(
                    self.workflow,
                    self.ceiling,
                    step_id,
                    step_spent=self._spend.step_totals(step_id),
                    pool_spent=self._spend.pool_spent(self.workflow),
                    attempt_spent=self._spend.attempt,
                ),
                held_tokens=held_tokens,
                held_cost=held_cost,
                attempt_elapsed=self.elapsed_seconds(),
                step_elapsed=self._step_seconds.get(step_id, 0.0),
                step_reserved=is_reserved_step(self.workflow, step_id),
                non_reserved_deadline_minutes=non_reserved_deadline_minutes(
                    self.ceiling, self.workflow
                ),
            )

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
        return crossed_limit(self._reading(step_id), moment=ENTRY_REFUSAL)

    def check_after_spend(self, step_id: str, *, moment: str = BEFORE_REQUEST) -> LimitFact | None:
        """Where settled spend crossed any applicable limit, the primary fact."""
        return crossed_limit(self._reading(step_id), moment=moment)

    def remaining_tool_calls(self, step_id: str) -> int:
        """Remaining billable tool calls for ``step_id`` (§11.5).

        The minimum remaining ``tool-calls`` room over every scope that
        constrains the step: its Step Allowance where one is declared, the
        Work Pool for non-reserved steps or the step's own reserve for
        Reserved Steps, and the Attempt Ceiling. A scope declaring no
        ``tool-calls`` allowance does not constrain the count; the Attempt
        Ceiling always declares it (§11.2), so the bound is finite.
        """
        return remaining_tool_calls(self._reading(step_id))

    def remaining_wall_seconds(self, step_id: str) -> float:
        """Remaining model-work time for ``step_id`` in seconds (§11.5).

        The minimum over the applicable scopes; non-reserved steps stop at
        the Attempt deadline minus the reserved minutes (§11.3, LIM-16).
        """
        return remaining_wall_seconds(self._reading(step_id))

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

    # -- admission and holds -------------------------------------------------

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
        # The check and the hold opening are one atomic step under the lock:
        # two concurrent admissions that each fit alone must not both read
        # the same headroom and both open (§11.4, ADR 0020).
        with self._lock:
            fact = crossed_limit(
                self._reading(step_id),
                moment=BEFORE_REQUEST,
                extra_tokens=bound_tokens,
                extra_cost=bound_cost,
            )
            if fact is not None:
                return fact, None
            hold = self._held.open(
                step_id,
                bound_tokens=bound_tokens,
                bound_cost_usd=bound_cost,
                origin=origin,
            )
        return None, hold.hold_id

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
            hold = self._held.find(hold_id)
        if hold is None:
            return fact, None
        hold.seq = seq
        if seq is not None:
            call_sink_quietly(
                self.record_hold_sink,
                step_id,
                seq,
                hold.hold_id,
                hold.bound_tokens,
                hold.bound_cost_usd,
            )
        return None, hold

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

    def hold_bound(self, hold_id: str) -> tuple[int, float] | None:
        """The worst-case bound one open hold carries, if still held."""
        with self._lock:
            return self._held.hold_bound(hold_id)

    def held_totals(self) -> tuple[int, float]:
        """The in-flight worst case currently held (tokens, dollars)."""
        with self._lock:
            return self._held.held_totals()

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
            hold = self._held.find(hold_id)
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
            totals = self._spend.book_settled(
                step_id,
                actual,
                origin=origin,
                responses=responses,
                responses_without_usage=responses_without_usage,
                per_step=bool(step_id),
            )
            self._held.close_unknown(hold_id, step_id, origin=origin)
        self._hold_closed(hold_id, False)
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
            hold = self._held.find(hold_id)
        if hold is not None:
            return hold.charge(origin=origin, response_arrived=response_arrived)
        # Never admitted here: the historic path booked nothing, so book
        # nothing — but still mirror and flush — leaving a closed tombstone.
        with self._lock:
            totals = self._spend.attempt
            self._held.close_unknown(hold_id, "", origin=origin)
        self._hold_closed(hold_id, True)
        return totals

    # -- spend (charging) ----------------------------------------------------

    def attempt_totals(self) -> UsageTotals:
        """Cumulative Attempt spend, excluding in-flight holds."""
        with self._lock:
            return self._spend.attempt

    def step_totals(self, step_id: str) -> UsageTotals:
        """Cumulative spend of every Step Execution of ``step_id`` (§11.2)."""
        with self._lock:
            return self._spend.step_totals(step_id)

    def origins_enabled(self) -> bool:
        """Whether per-origin cells are tracked (never restarted from zero)."""
        with self._lock:
            return self._spend.origins_enabled

    def step_by_origin(self, step_id: str) -> dict[str, OriginCell]:
        """One step's cumulative spend per origin, zeros where nothing spent."""
        with self._lock:
            return self._spend.step_by_origin(step_id)

    def attempt_by_origin(self) -> dict[str, OriginCell] | None:
        """The Attempt spend per origin, or ``None`` where not recorded.

        ``None`` where the last flush carried no ``by_origin`` (an archived
        ledger): per-origin figures then stay ``unavailable`` and later
        flushes carry none — ``by_origin`` is never restarted from zero
        against a restored total.
        """
        with self._lock:
            return self._spend.attempt_by_origin()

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
            self._spend.restore(totals, by_origin)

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
        # Booking and the crossing check are one atomic step: concurrent
        # Sub-agent batches must not both read a pre-crossing meter (§11.5).
        with self._lock:
            self._spend.book_tool_calls(step_id, count, origin=origin)
            return crossed_limit(self._reading(step_id), moment=TOOL_CALL_MOMENT)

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
            self._spend.book_settled(
                step_id,
                delta,
                origin=origin,
                responses=responses,
                responses_without_usage=responses_without_usage,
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
