from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from coding_agent.provider.pinned_model import PinnedModel


@dataclass(frozen=True)
class TokenPrices:
    """Dollars per million tokens, one bucket at a time.

    Never a single input/output pair (ADR 0009): a cache read and a cache
    write are separate buckets from an uncached token — `input_tokens` is
    the whole prompt including cache hits, and a cache write may land in a
    provider-specific field entirely.
    """

    input: float
    output: float
    cache_read: float
    cache_write: float


PriceTable = dict[str, TokenPrices]


class _PinnedKey(Protocol):
    """The only pin surface the price lookup needs: its price-table key."""

    @property
    def key(self) -> str: ...


def price_for(table: PriceTable, pin: PinnedModel | _PinnedKey) -> TokenPrices | None:
    """The pin's prices from ``table``, or ``None`` where unpinned.

    Takes only the pin's ``key``: a structural read, so the ledger read
    path never imports the pinned-model adapter to price a stored record.
    """
    return table.get(pin.key)
