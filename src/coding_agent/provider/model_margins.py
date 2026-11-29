"""The code-owned model context margins: one shared leaf, no imports.

Contract: ``docs/contract/mvp-runtime-contract.md`` §2.1 (the safety
margin and request overhead every pin's threshold must exceed).

This module owns the two code-owned token constants once: the safety
margin and the request overhead subtracted from every configured bound
by :mod:`coding_agent.runtime.context_budget`. It imports nothing —
not even the provider package's entry point — so the operator read
path (and the workflow validator) can reach the margins without
importing the model adapters or ``langchain``. :mod:`coding_agent.
provider.pinned_model` re-exports both names, so existing importers
keep working against a single implementation.
"""

from __future__ import annotations

SAFETY_MARGIN_TOKENS = 1_000
"""The code-owned safety margin every pin's threshold must exceed (§2.1)."""

REQUEST_OVERHEAD_TOKENS = 1_000
"""The code-owned request overhead every pin's threshold must exceed (§2.1)."""
