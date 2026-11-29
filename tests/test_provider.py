"""The provider layer: the Pinned Model, prices, retry and the Provider
Capability Assertion.

Contract: ``docs/contract/mvp-runtime-contract.md`` §2.1 (the Pinned Model
and ``api_key_env``), §18 (preflight and startup checks) and
[ADR 0009](../docs/adr/0009-provider-capability-is-established-by-attempting.md).

MVP row ids: L1-4, L1-4a, L1-5. Step-workflow row id: L1-4b.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any, cast

import pytest
from langchain_core.exceptions import ModelAPIError, ModelInvalidRequestError
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import BaseTool
from pydantic import SecretStr

from coding_agent.provider.capability import (
    CHECK_EFFORT,
    CHECK_IDENTITY,
    CHECK_PRICE,
    CHECK_TOOL_CALL_AUTO,
    CHECK_TOOL_CALL_FORCED,
    CHECK_USAGE,
    OUTCOME_NOT_RUN,
    OUTCOME_PASSED,
    OUTCOME_REFUSED,
    OUTCOME_TEXT_ANSWER,
    UNHONOURED_EFFORT,
    VIA_INVALID_EFFORT_REFUSED,
    VIA_REPORTED,
    CapabilityAssertionResult,
    ProviderCapabilityRefused,
    ProviderCapabilityReport,
    assert_provider_capability,
    redact_report,
)
from coding_agent.provider.config import (
    policy_for_pin,
)
from coding_agent.provider.pinned_model import (
    PROVIDER_ENDPOINTS,
    REQUEST_OVERHEAD_TOKENS,
    SAFETY_MARGIN_TOKENS,
    PinnedModel,
    build_chat_model,
    canonical_gateway_url,
    gateway_base_url,
    resolve_gateway_url,
)
from coding_agent.provider.price_table import TokenPrices, price_for
from coding_agent.provider.retry import invoke_with_retry


class FakeChatModel:
    """A scripted chat model: each `invoke` pops the next queued outcome —
    an `AIMessage` to return, or an exception to raise. Structurally
    satisfies `InvokableToolModel`/`InvokableModel` without inheriting them.
    """

    def __init__(
        self, outcomes: list[BaseMessage | Exception], *, bind_tools_error: Exception | None = None
    ) -> None:
        self._outcomes = list(outcomes)
        self._bind_tools_error = bind_tools_error
        self.calls = 0
        self.call_kwargs: list[dict[str, Any]] = []
        self.tool_choices: list[str | None] = []

    def bind_tools(
        self, tools: Sequence[BaseTool], tool_choice: str | None = None
    ) -> FakeChatModel:
        self.tool_choices.append(tool_choice)
        if self._bind_tools_error is not None:
            raise self._bind_tools_error
        return self

    def invoke(self, input: LanguageModelInput, **kwargs: Any) -> BaseMessage:
        self.calls += 1
        self.call_kwargs.append(kwargs)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _ai_message(
    *,
    tool_calls: list[dict[str, object]] | None = None,
    total_tokens: int | None = 12,
    reported_effort: str | None = None,
    response_model: str | None = None,
) -> AIMessage:
    usage = None if total_tokens is None else {"input_tokens": 8, "output_tokens": 4, "total_tokens": total_tokens}
    metadata: dict[str, Any] = {"model": PIN.model if response_model is None else response_model}
    if reported_effort is not None:
        metadata["reasoning_effort"] = reported_effort
    return AIMessage(
        content="",
        tool_calls=tool_calls or [],
        usage_metadata=usage,
        response_metadata=metadata,
    )


PIN = PinnedModel(
    provider="anthropic",
    model="claude-sonnet-5",
    endpoint="messages",
    effort="medium",
    output_cap_tokens=32000,
    context_threshold_tokens=80000,
    context_window_tokens=1000000,
)
PRICE_TABLE = {PIN.key: TokenPrices(input=1.0, output=1.0, cache_read=1.0, cache_write=1.0)}

_PROBE_CALL: dict[str, object] = {"name": "capability_probe", "args": {"city": "paris"}, "id": "call_1", "type": "tool_call"}


def _effort_refused() -> ModelInvalidRequestError:
    """What both providers answer to an invalid effort value: a 400."""
    return ModelInvalidRequestError(
        "Error code: 400 - output_config.effort: Input should be 'low', 'medium' or 'high'"
    )


# --- PinnedModel -------------------------------------------------------------


def test_pinned_model_key_names_provider_model_and_endpoint() -> None:
    assert PIN.key == "anthropic:claude-sonnet-5@messages"


def test_pinned_model_rejects_anthropic_on_the_wrong_endpoint() -> None:
    with pytest.raises(ValueError, match="messages"):
        PinnedModel(provider="anthropic", model="claude-sonnet-5", endpoint="responses", effort="medium")


def test_pinned_model_rejects_openai_on_the_default_endpoint() -> None:
    with pytest.raises(ValueError, match="responses"):
        PinnedModel(provider="openai", model="gpt-5.6-terra", endpoint="messages", effort="medium")


def test_build_chat_model_uses_the_given_api_key_for_either_provider() -> None:
    """``api_key_env`` names the credential (§2.1): its value is passed to
    the adapter explicitly, so a name other than the SDK default works."""
    anthropic = build_chat_model(PIN, api_key="configured-anthropic-key")
    openai = build_chat_model(
        PinnedModel(provider="openai", model="gpt-5.6-luna", endpoint="responses", effort="medium"),
        api_key="configured-openai-key",
    )

    assert getattr(anthropic, "anthropic_api_key").get_secret_value() == "configured-anthropic-key"  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(openai, "openai_api_key").get_secret_value() == "configured-openai-key"  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol


def test_configured_providers_are_forced_onto_the_right_endpoint() -> None:
    assert PROVIDER_ENDPOINTS == {"anthropic": "messages", "openai": "responses"}


# --- Gateway pins -------------------------------------------------------------


def _gateway_pin(**overrides: object) -> PinnedModel:
    fields: dict[str, object] = {
        "provider": "litellm",
        "model": "muse-spark-1.3-contributor",
        "endpoint": "responses",
        "effort": "medium",
        "gateway_url": "http://pi.lan:4000",
        "output_cap_tokens": 32000,
        "context_threshold_tokens": 100000,
        "context_window_tokens": 1000000,
    }
    fields.update(overrides)
    return PinnedModel(**fields)  # type: ignore[arg-type]


def test_gateway_pin_key_is_the_kind_model_and_endpoint_label() -> None:
    pin = _gateway_pin()

    assert pin.is_gateway
    assert pin.key == "litellm:muse-spark-1.3-contributor@responses"
    assert not PIN.is_gateway


def test_gateway_pin_rejects_the_wrong_endpoint() -> None:
    with pytest.raises(ValueError, match="responses"):
        _gateway_pin(endpoint="messages")


def test_direct_pin_rejects_partial_token_keys() -> None:
    with pytest.raises(ValueError, match="must be a positive integer"):
        PinnedModel(
            provider="anthropic",
            model="claude-sonnet-5",
            endpoint="messages",
            effort="medium",
            output_cap_tokens=32000,
        )
    with pytest.raises(ValueError, match="must be a positive integer"):
        PinnedModel(
            provider="anthropic",
            model="claude-sonnet-5",
            endpoint="messages",
            effort="medium",
            context_threshold_tokens=100000,
        )
    with pytest.raises(ValueError, match="must be a positive integer"):
        PinnedModel(
            provider="anthropic",
            model="claude-sonnet-5",
            endpoint="messages",
            effort="medium",
            context_window_tokens=1000000,
        )


def test_direct_pin_accepts_all_three_token_keys() -> None:
    pin = PinnedModel(
        provider="anthropic",
        model="claude-sonnet-5",
        endpoint="messages",
        effort="medium",
        output_cap_tokens=32000,
        context_threshold_tokens=80000,
        context_window_tokens=1000000,
    )
    assert pin.output_cap_tokens == 32000
    assert pin.context_threshold_tokens == 80000
    assert pin.context_window_tokens == 1000000


def test_direct_pin_rejects_threshold_plus_cap_above_window() -> None:
    with pytest.raises(ValueError, match="context-threshold-tokens"):
        PinnedModel(
            provider="anthropic",
            model="claude-sonnet-5",
            endpoint="messages",
            effort="medium",
            output_cap_tokens=32000,
            context_threshold_tokens=990000,
            context_window_tokens=1000000,
        )


def test_gateway_pin_rejects_a_threshold_at_the_safety_plus_overhead_floor() -> None:
    floor = SAFETY_MARGIN_TOKENS + REQUEST_OVERHEAD_TOKENS
    with pytest.raises(ValueError, match="context-threshold-tokens"):
        _gateway_pin(context_threshold_tokens=floor)


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("http://pi.lan:4000", "http://pi.lan:4000"),
        ("HTTP://PI.LAN:4000/", "http://pi.lan:4000"),
        ("http://pi.lan:4000/v1/", "http://pi.lan:4000/v1"),
        ("https://PI.LAN:4000/V1", "https://pi.lan:4000/V1"),
    ],
)
def test_canonical_gateway_url_lowercases_scheme_and_host(
    raw: str, canonical: str
) -> None:
    assert canonical_gateway_url(raw) == canonical


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://pi.lan:4000",
        "http://user:pass@pi.lan:4000",
        "http://pi.lan:4000?key=value",
        "http://pi.lan:4000#section",
        "http:///no-host",
        "//pi.lan:4000",
        "http://pi.lan:4000:badport",
    ],
)
def test_canonical_gateway_url_refuses_non_literal_urls(raw: str) -> None:
    with pytest.raises(ValueError, match="gateway URL"):
        canonical_gateway_url(raw)


def test_resolve_gateway_url_canonicalises_the_value() -> None:
    """§4.1: an env-sourced address resolves to the same canonical form as a
    literal ``gateway.url``."""
    assert (
        resolve_gateway_url("muse", "LITELLM_PROXY_URL", {"LITELLM_PROXY_URL": "HTTP://Pi.LAN:4000/"})
        == "http://pi.lan:4000"
    )


def test_resolve_gateway_url_refuses_an_unset_variable() -> None:
    """§4.1: an unset variable refuses, naming the variable."""
    with pytest.raises(ValueError, match=r"models\.muse\.gateway\.url-env: LITELLM_PROXY_URL is not set"):
        resolve_gateway_url("muse", "LITELLM_PROXY_URL", {})


def test_resolve_gateway_url_refuses_an_empty_value() -> None:
    """§4.1: an empty value refuses, naming the variable."""
    with pytest.raises(ValueError, match=r"models\.muse\.gateway\.url-env: LITELLM_PROXY_URL is empty"):
        resolve_gateway_url("muse", "LITELLM_PROXY_URL", {"LITELLM_PROXY_URL": ""})


@pytest.mark.parametrize(
    "value",
    [
        "ftp://pi.lan:4000",
        "http://user:SEKRET@pi.lan:4000",
        "http://pi.lan:4000?key=value",
        "http://pi.lan:4000#section",
        "http:///no-host",
        "http://pi.lan:4000:badport",
    ],
)
def test_resolve_gateway_url_refuses_malformed_values_without_echoing_them(
    value: str,
) -> None:
    """§4.1: a malformed value refuses naming the variable and the rule —
    never the value, which may carry userinfo."""
    with pytest.raises(ValueError) as excinfo:
        resolve_gateway_url("muse", "LITELLM_PROXY_URL", {"LITELLM_PROXY_URL": value})

    message = str(excinfo.value)
    assert "models.muse.gateway.url-env: LITELLM_PROXY_URL" in message
    assert "SEKRET" not in message
    assert value not in message


def test_build_chat_model_serves_a_gateway_pin_from_the_gateway_v1() -> None:
    """A gateway pin builds the OpenAI chat model on the Responses API
    against the gateway's ``/v1``: the gateway key, the pinned effort, the
    pin's output cap, ``store: False`` and the encrypted-reasoning include —
    with response headers exposed on each message, for the identity ticket."""
    model = build_chat_model(_gateway_pin(), api_key="test-gateway-key")

    assert getattr(model, "openai_api_base") == "http://pi.lan:4000/v1"  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "reasoning_effort") == "medium"  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "max_tokens") == 32000  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "store") is False  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "include") == ["reasoning.encrypted_content"]  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "include_response_headers") is True  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "use_responses_api") is True  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol


def test_build_chat_model_sends_a_self_contained_turn_on_the_direct_openai_pin() -> None:
    """The direct ``openai`` pin carries the same self-contained turn as a
    gateway pin (ADR 0010): ``store: False`` and the encrypted-reasoning
    include, so the reasoning travels inside the turn instead of referring
    to provider-side state."""
    pin = PinnedModel(provider="openai", model="gpt-5.6-luna", endpoint="responses", effort="medium")
    model = build_chat_model(pin, api_key="configured-openai-key")

    assert getattr(model, "use_responses_api") is True  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "store") is False  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol
    assert getattr(model, "include") == ["reasoning.encrypted_content"]  # noqa: B009 -- provider attrs live on the langchain model, undeclared on the Protocol


def test_direct_openai_pin_request_payload_is_self_contained() -> None:
    """The direct pin's actual request payload — what the client would send,
    not only the model attributes — carries ``store: False`` and the
    encrypted-reasoning include, with no network call."""
    pin = PinnedModel(provider="openai", model="gpt-5.6-luna", endpoint="responses", effort="medium")
    model = build_chat_model(pin, api_key="configured-openai-key")

    payload = cast(Any, model)._get_request_payload([HumanMessage(content="hi")])

    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]


def test_direct_anthropic_pin_carries_no_responses_containment_fields() -> None:
    """The Anthropic pin is unchanged: ``thinking`` blocks already carry
    their signature inside the turn, so no ``store``/``include`` is added."""
    model = build_chat_model(PIN, api_key="configured-anthropic-key")

    assert getattr(model, "store", None) is None
    assert getattr(model, "include", None) is None


def test_gateway_adapter_surfaces_the_reported_reasoning_effort() -> None:
    """The Responses body echoes the effort the turn ran at; the adapter
    surfaces it on the message, the way gateway headers are exposed."""
    from support.fake_gateway import (
        FakeGatewayTransport,
        queue_responder,
        recording_response,
    )

    pin = _gateway_pin(effort="high")
    transport = FakeGatewayTransport(
        queue_responder([recording_response("litellm_probe_ok_reported_high_200.json")])
    )
    model = build_chat_model(pin, api_key="test-gateway-key", transport=transport)

    response = model.bind_tools([]).invoke("hi")

    assert isinstance(response, AIMessage)
    assert response.response_metadata.get("reasoning_effort") == "high"


def test_gateway_adapter_leaves_the_effort_absent_where_unreported() -> None:
    """Where the Responses body reports no effort (Anthropic has no such
    field), the key stays absent: no evidence either way."""
    from support.fake_gateway import (
        FakeGatewayTransport,
        queue_responder,
        recording_response,
    )

    pin = _gateway_pin()
    transport = FakeGatewayTransport(
        queue_responder([recording_response("litellm_probe_ok_200.json")])
    )
    model = build_chat_model(pin, api_key="test-gateway-key", transport=transport)

    response = model.bind_tools([]).invoke("hi")

    assert isinstance(response, AIMessage)
    assert "reasoning_effort" not in response.response_metadata


def test_direct_openai_adapter_surfaces_the_reported_reasoning_effort() -> None:
    """The direct ``openai:`` Responses path shares the same construction
    seam, so a reported effort reaches ``response_metadata`` there too."""
    import httpx
    from langchain_openai import ChatOpenAI
    from support.fake_gateway import (
        FakeGatewayTransport,
        queue_responder,
        recording_response,
    )

    from coding_agent.provider.pinned_model import _install_responses_effort_hook

    _install_responses_effort_hook()

    transport = FakeGatewayTransport(
        queue_responder([recording_response("litellm_probe_ok_reported_high_200.json")])
    )
    model = ChatOpenAI(
        model="gpt-5.6-luna",
        api_key=SecretStr("test-openai-key"),
        reasoning_effort="high",
        use_responses_api=True,
        store=False,
        include=["reasoning.encrypted_content"],
        http_client=httpx.Client(transport=transport),
    )

    response = model.bind_tools([]).invoke("hi")

    assert isinstance(response, AIMessage)
    assert response.response_metadata.get("reasoning_effort") == "high"


def test_gateway_base_url_keeps_an_explicit_v1_suffix() -> None:
    pin = _gateway_pin(gateway_url="http://pi.lan:4000/v1")

    assert gateway_base_url(pin) == "http://pi.lan:4000/v1"


def test_gateway_base_url_appends_v1_to_a_bare_gateway_url() -> None:
    assert gateway_base_url(_gateway_pin()) == "http://pi.lan:4000/v1"


def test_policy_for_pin_resolves_a_gateway_pin_from_the_pin_itself() -> None:
    policy = policy_for_pin(_gateway_pin())

    assert policy.output_cap == 32000
    assert policy.context_window is not None
    assert policy.context_window.threshold_tokens == 100000
    assert policy.context_window.safety_margin_tokens == SAFETY_MARGIN_TOKENS
    assert policy.context_window.request_overhead_tokens == REQUEST_OVERHEAD_TOKENS
    assert policy.model_context_window_tokens == 1000000


def test_code_owned_provider_table_carries_no_token_budget() -> None:
    """The only closed code-owned table for direct pins is provider →
    endpoint: no code-owned window, output-cap or price table remains."""
    assert PROVIDER_ENDPOINTS == {"anthropic": "messages", "openai": "responses"}
    import coding_agent.provider.config as provider_config

    assert not hasattr(provider_config, "PINNED_MODELS")
    assert not hasattr(provider_config, "DEFAULT_CONTEXT_WINDOWS")
    assert not hasattr(provider_config, "DEFAULT_OUTPUT_CAPS")
    assert not hasattr(provider_config, "DEFAULT_PRICE_TABLE")


# --- Price Table --------------------------------------------------------------


def test_price_for_missing_pin_is_none() -> None:
    other = PinnedModel(provider="openai", model="gpt-5.6-terra", endpoint="responses", effort="medium")
    assert price_for(PRICE_TABLE, other) is None


def test_price_for_configured_pins_in_default_table() -> None:
    pins = [
        PinnedModel(
            provider="anthropic",
            model="claude-sonnet-5",
            endpoint="messages",
            effort="medium",
        ),
        PinnedModel(
            provider="openai",
            model="gpt-5.6-luna",
            endpoint="responses",
            effort="medium",
        ),
    ]
    table = {
        pin.key: TokenPrices(
            input=1.0, output=1.0, cache_read=1.0, cache_write=1.0
        )
        for pin in pins
    }
    for pin in pins:
        assert price_for(table, pin) is not None


# --- assert_provider_capability -----------------------------------------------


def _report_of(result_or_error: CapabilityAssertionResult | ProviderCapabilityRefused) -> ProviderCapabilityReport:
    """The Provider Capability Report a pass returns or a refusal carries."""
    if isinstance(result_or_error, CapabilityAssertionResult):
        return result_or_error.report
    assert result_or_error.report is not None
    return result_or_error.report


def _check_by_name(report: ProviderCapabilityReport) -> dict[str, Any]:
    return {check.check: check for check in report.checks}


def test_capability_assertion_passes_on_a_well_formed_tool_call() -> None:
    auto = _ai_message(tool_calls=[_PROBE_CALL], reported_effort="medium")
    model = FakeChatModel([auto, _ai_message(tool_calls=[])])

    result = assert_provider_capability(PIN, model, PRICE_TABLE)

    # The object returned by the model is exactly what gets asserted on and
    # returned — never rebuilt (ADR 0010).
    assert result.response is auto
    assert result.pin is PIN
    # The gating leg binds unforced (`auto`); only the diagnostic forced
    # probe binds the forced choice naming the probe tool.
    assert model.tool_choices == [None, "capability_probe"]
    # The reported effort matches the pin, so no invalid-effort probe runs.
    assert model.calls == 2
    assert model.call_kwargs == [{}, {}]
    report = result.report
    assert report.pin_key == PIN.key
    assert [check.check for check in report.checks] == [
        CHECK_PRICE,
        CHECK_TOOL_CALL_AUTO,
        CHECK_TOOL_CALL_FORCED,
        CHECK_USAGE,
        CHECK_IDENTITY,
        CHECK_EFFORT,
    ]
    by_check = _check_by_name(report)
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_PASSED
    assert by_check[CHECK_TOOL_CALL_AUTO].gating is True
    forced = by_check[CHECK_TOOL_CALL_FORCED]
    assert forced.outcome == OUTCOME_TEXT_ANSWER
    assert forced.gating is False
    assert by_check[CHECK_USAGE].outcome == OUTCOME_PASSED
    assert by_check[CHECK_IDENTITY].outcome == OUTCOME_PASSED
    effort = by_check[CHECK_EFFORT]
    assert effort.outcome == OUTCOME_PASSED
    assert effort.via == VIA_REPORTED
    assert (effort.reported, effort.pinned) == ("medium", "medium")


def test_l1_4a_effort_is_established_by_attempting_an_invalid_value() -> None:
    """L1-4a: where the probe response reports no effort, the effort pin is
    established by a live call, not a lookup.

    The gating call runs under the pinned effort (no override); the
    invalid-effort probe is the same unforced request with an invalid
    effort, which the provider must refuse naming the effort.
    """
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[_PROBE_CALL]),
            _ai_message(tool_calls=[]),
            _effort_refused(),
        ]
    )

    result = assert_provider_capability(PIN, model, PRICE_TABLE)

    assert model.calls == 3
    assert model.call_kwargs[0] == {}
    assert model.call_kwargs[1] == {}
    assert model.call_kwargs[2] == {"reasoning_effort": UNHONOURED_EFFORT}
    # The invalid-effort probe binds unforced, like the gating probe; the
    # diagnostic forced probe in between binds the forced choice.
    assert model.tool_choices == [None, "capability_probe", None]
    effort = _check_by_name(result.report)[CHECK_EFFORT]
    assert effort.outcome == OUTCOME_PASSED
    assert effort.via == VIA_INVALID_EFFORT_REFUSED


def test_l1_4_refuses_when_the_provider_accepts_an_invalid_effort() -> None:
    """L1-4: an effort setting that never reaches the provider is refused —
    the pinned effort would be silently dropped from every Attempt."""
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[_PROBE_CALL]),
            _ai_message(tool_calls=[]),
            _ai_message(tool_calls=[_PROBE_CALL]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="effort is not honoured") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    effort = _check_by_name(_report_of(excinfo.value))[CHECK_EFFORT]
    assert effort.outcome == OUTCOME_REFUSED
    assert effort.via == VIA_INVALID_EFFORT_REFUSED


def test_l1_4_an_invalid_request_that_does_not_name_effort_establishes_nothing() -> None:
    """ADR 0009: the provider's refusal names the effort parameter or value;
    a 400 for some other reason does not prove the effort reaches the wire."""
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[_PROBE_CALL]),
            _ai_message(tool_calls=[]),
            ModelInvalidRequestError("max_tokens too large"),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="does not name the effort"):
        assert_provider_capability(PIN, model, PRICE_TABLE)


def test_l1_4_refuses_when_the_effort_probe_fails_for_another_reason() -> None:
    """Only an invalid-request refusal counts as the effort reaching the
    provider; any other failure leaves it unestablished, and that refuses."""
    # The effort probe retries a transient failure like any call, and the
    # third exhausts it.
    outcomes: list[BaseMessage | Exception] = [
        _ai_message(tool_calls=[_PROBE_CALL]),
        _ai_message(tool_calls=[]),
    ]
    outcomes += [ModelAPIError("connection reset")] * 3
    model = FakeChatModel(outcomes)

    with pytest.raises(ProviderCapabilityRefused, match="could not establish"):
        assert_provider_capability(PIN, model, PRICE_TABLE)


def test_capability_assertion_refuses_without_a_price_table_entry() -> None:
    model = FakeChatModel([_ai_message(tool_calls=[{"name": "x", "args": {}, "id": "1", "type": "tool_call"}])])

    with pytest.raises(ProviderCapabilityRefused, match="Price Table") as excinfo:
        assert_provider_capability(PIN, model, {})

    # A missing price is caught before spending on a live call.
    assert model.calls == 0
    by_check = _check_by_name(_report_of(excinfo.value))
    assert by_check[CHECK_PRICE].outcome == OUTCOME_REFUSED
    for name in (
        CHECK_TOOL_CALL_AUTO,
        CHECK_TOOL_CALL_FORCED,
        CHECK_USAGE,
        CHECK_IDENTITY,
        CHECK_EFFORT,
    ):
        assert by_check[name].outcome == OUTCOME_NOT_RUN


def test_capability_assertion_refuses_when_no_tool_call_arrives() -> None:
    """A text answer to the gating probe refuses startup — and the
    diagnostic forced probe still ran first, so both results are recorded."""
    model = FakeChatModel([_ai_message(tool_calls=[]), _ai_message(tool_calls=[])])

    with pytest.raises(
        ProviderCapabilityRefused, match="did not call the 'capability_probe' tool"
    ) as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    # Exactly one gating probe call; the diagnostic forced probe ran beside it.
    assert model.calls == 2
    assert model.tool_choices == [None, "capability_probe"]
    by_check = _check_by_name(_report_of(excinfo.value))
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_REFUSED
    assert by_check[CHECK_TOOL_CALL_FORCED].outcome == OUTCOME_TEXT_ANSWER
    assert by_check[CHECK_TOOL_CALL_FORCED].gating is False
    for name in (CHECK_USAGE, CHECK_IDENTITY, CHECK_EFFORT):
        assert by_check[name].outcome == OUTCOME_NOT_RUN


def test_capability_assertion_refuses_a_call_to_another_tool() -> None:
    """Only a call to the probe tool passes the gating leg: a call to any
    other tool refuses the pin — still single-shot (#474)."""
    other: dict[str, object] = {"name": "other_tool", "args": {}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[other], reported_effort="medium"),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="instead of the probe tool"):
        assert_provider_capability(PIN, model, PRICE_TABLE)

    # Exactly one gating probe call; the diagnostic forced probe ran beside it.
    assert model.calls == 2
    assert model.tool_choices == [None, "capability_probe"]


