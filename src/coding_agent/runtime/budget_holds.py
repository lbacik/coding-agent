"""Admission and holds for the Attempt budgets (§11.4, LIM-8).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (admission
is checked before every model request against the worst-case bound, held
while the request is in flight and settled with the actual usage on
response; a crash charges every still-open hold its worst case).

This is the admission-and-holds concern of ``AttemptBudgets``: the scoped
:class:`AdmissionHold` (spend, Run Ledger mirror and Attempt usage flush as
one operation) plus the :class:`HoldRegistry` owning the live holds. No
workflow arithmetic and no charging totals live here: the hold settles
through the owning budgets object, which keeps its public interface
unchanged.
"""

from __future__ import annotations

from types import TracebackType
from typing import TYPE_CHECKING, Self

from coding_agent.runtime.ceilings import OriginCell, UsageOrigin, UsageTotals

if TYPE_CHECKING:
    from coding_agent.runtime.step_limits import AttemptBudgets

__all__ = ["AdmissionHold", "HoldRegistry", "normalize_hold_origin"]


def normalize_hold_origin(origin: object) -> UsageOrigin:
    """One origin, or ``main`` where the caller passed an unknown value."""
    from coding_agent.runtime.ceilings import ORIGINS

    if origin in ORIGINS:
        return str(origin)
    return "main"


