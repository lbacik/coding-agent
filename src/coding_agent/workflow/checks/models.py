"""Model and worker validation: the file-level blocks (phase 1).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from coding_agent.provider.pinned_model import (
    DEFAULT_MAX_ROUNDS,
)
from coding_agent.workflow._fields import (
    described_map,
    descriptors,
)
from coding_agent.workflow.checks.core import (
    GATEWAY_FIELDS,
    GATEWAY_REQUIRED,
    MODEL_FIELDS,
    MODEL_REQUIRED_COMMON,
    PRICES_FIELDS,
    WORKER_FIELDS,
    Problems,
    check_env_name,
    check_id,
    check_keys,
    check_leaf,
    check_leaves,
    check_value,
    gateway_code_owned,
    mapping_at,
    nonempty_str_at,
)
from coding_agent.workflow.schema import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_SHUTDOWN_GRACE_SECONDS,
    DEFAULT_TRUSTED_COMMENT_MAX_CHARS,
    DEFAULT_TRUSTED_COMMENTS_MAX_CHARS,
    EFFORTS,
    ModelDecl,
    ModelPrices,
    WorkerSettings,
)


def validate_models(
    problems: Problems, data: Mapping[str, Any]
) -> dict[str, ModelDecl] | None:
    raw = data.get("models")
    mapping = mapping_at(raw, "models", problems, "'models'")
    if mapping is None:
        return None
    if not mapping:
        problems.add("models", "'models' must declare at least one model")
        return None
    parsed: dict[str, ModelDecl] = {}
    for model_id in mapping:
        model_path = f"models.{model_id}"
        if check_id(model_id, model_path, problems, "model") is None:
            continue
        entry = check_keys(
            problems, model_path, mapping[model_id], MODEL_FIELDS, MODEL_REQUIRED_COMMON
        )
        if entry is None:
            continue
        has_provider = "provider" in entry
        has_gateway = "gateway" in entry
        if has_provider == has_gateway:
            problems.add(
                model_path,
                "exactly one of 'provider' or 'gateway' is required",
            )
            continue
        descs = described_map(ModelDecl)
        # `provider`, `model`, `endpoint` and `effort` are `custom` leaves:
        # their non-empty checks stay hand-written here (in today's positions),
        # with the effort-membership refusal below. Only the generic leaves go
        # through the descriptor pass.
        model = nonempty_str_at(
            entry.get("model"), f"{model_path}.model", problems, "'model'"
        )
        endpoint = nonempty_str_at(
            entry.get("endpoint"), f"{model_path}.endpoint", problems, "'endpoint'"
        )
        effort = nonempty_str_at(
            entry.get("effort"), f"{model_path}.effort", problems, "'effort'"
        )
        api_key_env = check_leaf(problems, entry, model_path, descs["api-key-env"])
        prices_raw = entry.get("prices-usd-per-mtok")
        prices_mapping = check_keys(
            problems,
            f"{model_path}.prices-usd-per-mtok",
            prices_raw,
            PRICES_FIELDS,
            PRICES_FIELDS,
        )
        prices: dict[str, float] | None = None
        if prices_mapping is not None:
            prices = check_leaves(
                problems,
                prices_mapping,
                f"{model_path}.prices-usd-per-mtok",
                descriptors(ModelPrices),
                stop_on_first=True,
            )
        if effort is not None and effort not in EFFORTS:
            problems.add(
                f"{model_path}.effort",
                f"unknown effort {effort!r}: must be 'low', 'medium' or 'high'",
            )
            effort = None
        api_key_env = check_env_name(
            problems, f"{model_path}.api-key-env", api_key_env
        )
        provider: str | None = None
        gateway_kind: str | None = None
        gateway_url: str | None = None
        gateway_url_env: str | None = None
        if has_gateway:
            gateway = validate_gateway(
                problems, model_path, entry.get("gateway")
            )
            if gateway is None:
                continue
            gateway_kind, gateway_url, gateway_url_env = gateway
        else:
            provider = nonempty_str_at(
                entry.get("provider"), f"{model_path}.provider", problems, "'provider'"
            )
        # Required on every pin, direct or gateway: a missing key fails
        # exactly like a bad value, so `check_value` — never the
        # skip-if-missing `check_leaf` — runs here.
        output_cap = check_value(
            problems,
            f"{model_path}.output-cap-tokens",
            entry.get("output-cap-tokens"),
            descs["output-cap-tokens"],
        )
        threshold = check_value(
            problems,
            f"{model_path}.context-threshold-tokens",
            entry.get("context-threshold-tokens"),
            descs["context-threshold-tokens"],
        )
        window = check_value(
            problems,
            f"{model_path}.context-window-tokens",
            entry.get("context-window-tokens"),
            descs["context-window-tokens"],
        )
        if threshold is not None:
            _, _, safety, overhead, _ = gateway_code_owned()
            if threshold <= safety + overhead:
                problems.add(
                    f"{model_path}.context-threshold-tokens",
                    f"'context-threshold-tokens' ({threshold}) must exceed "
                    f"the code-owned safety margin ({safety}) plus request "
                    f"overhead ({overhead})",
                )
                threshold = None
        if (
            output_cap is not None
            and threshold is not None
            and window is not None
            and threshold + output_cap > window
        ):
            problems.add(
                f"{model_path}.context-threshold-tokens",
                f"'context-threshold-tokens' ({threshold}) plus "
                f"'output-cap-tokens' ({output_cap}) must not exceed "
                f"'context-window-tokens' ({window})",
            )
            threshold = None
        # The pin's round bound: optional, defaulting to the code-owned
        # default. A present-but-invalid value records its fault above and
        # falls back, exactly like an invalid `max-parallel-subagents`.
        max_rounds_raw = check_leaf(problems, entry, model_path, descs["max-rounds"])
        max_rounds = (
            max_rounds_raw
            if type(max_rounds_raw) is int
            else DEFAULT_MAX_ROUNDS
        )
        if (
            model is None
            or endpoint is None
            or effort is None
            or api_key_env is None
            or prices is None
        ):
            continue
        if has_gateway:
            if gateway_kind is None or (gateway_url is None and gateway_url_env is None):
                continue
            if output_cap is None or threshold is None or window is None:
                continue
            parsed[str(model_id)] = ModelDecl(
                id=str(model_id),
                provider=None,
                model=model,
                endpoint=endpoint,
                effort=effort,
                api_key_env=api_key_env,
                prices=ModelPrices(
                    input=prices["input"],
                    output=prices["output"],
                    cache_read=prices["cache-read"],
                    cache_write=prices["cache-write"],
                ),
                gateway_kind=gateway_kind,
                gateway_url=gateway_url,
                gateway_url_env=gateway_url_env,
                output_cap_tokens=output_cap,
                context_threshold_tokens=threshold,
                context_window_tokens=window,
                max_rounds=max_rounds,
            )
        else:
            if provider is None:
                continue
            if output_cap is None or threshold is None or window is None:
                continue
            parsed[str(model_id)] = ModelDecl(
                id=str(model_id),
                provider=provider,
                model=model,
                endpoint=endpoint,
                effort=effort,
                api_key_env=api_key_env,
                prices=ModelPrices(
                    input=prices["input"],
                    output=prices["output"],
                    cache_read=prices["cache-read"],
                    cache_write=prices["cache-write"],
                ),
                gateway_kind=None,
                gateway_url=None,
                gateway_url_env=None,
                output_cap_tokens=output_cap,
                context_threshold_tokens=threshold,
                context_window_tokens=window,
                max_rounds=max_rounds,
            )
    return parsed

def validate_gateway(
    problems: Problems, model_path: str, raw: Any
) -> tuple[str, str | None, str | None] | None:
    """Validate a gateway pin's ``gateway`` block (§2.1).

    Returns the (kind, canonical URL, URL-env name) triple, with exactly one
    of the URL or the URL-env name set; ``None`` when unusable. A literal
    URL is canonicalised (lowercase scheme and host, no trailing ``/``), so
    two spellings of one gateway URL produce the same record. A ``url-env``
    value is only a name — the variable is never read here, so offline
    commands pass with it unset. A value-shaped name is refused like any
    other secret-shaped name.
    """
    gateway_path = f"{model_path}.gateway"
    mapping = check_keys(problems, gateway_path, raw, GATEWAY_FIELDS, GATEWAY_REQUIRED)
    if mapping is None:
        return None
    kinds, _, _, _, canonicalise = gateway_code_owned()
    gateway_descs = described_map(ModelDecl)
    # `kind` and `url` are `custom` leaves: their checks stay hand-written
    # here (in today's positions). Only the generic `url-env` leaf goes
    # through the descriptor pass.
    kind = nonempty_str_at(
        mapping.get("kind"), f"{gateway_path}.kind", problems, "'gateway.kind'"
    )
    if kind is not None and kind not in kinds:
        problems.add(
            f"{gateway_path}.kind",
            f"unknown gateway kind {kind!r}: must be one of "
            f"{', '.join(sorted(kinds))}",
        )
        kind = None
    has_url = "url" in mapping
    has_url_env = "url-env" in mapping
    if has_url == has_url_env:
        problems.add(
            gateway_path,
            "exactly one of 'url' or 'url-env' is required",
        )
        return None
    url: str | None = None
    url_env: str | None = None
    if has_url:
        url_raw = mapping.get("url")
        if not isinstance(url_raw, str) or not url_raw:
            problems.add(
                f"{gateway_path}.url", "'gateway.url' must be a non-empty string"
            )
        else:
            try:
                url = canonicalise(url_raw)
            except ValueError as exc:
                problems.add(f"{gateway_path}.url", str(exc))
    else:
        url_env_raw = check_leaf(
            problems, mapping, gateway_path, gateway_descs["gateway.url-env"]
        )
        url_env = check_env_name(
            problems, f"{gateway_path}.url-env", url_env_raw
        )
    if kind is None or (url is None and url_env is None):
        return None
    return kind, url, url_env

def validate_worker(problems: Problems, data: Mapping[str, Any]) -> WorkerSettings | None:
    if "worker" not in data:
        return WorkerSettings()
    raw = data.get("worker")
    mapping = check_keys(problems, "worker", raw, WORKER_FIELDS, frozenset())
    if mapping is None:
        return None
    checked = check_leaves(
        problems, mapping, "worker", descriptors(WorkerSettings), stop_on_first=True
    )
    if checked is None:
        return None
    settings = WorkerSettings(
        poll_interval_seconds=checked.get(
            "poll-interval-seconds", DEFAULT_POLL_INTERVAL_SECONDS
        ),
        shutdown_grace_seconds=checked.get(
            "shutdown-grace-seconds", DEFAULT_SHUTDOWN_GRACE_SECONDS
        ),
        command_timeout_seconds=checked.get(
            "command-timeout-seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS
        ),
        trusted_comment_max_chars=checked.get(
            "trusted-comment-max-chars", DEFAULT_TRUSTED_COMMENT_MAX_CHARS
        ),
        trusted_comments_max_chars=checked.get(
            "trusted-comments-max-chars", DEFAULT_TRUSTED_COMMENTS_MAX_CHARS
        ),
    )
    if settings.trusted_comment_max_chars > settings.trusted_comments_max_chars:
        problems.add(
            "worker.trusted-comment-max-chars",
            "'trusted-comment-max-chars' must not exceed "
            f"'trusted-comments-max-chars' ({settings.trusted_comments_max_chars}), "
            f"got {settings.trusted_comment_max_chars}",
        )
        return None
    return settings

def check_model_table(
    problems: Problems,
    models: Mapping[str, ModelDecl],
    endpoints: Mapping[str, frozenset[str]],
) -> None:
    """Refuse an unknown provider or a wrong endpoint on a direct pin (§2.1).

    A direct pin's ``model`` is free-form — like a gateway pin's — and is
    never checked against a table. Gateway pins only prove their endpoint
    admissible for their gateway kind. The code-owned tables never hold
    gateway keys.
    """
    _, gateway_endpoints, _, _, _ = gateway_code_owned()
    for model_id in sorted(models):
        entry = models[model_id]
        if entry.gateway_kind is not None:
            kind = str(entry.gateway_kind)
            endpoint = str(entry.endpoint)
            admissible = gateway_endpoints.get(kind)
            if admissible is not None and endpoint != admissible:
                problems.add(
                    f"models.{model_id}.endpoint",
                    f"unknown endpoint {endpoint!r} for gateway kind {kind!r}: "
                    f"must be {admissible!r}",
                )
            continue
        provider = str(entry.provider)
        endpoint = str(entry.endpoint)
        if provider not in endpoints:
            problems.add(
                f"models.{model_id}.provider",
                f"unknown provider {provider!r} "
                f"(one of {', '.join(sorted(endpoints))})",
            )
        elif endpoint not in endpoints.get(provider, frozenset()):
            admissible = ", ".join(sorted(endpoints.get(provider, frozenset())))
            problems.add(
                f"models.{model_id}.endpoint",
                f"unknown endpoint {endpoint!r} for provider {provider!r}: "
                f"must be {admissible!r}",
            )