def test_capability_assertion_refuses_probe_arguments_that_do_not_match() -> None:
    """A probe-tool call whose arguments do not match the tool schema
    refuses the pin: the runtime could not call it either — but only after
    every bounded try returns mismatched arguments (#645)."""
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"wrong": "paris"}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[bad_call], reported_effort="medium"),
            _ai_message(tool_calls=[bad_call], reported_effort="medium"),
            _ai_message(tool_calls=[bad_call], reported_effort="medium"),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="arguments did not match") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    # Three gating tries, then the diagnostic forced probe ran once.
    assert model.calls == 4
    assert model.tool_choices == [None, None, None, "capability_probe"]
    by_check = _check_by_name(_report_of(excinfo.value))
    auto = by_check[CHECK_TOOL_CALL_AUTO]
    assert auto.outcome == OUTCOME_REFUSED
    assert "3 of 3 tries" in auto.evidence
    assert '{"wrong": "paris"}' in auto.evidence
    assert '{"wrong": "paris"}' in str(excinfo.value)


def test_capability_assertion_retries_mismatched_arguments_then_passes() -> None:
    """A capable pin refused by a single bad sample gets another try: the
    first auto response calls the probe tool with mismatched arguments and
    the second is valid, so the assertion passes (#645)."""
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"}
    passing = _ai_message(tool_calls=[_PROBE_CALL], reported_effort="medium")
    model = FakeChatModel(
        [
            # The failed try reports another effort and zero usage on purpose:
            # usage and effort must be read from the passing try, not summed
            # or mixed across tries.
            _ai_message(tool_calls=[bad_call], reported_effort="high", total_tokens=0),
            passing,
            _ai_message(tool_calls=[]),
        ]
    )

    result = assert_provider_capability(PIN, model, PRICE_TABLE, max_tokens=32000)

    assert result.response is passing
    # Exactly 2 auto calls; the diagnostic forced probe ran once.
    assert model.calls == 3
    assert model.tool_choices == [None, None, "capability_probe"]
    # Every try carries the pinned output cap.
    assert model.call_kwargs == [{"max_tokens": 32000}] * 3
    by_check = _check_by_name(result.report)
    auto = by_check[CHECK_TOOL_CALL_AUTO]
    assert auto.outcome == OUTCOME_PASSED
    assert "try 2 of 3" in auto.evidence
    assert '{"location": "Paris"}' in auto.evidence
    assert by_check[CHECK_USAGE].outcome == OUTCOME_PASSED
    effort = by_check[CHECK_EFFORT]
    assert effort.outcome == OUTCOME_PASSED
    assert effort.via == VIA_REPORTED
    assert (effort.reported, effort.pinned) == ("medium", "medium")