class AdmissionHold:
    """One scoped admission hold: spend, mirror and flush as one operation.

    Returned by :meth:`AttemptBudgets.admit_hold` (and, without a ledger
    mirror, by :meth:`AttemptBudgets.admit_request`). Each of :meth:`settle`,
    :meth:`charge` and :meth:`close` updates authoritative spend first, then
    mirrors to the Run Ledger, then flushes Attempt usage — all internally,
    so callers make one call instead of three. Mirror and flush are
    best-effort: a ledger failure never fails admission, settlement,
    charging, or the Step Execution.

    A hold that is closed or exits its context without an explicit
    settle/charge settles empty: zero spend, ledger status settled
    (not charged), usage flush still fires. Explicit charge remains the only
    path booking the admitted worst case. Settling or charging an already
    closed hold is a safe no-op returning current totals.
    """

    def __init__(
        self,
        budgets: AttemptBudgets,
        *,
        hold_id: str,
        step_id: str,
        seq: int | None,
        bound_tokens: int,
        bound_cost_usd: float,
        origin: UsageOrigin,
        closed: bool = False,
    ) -> None:
        self._budgets = budgets
        self._hold_id = hold_id
        self._step_id = step_id
        self.seq = seq
        self._bound_tokens = bound_tokens
        self._bound_cost_usd = bound_cost_usd
        self._origin = origin
        self._closed = closed

    @property
    def hold_id(self) -> str:
        """This hold's id, the Run Ledger admission-hold row key."""
        return self._hold_id

    @property
    def step_id(self) -> str:
        """The step this hold was admitted under."""
        return self._step_id

    @property
    def bound_tokens(self) -> int:
        """The admitted worst-case token bound."""
        return self._bound_tokens

    @property
    def bound_cost_usd(self) -> float:
        """The admitted worst-case dollar bound."""
        return self._bound_cost_usd

    @property
    def origin(self) -> UsageOrigin:
        """The origin this hold settles under where none is passed."""
        return self._origin

    @property
    def closed(self) -> bool:
        """Whether the hold already settled, charged, or closed empty."""
        return self._closed

    def settle(
        self,
        actual: UsageTotals,
        step_id: str | None = None,
        *,
        origin: UsageOrigin | None = None,
        responses: int = 0,
        responses_without_usage: int = 0,
    ) -> UsageTotals:
        """Settle the hold with the actual usage on response (§11.4).

        A safe no-op returning current totals where already closed.
        """
        budgets = self._budgets
        with budgets._lock:
            if self._closed:
                return budgets._attempt
            self._closed = True
            resolved = step_id or self._step_id
            resolved_origin: UsageOrigin = normalize_hold_origin(
                origin if origin is not None else self._origin
            )
            budgets._attempt = budgets._attempt + actual
            if resolved:
                budgets._per_step[resolved] = (
                    budgets._per_step.get(resolved, UsageTotals()) + actual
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
                budgets._add_origin_cell(
                    resolved,
                    resolved_origin,
                    budgets._cell_from_totals(
                        actual,
                        responses=responses,
                        responses_without_usage=responses_without_usage,
                    ),
                )
            totals = budgets._attempt
        budgets._mirror_settle(self._hold_id, charged=False)
        budgets._mirror_flush()
        return totals

    def charge(
        self,
        *,
        origin: UsageOrigin | None = None,
        response_arrived: bool = False,
    ) -> UsageTotals:
        """Charge the hold's admitted worst case (LIM-8).

        A safe no-op returning current totals where already closed. See
        :meth:`AttemptBudgets.charge_hold` for the accounting.
        """
        budgets = self._budgets
        with budgets._lock:
            if self._closed:
                return budgets._attempt
            self._closed = True
            resolved_origin: UsageOrigin = normalize_hold_origin(
                origin if origin is not None else self._origin
            )
            worst = UsageTotals(
                tokens=self._bound_tokens,
                effective_tokens=self._bound_tokens,
                cost_usd=self._bound_cost_usd,
                input_tokens=self._bound_tokens,
                output_tokens=0,
                cost_input_usd=self._bound_cost_usd,
            )
            budgets._attempt = budgets._attempt + worst
            budgets._per_step[self._step_id] = (
                budgets._per_step.get(self._step_id, UsageTotals()) + worst
            )
            budgets._add_origin_cell(
                self._step_id,
                resolved_origin,
                OriginCell(
                    input_tokens=self._bound_tokens,
                    cost_input_usd=self._bound_cost_usd,
                    effective_tokens=self._bound_tokens,
                    responses=1,
                    responses_without_usage=1,
                    requests_without_response=0 if response_arrived else 1,
                ),
            )
            totals = budgets._attempt
        budgets._mirror_settle(self._hold_id, charged=True)
        budgets._mirror_flush()
        return totals

    def close(self) -> UsageTotals:
        """Settle an unused hold empty: zero spend, settled, flush fires.

        A safe no-op returning current totals where already closed.
        """
        return self.settle(UsageTotals())

    def __enter__(self) -> Self:
        """Enter the hold's scope: exit settles it empty unless settled."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Exit the hold's scope, settling empty where still open."""
        self.close()

    # No __del__ backstop by design: settling takes the meter lock and
    # performs ledger I/O, neither of which is safe during garbage
    # collection (a hang there is not an exception and cannot be swallowed,
    # unlike ledger failures). Every lifecycle ends its hold explicitly —
    # settle, charge, or close — and the meter retains each hold so a
    # repeated settle/charge stays a no-op (criterion 4).




class HoldRegistry:
    """The live admission holds, owned by one ``AttemptBudgets`` (§11.4)."""

    def __init__(self) -> None:
        self._holds: dict[str, AdmissionHold] = {}

    def register(self, hold_id: str, hold: AdmissionHold) -> None:
        """Retain ``hold`` under ``hold_id`` (repeats stay a safe no-op)."""
        self._holds[hold_id] = hold

    def get(self, hold_id: str) -> AdmissionHold | None:
        """The hold for ``hold_id``, even where already closed."""
        return self._holds.get(hold_id)

    def open_hold(self, hold_id: str) -> AdmissionHold | None:
        """The still-open hold for ``hold_id``, if one is held."""
        hold = self._holds.get(hold_id)
        if hold is None or hold.closed:
            return None
        return hold

    def open_hold_ids(self) -> tuple[str, ...]:
        """Every still-open admission hold, for crash charging (LIM-8)."""
        return tuple(
            hold_id for hold_id, hold in self._holds.items() if not hold.closed
        )

    def hold_bound(self, hold_id: str) -> tuple[int, float] | None:
        """The worst-case bound one open hold carries, if still held."""
        hold = self._holds.get(hold_id)
        if hold is None or hold.closed:
            return None
        return hold.bound_tokens, hold.bound_cost_usd

    def held_totals(self) -> tuple[int, float]:
        """The in-flight worst case currently held (tokens, dollars)."""
        tokens = sum(
            hold.bound_tokens for hold in self._holds.values() if not hold.closed
        )
        cost = sum(
            hold.bound_cost_usd for hold in self._holds.values() if not hold.closed
        )
        return tokens, cost

    def __len__(self) -> int:
        return len(self._holds)

    def __setitem__(self, hold_id: str, hold: AdmissionHold) -> None:
        """Retain ``hold`` under ``hold_id`` (dict-compatible for the facade)."""
        self._holds[hold_id] = hold


