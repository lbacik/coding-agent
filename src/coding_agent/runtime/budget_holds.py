"""Admission and holds for the Attempt budgets (§11.4, LIM-8).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §11 (admission
is checked before every model request against the worst-case bound, held
while the request is in flight and settled with the actual usage on
response; a crash charges every still-open hold its worst case).

This is the admission-and-holds concern of ``AttemptBudgets``: the scoped
:class:`AdmissionHold` (spend, Run Ledger mirror and Attempt usage flush as
one operation), the :class:`HoldRegistry` opening and retaining the live
holds, and the best-effort sink call the ledger mirror and the usage flush
share. A hold books through the :class:`SpendLedger` under the meter lock
it is given and reports each closing through one callback, so it is
testable without the ``AttemptBudgets`` facade. No ceiling arithmetic lives
here.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from types import TracebackType
from typing import Self

from coding_agent.runtime.budget_charges import SpendLedger, normalize_origin
from coding_agent.runtime.ceilings import UsageOrigin, UsageTotals

__all__ = ["AdmissionHold", "HoldClosed", "HoldRegistry", "call_sink_quietly"]


HoldClosed = Callable[[str, bool], None]
"""Called once a hold closes, outside the lock: ``(hold_id, charged)``.

The owner mirrors the settlement to the Run Ledger and flushes Attempt
usage here; both are best-effort and never raise into the hold.
"""


def call_sink_quietly(sink: Callable[..., None] | None, *args: object) -> None:
    """Call one optional Run Ledger sink, never failing (§13.2).

    A missing sink mirrors nothing; a failing sink never fails admission,
    settlement, charging, or the Step Execution.
    """
    if sink is None:
        return
    try:
        sink(*args)
    except Exception:
        pass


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
        *,
        spend: SpendLedger,
        lock: threading.RLock,
        on_closed: HoldClosed,
        hold_id: str,
        step_id: str,
        seq: int | None,
        bound_tokens: int,
        bound_cost_usd: float,
        origin: UsageOrigin,
        closed: bool = False,
    ) -> None:
        self._spend = spend
        self._lock = lock
        self._on_closed = on_closed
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
        with self._lock:
            if self._closed:
                return self._spend.attempt
            self._closed = True
            resolved = step_id or self._step_id
            totals = self._spend.book_settled(
                resolved,
                actual,
                origin=origin if origin is not None else self._origin,
                responses=responses,
                responses_without_usage=responses_without_usage,
                per_step=bool(resolved),
            )
        self._on_closed(self._hold_id, False)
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
        with self._lock:
            if self._closed:
                return self._spend.attempt
            self._closed = True
            totals = self._spend.book_worst_case(
                self._step_id,
                origin=origin if origin is not None else self._origin,
                bound_tokens=self._bound_tokens,
                bound_cost_usd=self._bound_cost_usd,
                response_arrived=response_arrived,
            )
        self._on_closed(self._hold_id, True)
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
    """The Attempt's admission holds, open and closed (§11.4, LIM-8).

    Opens every hold against one :class:`SpendLedger` and meter lock, and
    retains each one after it closes, so a repeated settle or charge stays
    a no-op and a crash can charge every hold still open. No locks of its
    own: the owning ``AttemptBudgets`` holds the meter lock around every
    call.
    """

    def __init__(
        self, *, spend: SpendLedger, lock: threading.RLock, on_closed: HoldClosed
    ) -> None:
        self._spend = spend
        self._lock = lock
        self._on_closed = on_closed
        self._holds: dict[str, AdmissionHold] = {}

    def _retain(
        self,
        hold_id: str,
        step_id: str,
        *,
        bound_tokens: int,
        bound_cost_usd: float,
        origin: object,
        closed: bool,
    ) -> AdmissionHold:
        hold = AdmissionHold(
            spend=self._spend,
            lock=self._lock,
            on_closed=self._on_closed,
            hold_id=hold_id,
            step_id=step_id,
            seq=None,
            bound_tokens=bound_tokens,
            bound_cost_usd=bound_cost_usd,
            origin=normalize_origin(origin),
            closed=closed,
        )
        self._holds[hold_id] = hold
        return hold

    def open(
        self,
        step_id: str,
        *,
        bound_tokens: int,
        bound_cost_usd: float,
        origin: object,
    ) -> AdmissionHold:
        """Hold one admitted worst-case bound under a fresh hold id."""
        return self._retain(
            f"hold-{uuid.uuid4().hex[:12]}",
            step_id,
            bound_tokens=bound_tokens,
            bound_cost_usd=bound_cost_usd,
            origin=origin,
            closed=False,
        )

    def close_unknown(self, hold_id: str, step_id: str, *, origin: object) -> None:
        """Retain a closed tombstone for a hold never admitted here.

        A repeated settle or charge of ``hold_id`` then finds it closed and
        books nothing.
        """
        self._retain(
            hold_id,
            step_id,
            bound_tokens=0,
            bound_cost_usd=0.0,
            origin=origin,
            closed=True,
        )

    def find(self, hold_id: str) -> AdmissionHold | None:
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
        hold = self.open_hold(hold_id)
        if hold is None:
            return None
        return hold.bound_tokens, hold.bound_cost_usd

    def held_totals(self) -> tuple[int, float]:
        """The in-flight worst case currently held (tokens, dollars)."""
        open_holds = [hold for hold in self._holds.values() if not hold.closed]
        return (
            sum(hold.bound_tokens for hold in open_holds),
            sum(hold.bound_cost_usd for hold in open_holds),
        )