def test_capability_passes_on_the_third_try_after_two_mismatches() -> None:
    """Two mismatched tries followed by a valid call still pass on try 3,
    and the evidence names both earlier tries' arguments."""
    bad_first: dict[str, object] = {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"}
    bad_second: dict[str, object] = {"name": "capability_probe", "args": {"town": "Paris"}, "id": "2", "type": "tool_call"}
    passing = _ai_message(tool_calls=[_PROBE_CALL], reported_effort="medium")
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[bad_first]),
            _ai_message(tool_calls=[bad_second]),
            passing,
            _ai_message(tool_calls=[]),
        ]
    )

    result = assert_provider_capability(PIN, model, PRICE_TABLE)

    assert result.response is passing
    assert model.calls == 4
    assert model.tool_choices == [None, None, None, "capability_probe"]
    auto = _check_by_name(result.report)[CHECK_TOOL_CALL_AUTO]
    assert auto.outcome == OUTCOME_PASSED
    assert "try 3 of 3" in auto.evidence
    assert '{"location": "Paris"}' in auto.evidence
    assert '{"town": "Paris"}' in auto.evidence


def test_capability_refuses_when_every_try_mismatches_with_distinct_arguments() -> None:
    """The refusal records each try's received arguments."""
    calls: list[dict[str, object]] = [
        {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"},
        {"name": "capability_probe", "args": {"location": "Paris"}, "id": "2", "type": "tool_call"},
        {"name": "capability_probe", "args": {"town": "Paris"}, "id": "3", "type": "tool_call"},
    ]
    outcomes: list[BaseMessage | Exception] = [_ai_message(tool_calls=[call]) for call in calls]
    outcomes.append(_ai_message(tool_calls=[]))
    model = FakeChatModel(outcomes)

    with pytest.raises(ProviderCapabilityRefused, match="arguments did not match") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    assert model.calls == 4
    by_check = _check_by_name(_report_of(excinfo.value))
    auto = by_check[CHECK_TOOL_CALL_AUTO]
    assert auto.outcome == OUTCOME_REFUSED
    assert "on 3 of 3 tries" in auto.evidence
    message = str(excinfo.value)
    for received in ('{"location": "Paris"}', '{"town": "Paris"}'):
        assert received in auto.evidence
        assert received in message


def test_capability_refuses_a_provider_error_after_a_mismatched_try() -> None:
    """A provider error on try 2 refuses immediately along the error path,
    and the evidence still lists the first try's mismatched arguments."""
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[bad_call]),
            ModelInvalidRequestError("bad request, not retryable"),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="refused the capability probe") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    # Two auto tries, then the diagnostic forced probe ran once.
    assert model.calls == 3
    assert model.tool_choices == [None, None, "capability_probe"]
    auto = _check_by_name(_report_of(excinfo.value))[CHECK_TOOL_CALL_AUTO]
    assert auto.outcome == OUTCOME_REFUSED
    assert '{"location": "Paris"}' in auto.evidence
    assert "bad request" in auto.evidence


