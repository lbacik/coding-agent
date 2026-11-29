"""The model-provider adapters: pins, prices, capability and retries.

This package is lazy (PEP 562): importing it — including implicitly, by
importing any :mod:`coding_agent.provider` submodule — must not import the
``langchain`` stack. The operator read path (``attempts list``/``show``,
offline ``status``) never touches a model client, and a read-only root
filesystem makes every extra import pay full source-compile cost on
Pi-class hardware. Attributes resolve from their defining submodule on
first use, so ``from coding_agent.provider import PinnedModel`` keeps
working.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "CHECK_EFFORT",
    "CHECK_IDENTITY",
    "CHECK_PRICE",
    "CHECK_TOOL_CALL_AUTO",
    "CHECK_TOOL_CALL_FORCED",
    "CHECK_USAGE",
    "ENDPOINTS",
    "GATEWAY_BASE_PATHS",
    "GATEWAY_ENDPOINTS",
    "GATEWAY_KINDS",
    "OUTCOME_NOT_RUN",
    "OUTCOME_PASSED",
    "OUTCOME_REFUSED",
    "OUTCOME_TEXT_ANSWER",
    "PROVIDER_ENDPOINTS",
    "REQUEST_OVERHEAD_TOKENS",
    "SAFETY_MARGIN_TOKENS",
    "UNHONOURED_EFFORT",
    "VIA_INVALID_EFFORT_REFUSED",
    "VIA_REPORTED",
    "CapabilityAssertionResult",
    "CapabilityCheck",
    "GatewayKind",
    "InvokableToolModel",
    "PinPolicy",
    "PinnedModel",
    "PriceTable",
    "ProviderCapabilityRefused",
    "ProviderCapabilityReport",
    "TokenPrices",
    "assert_provider_capability",
    "build_chat_model",
    "canonical_gateway_url",
    "gateway_base_url",
    "invoke_with_retry",
    "policy_for_pin",
    "price_for",
    "redact_report",
    "resolve_gateway_url",
]

_CAPABILITY_ATTRS = {
    "CHECK_EFFORT",
    "CHECK_IDENTITY",
    "CHECK_PRICE",
    "CHECK_TOOL_CALL_AUTO",
    "CHECK_TOOL_CALL_FORCED",
    "CHECK_USAGE",
    "OUTCOME_NOT_RUN",
    "OUTCOME_PASSED",
    "OUTCOME_REFUSED",
    "OUTCOME_TEXT_ANSWER",
    "UNHONOURED_EFFORT",
    "VIA_INVALID_EFFORT_REFUSED",
    "VIA_REPORTED",
    "CapabilityAssertionResult",
    "CapabilityCheck",
    "ProviderCapabilityRefused",
    "ProviderCapabilityReport",
    "assert_provider_capability",
    "redact_report",
}
_CONFIG_ATTRS = {"PinPolicy", "policy_for_pin"}
_PINNED_MODEL_ATTRS = {
    "ENDPOINTS",
    "GATEWAY_BASE_PATHS",
    "GATEWAY_ENDPOINTS",
    "GATEWAY_KINDS",
    "PROVIDER_ENDPOINTS",
    "GatewayKind",
    "InvokableToolModel",
    "PinnedModel",
    "build_chat_model",
    "canonical_gateway_url",
    "gateway_base_url",
    "resolve_gateway_url",
}
# The code-owned margin constants live in the import-free leaf
# :mod:`coding_agent.provider.model_margins` (re-exported by
# ``pinned_model`` for existing importers): resolving them from the leaf
# keeps `from coding_agent.provider import SAFETY_MARGIN_TOKENS` off the
# ``langchain`` stack the operator read path must avoid (issue #730).
_MARGIN_ATTRS = {"REQUEST_OVERHEAD_TOKENS", "SAFETY_MARGIN_TOKENS"}
_PRICE_TABLE_ATTRS = {"PriceTable", "TokenPrices", "price_for"}

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    **{n: ("coding_agent.provider.capability", n) for n in _CAPABILITY_ATTRS},
    **{n: ("coding_agent.provider.config", n) for n in _CONFIG_ATTRS},
    **{n: ("coding_agent.provider.pinned_model", n) for n in _PINNED_MODEL_ATTRS},
    **{n: ("coding_agent.provider.model_margins", n) for n in _MARGIN_ATTRS},
    **{n: ("coding_agent.provider.price_table", n) for n in _PRICE_TABLE_ATTRS},
    "invoke_with_retry": ("coding_agent.provider.retry", "invoke_with_retry"),
}
"""Lazy attribute targets (PEP 562); see the module docstring."""


def __getattr__(name: str) -> Any:
    """Resolve a package attribute from its defining submodule on first use."""
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module_name, attr_name = target
    return getattr(importlib.import_module(module_name), attr_name)


def __dir__() -> list[str]:
    """List the package's public attributes (the lazy ``__all__``)."""
    return sorted(__all__)
