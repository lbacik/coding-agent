"""Static validation for the optional file-level `tracing` section.

Contract: ADR 0047 and ADR 0048. The section is refused -- every fault
naming its YAML path -- when `kind` or `content` is unknown, when a key
is given inline (`api-key` instead of the `api-key-env` name), or when
both or neither of `url` and `url-env` is present. `content` defaults
to `metadata`; `none` is the original spelling of that content-free
mode, and `redacted` (ADR 0048) exports Attempt content after the
redaction registry has been applied to the whole record. The literal
`url` passes the same canonicalisation the startup resolver applies; a
`url-env` value is only a name here -- the variable is read at `run`
startup, never by validation.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from coding_agent.workflow._fields import section_keys, section_required
from coding_agent.workflow.checks.core import (
    Problems,
    check_env_name,
    check_keys,
    mapping_at,
    nonempty_str_at,
)
from coding_agent.workflow.schema import (
    TRACING_CONTENTS,
    TRACING_KINDS,
    TracingSettings,
)

TRACING_FIELDS = section_keys(TracingSettings)
"""Allowed `tracing` keys, derived from its field descriptors."""

TRACING_REQUIRED = section_required(TracingSettings)
"""Required `tracing` keys, derived from its field descriptors."""


def validate_tracing(
    problems: Problems, data: Mapping[str, Any]
) -> TracingSettings | None:
    """Validate the optional `tracing` section into its typed form."""
    if "tracing" not in data:
        return None
    raw = data.get("tracing")
    mapping = mapping_at(raw, "tracing", problems, "'tracing'")
    if mapping is None:
        return None
    if "api-key" in mapping:
        problems.add(
            "tracing.api-key",
            "an inline tracing key is refused: name the environment "
            "variable holding it with 'api-key-env' instead",
        )
    checked_mapping = check_keys(
        problems, "tracing", mapping, TRACING_FIELDS, TRACING_REQUIRED
    )
    if checked_mapping is None:
        return None
    def _leaf(key: str) -> str | None:
        return nonempty_str_at(mapping.get(key), f"tracing.{key}", problems, f"'tracing.{key}'")

    kind: str | None = _leaf("kind")
    if kind is not None and kind not in TRACING_KINDS:
        problems.add(
            "tracing.kind",
            f"unknown tracing kind {kind!r}: must be one of "
            f"{', '.join(repr(k) for k in sorted(TRACING_KINDS))}",
        )
        kind = None

    content: str | None = _leaf("content") if "content" in mapping else "metadata"
    if content is not None and content not in TRACING_CONTENTS:
        problems.add(
            "tracing.content",
            f"unknown tracing content {content!r}: must be one of "
            f"{', '.join(repr(c) for c in sorted(TRACING_CONTENTS))}",
        )
        content = None

    api_key_env = check_env_name(
        problems, "tracing.api-key-env", _leaf("api-key-env")
    )

    project: str | None = (
        _leaf("project") if "project" in mapping else "coding-agent"
    )

    has_url = "url" in mapping
    has_url_env = "url-env" in mapping
    url: str | None = None
    url_env: str | None = None
    if has_url == has_url_env:
        problems.add(
            "tracing",
            "exactly one of 'url' or 'url-env' is required",
        )
        return None
    if has_url:
        raw_url = mapping.get("url")
        if not isinstance(raw_url, str) or not raw_url:
            problems.add("tracing.url", "'tracing.url' must be a non-empty string")
        else:
            from coding_agent.provider.tracing import canonical_tracing_url

            try:
                url = canonical_tracing_url(raw_url)
            except ValueError as exc:
                problems.add("tracing.url", str(exc))
    else:
        url_env = check_env_name(
            problems, "tracing.url-env", _leaf("url-env")
        )

    if kind is None or content is None or api_key_env is None or project is None:
        return None
    if url is None and url_env is None:
        return None
    return TracingSettings(
        kind=kind,
        content=content,
        api_key_env=api_key_env,
        url=url,
        url_env=url_env,
        project=project,
    )