def _gateway_ai_message(
    *,
    tool_calls: list[dict[str, object]] | None = None,
    headers: dict[str, str] | None = None,
    response_model: str = "muse-spark-1.3-contributor",
) -> AIMessage:
    """One gateway probe response carrying the given identity headers."""
    return AIMessage(
        content="",
        tool_calls=tool_calls or [],
        usage_metadata={"input_tokens": 8, "output_tokens": 4, "total_tokens": 12},
        response_metadata={"model": response_model, "headers": dict(headers or {})},
    )


def _gateway_price_table(pin: PinnedModel) -> dict[str, TokenPrices]:
    return {pin.key: TokenPrices(input=1.0, output=1.0, cache_read=1.0, cache_write=1.0)}


def test_capability_refuses_gateway_identity_violation_on_a_failed_try() -> None:
    """Gateway identity is checked on every try, including a failed one: a
    foreign model group on a mismatched-arguments response refuses startup
    immediately, with no further tries (#645)."""
    pin = _gateway_pin()
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _gateway_ai_message(
                tool_calls=[bad_call],
                headers={
                    "x-litellm-model-group": "someone-else",
                    "x-litellm-attempted-fallbacks": "0",
                    "x-litellm-attempted-retries": "0",
                },
            ),
            _gateway_ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="model group") as excinfo:
        assert_provider_capability(pin, model, _gateway_price_table(pin))

    # One auto try, then the diagnostic forced probe ran once.
    assert model.calls == 2
    by_check = _check_by_name(_report_of(excinfo.value))
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_REFUSED
    assert by_check[CHECK_IDENTITY].outcome == OUTCOME_REFUSED
    assert "someone-else" in by_check[CHECK_IDENTITY].evidence


def test_capability_refuses_identity_violation_on_a_wrong_tool_try() -> None:
    """Identity gates even a single-shot try: a call to another tool that
    also carries a foreign model group refuses in the identity entry,
    with exactly one auto call."""
    pin = _gateway_pin()
    other: dict[str, object] = {"name": "other_tool", "args": {}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _gateway_ai_message(
                tool_calls=[other],
                headers={
                    "x-litellm-model-group": "someone-else",
                    "x-litellm-attempted-fallbacks": "0",
                    "x-litellm-attempted-retries": "0",
                },
            ),
            _gateway_ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="model group") as excinfo:
        assert_provider_capability(pin, model, _gateway_price_table(pin))

    assert model.calls == 2
    by_check = _check_by_name(_report_of(excinfo.value))
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_REFUSED
    assert "other_tool" in by_check[CHECK_TOOL_CALL_AUTO].evidence
    assert by_check[CHECK_IDENTITY].outcome == OUTCOME_REFUSED


def test_capability_refuses_direct_pin_identity_violation_on_a_failed_try() -> None:
    """A direct pin's failed try reporting another model refuses in the
    identity entry, without using up the remaining tries."""
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[bad_call], response_model="someone-else"),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="resolved to") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    assert model.calls == 2
    by_check = _check_by_name(_report_of(excinfo.value))
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_REFUSED
    assert by_check[CHECK_IDENTITY].outcome == OUTCOME_REFUSED


def test_capability_refuses_gateway_error_identity_violation_on_a_retry() -> None:
    """The same identity gate holds where the violation arrives as an error
    on a retry: try 1 mismatches, try 2 carries retry evidence."""
    import types

    pin = _gateway_pin()
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"location": "Paris"}, "id": "1", "type": "tool_call"}
    error = ModelInvalidRequestError("bad request, not retryable")
    error.response = types.SimpleNamespace(  # type: ignore[attr-defined]
        headers={"x-litellm-attempted-retries": "1"}
    )
    model = FakeChatModel(
        [
            _gateway_ai_message(
                tool_calls=[bad_call],
                headers={
                    "x-litellm-model-group": pin.model,
                    "x-litellm-attempted-fallbacks": "0",
                    "x-litellm-attempted-retries": "0",
                },
            ),
            error,
            _gateway_ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="retry or fallback evidence") as excinfo:
        assert_provider_capability(pin, model, _gateway_price_table(pin))

    # Two auto tries, then the diagnostic forced probe ran once.
    assert model.calls == 3
    by_check = _check_by_name(_report_of(excinfo.value))
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_REFUSED
    assert '{"location": "Paris"}' in by_check[CHECK_TOOL_CALL_AUTO].evidence
    assert by_check[CHECK_IDENTITY].outcome == OUTCOME_REFUSED


def test_capability_truncates_long_arguments_in_the_evidence() -> None:
    """A 500-char argument string is truncated per try, and the refused
    entry still respects the report evidence cap."""
    from coding_agent.provider.capability import REPORT_EVIDENCE_CAP

    long_city = "x" * 500
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"town": long_city}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[bad_call]),
            _ai_message(tool_calls=[bad_call]),
            _ai_message(tool_calls=[bad_call]),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="arguments did not match") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    auto = _check_by_name(_report_of(excinfo.value))[CHECK_TOOL_CALL_AUTO]
    assert long_city not in auto.evidence
    assert len(auto.evidence) <= REPORT_EVIDENCE_CAP


def test_capability_redacts_a_secret_in_the_received_arguments() -> None:
    """A secret the model sends back in the probe arguments is redacted
    through the existing secret registry before it reaches stored output."""
    secret = "sk-ant-secret-value-in-args"
    bad_call: dict[str, object] = {"name": "capability_probe", "args": {"town": secret}, "id": "1", "type": "tool_call"}
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[bad_call]),
            _ai_message(tool_calls=[bad_call]),
            _ai_message(tool_calls=[bad_call]),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="arguments did not match") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    assert excinfo.value.report is not None
    redacted = redact_report(excinfo.value.report.to_dict(), secret)
    redacted_by_check = {entry["check"]: entry for entry in redacted["checks"]}
    assert secret not in redacted_by_check[CHECK_TOOL_CALL_AUTO]["evidence"]
    assert secret not in str(redacted)


def test_forced_probe_refusal_is_a_recorded_diagnostic() -> None:
    """A Meta model behind the gateway refuses any forced ``tool_choice``
    with a 400 — the pin still passes; the refusal is recorded evidence."""
    auto = _ai_message(tool_calls=[_PROBE_CALL], reported_effort="medium")
    model = FakeChatModel(
        [auto, ModelInvalidRequestError("only `auto` is supported for `tool_choice`")]
    )

    result = assert_provider_capability(PIN, model, PRICE_TABLE)

    forced = _check_by_name(result.report)[CHECK_TOOL_CALL_FORCED]
    assert forced.outcome == OUTCOME_REFUSED
    assert forced.gating is False
    assert "tool_choice" in forced.evidence


def test_forced_probe_call_is_recorded_as_passed() -> None:
    """Where the provider honours the forced choice, the diagnostic records
    a pass — still without gating startup."""
    auto = _ai_message(tool_calls=[_PROBE_CALL], reported_effort="medium")
    model = FakeChatModel([auto, _ai_message(tool_calls=[_PROBE_CALL])])

    result = assert_provider_capability(PIN, model, PRICE_TABLE)

    forced = _check_by_name(result.report)[CHECK_TOOL_CALL_FORCED]
    assert forced.outcome == OUTCOME_PASSED
    assert forced.gating is False


def test_reported_effort_mismatch_refuses_startup() -> None:
    """The response's own effort evidence must equal the pin exactly: the
    provider ran at another effort, so the effort setting did not reach it
    as pinned — and no invalid-effort probe runs."""
    model = FakeChatModel(
        [
            _ai_message(tool_calls=[_PROBE_CALL], reported_effort="high"),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="reported effort 'high'") as excinfo:
        assert_provider_capability(PIN, model, PRICE_TABLE)

    assert model.calls == 2
    message = str(excinfo.value)
    assert "'high'" in message and "'medium'" in message
    effort = _check_by_name(_report_of(excinfo.value))[CHECK_EFFORT]
    assert effort.outcome == OUTCOME_REFUSED
    assert effort.via == VIA_REPORTED
    assert (effort.reported, effort.pinned) == ("high", "medium")


def test_capability_assertion_refuses_on_zero_usage() -> None:
    model = FakeChatModel(
        [
            _ai_message(
                tool_calls=[_PROBE_CALL], reported_effort="medium", total_tokens=0
            ),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="zero usage"):
        assert_provider_capability(PIN, model, PRICE_TABLE)


def test_capability_assertion_refuses_a_direct_pin_reporting_another_model() -> None:
    """The non-zero usage and direct-pin identity checks apply to the
    gating probe response: a direct pin reporting another model refuses."""
    model = FakeChatModel(
        [
            _ai_message(
                tool_calls=[_PROBE_CALL],
                reported_effort="medium",
                response_model="someone-else",
            ),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="resolved to"):
        assert_provider_capability(PIN, model, PRICE_TABLE)


def test_capability_assertion_wraps_a_provider_refusal_cleanly() -> None:
    model = FakeChatModel(
        [
            ModelInvalidRequestError("effort value not supported"),
            _ai_message(tool_calls=[]),
        ]
    )

    with pytest.raises(ProviderCapabilityRefused, match="refused the capability probe"):
        assert_provider_capability(PIN, model, PRICE_TABLE)


def test_capability_assertion_wraps_a_bind_tools_failure_cleanly() -> None:
    """A model/endpoint pair that cannot even bind a tool must refuse
    cleanly too, not propagate a raw exception (issue #31: "never a stack
    trace")."""
    model = FakeChatModel([], bind_tools_error=ModelInvalidRequestError("tools not supported here"))

    with pytest.raises(ProviderCapabilityRefused, match="refused the capability probe"):
        assert_provider_capability(PIN, model, PRICE_TABLE)


def test_capability_report_round_trips_through_json() -> None:
    """The report ``agentctl status`` serves survives a store round trip."""
    model = FakeChatModel(
        [_ai_message(tool_calls=[_PROBE_CALL], reported_effort="medium"), _ai_message(tool_calls=[])]
    )

    result = assert_provider_capability(PIN, model, PRICE_TABLE)

    rebuilt = ProviderCapabilityReport.from_dict(result.report.to_dict())
    assert rebuilt == result.report


def test_redact_report_redacts_secrets_and_caps_evidence() -> None:
    """Report evidence is redacted through the secret registry and capped,
    so a secret in a provider error never reaches ``agentctl`` output."""
    long_evidence = "refused: topsekret-value " + ("x" * 500)
    record = {
        "pin_key": PIN.key,
        "ran_at": "2026-11-18T00:00:00Z",
        "checks": [
            {
                "check": CHECK_TOOL_CALL_FORCED,
                "gating": False,
                "outcome": OUTCOME_REFUSED,
                "evidence": long_evidence,
            }
        ],
    }

    redacted = redact_report(record, "topsekret-value")

    evidence = redacted["checks"][0]["evidence"]
    assert "topsekret-value" not in evidence
    assert len(evidence) <= 300


def test_only_the_diagnostic_probe_passes_a_forced_tool_choice() -> None:
    """No call site in ``src/`` passes a concrete ``tool_choice`` except
    the diagnostic forced probe: every work node binds unforced (``auto``)."""
    import pathlib
    import re

    literal = re.compile(r"tool_choice\s*=\s*[\"']")
    hits = [
        str(path)
        for path in pathlib.Path("src").rglob("*.py")
        if literal.search(path.read_text(encoding="utf-8"))
    ]
    assert hits == []


# --- invoke_with_retry (L1-5, unit-level: 529/503 cannot be summoned for real) ---


def test_invoke_with_retry_retries_a_transient_overload_and_returns_it_verbatim() -> None:
    response = _ai_message()
    model = FakeChatModel([ModelAPIError("synthetic 529 overload"), ModelAPIError("synthetic 529 overload"), response])

    result = invoke_with_retry(model, "hi")

    assert result is response
    assert model.calls == 3


def test_invoke_with_retry_never_swaps_to_a_different_model() -> None:
    """No fallback wiring exists anywhere in this adapter: the retry only
    ever calls the one `model` object it was given (structural evidence
    for "no cross-model fallback")."""
    response = _ai_message()
    model = FakeChatModel([ModelAPIError("synthetic overload"), response])

    invoke_with_retry(model, "hi")

    assert model.calls == 2  # both attempts landed on the same `model` instance


def test_invoke_with_retry_does_not_retry_a_non_retryable_error() -> None:
    model = FakeChatModel([ModelInvalidRequestError("bad request"), _ai_message()])

    with pytest.raises(ModelInvalidRequestError):
        invoke_with_retry(model, "hi")

    assert model.calls == 1


def test_invoke_with_retry_exhausts_attempts_and_raises_the_last_error() -> None:
    model = FakeChatModel([ModelAPIError("1"), ModelAPIError("2"), ModelAPIError("3")])

    with pytest.raises(ModelAPIError):
        invoke_with_retry(model, "hi", max_attempts=3)

    assert model.calls == 3


# --- Real-provider smoke tests (issue #31: confirmed for real by whoever picks this up) ---


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY is not set")
def test_provider_capability_assertion_against_real_anthropic() -> None:
    """Direct-provider L1: the probe binds the forced choice and sends the
    contrary prompt — only a call to the probe tool passes."""
    pin = PinnedModel(
        provider="anthropic",
        model="claude-sonnet-5",
        endpoint="messages",
        effort="medium",
        output_cap_tokens=32000,
        context_threshold_tokens=80000,
        context_window_tokens=1000000,
    )
    model = build_chat_model(pin)
    price_table = {
        pin.key: TokenPrices(input=1.0, output=1.0, cache_read=1.0, cache_write=1.0)
    }
    result = assert_provider_capability(pin, model, price_table)
    assert {check.check: check for check in result.report.checks}[CHECK_EFFORT].outcome == OUTCOME_PASSED
    assert result.response.tool_calls
    assert result.response.tool_calls[0]["name"] == "capability_probe"
    assert result.response.usage_metadata is not None
    assert result.response.usage_metadata["total_tokens"] > 0


@pytest.mark.skipif(not os.environ.get("OPENAI_API_KEY"), reason="OPENAI_API_KEY is not set")
def test_provider_capability_assertion_against_real_openai() -> None:
    """Direct-provider L1: the probe binds the forced choice and sends the
    contrary prompt — only a call to the probe tool passes."""
    pin = PinnedModel(
        provider="openai",
        model="gpt-5.6-luna",
        endpoint="responses",
        effort="medium",
        output_cap_tokens=32000,
        context_threshold_tokens=100000,
        context_window_tokens=1050000,
    )
    model = build_chat_model(pin)
    price_table = {
        pin.key: TokenPrices(input=1.0, output=1.0, cache_read=1.0, cache_write=1.0)
    }
    result = assert_provider_capability(pin, model, price_table)
    assert {check.check: check for check in result.report.checks}[CHECK_EFFORT].outcome == OUTCOME_PASSED
    assert result.response.tool_calls
    assert result.response.tool_calls[0]["name"] == "capability_probe"
    assert result.response.usage_metadata is not None
    assert result.response.usage_metadata["total_tokens"] > 0
