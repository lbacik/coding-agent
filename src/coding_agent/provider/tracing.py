"""LangSmith tracing is off unless the Workflow Configuration opts in.

``langsmith`` is installed transitively through LangChain. When
``LANGSMITH_TRACING`` / ``LANGCHAIN_TRACING_V2`` and an API key are present
in the environment, LangChain and LangGraph export every run -- graph
state, prompts, model responses and raw tool results, recorded inside
``tool.invoke`` before this codebase's redaction can run (issue #887).
That export bypasses the redaction registry, the one choke point every
credential must pass through (`docs/contract/mvp-runtime-contract.md`
§18), so registered secrets could leave the process in clear text.

Environment variables alone therefore never enable an export:
:func:`disable_langsmith_tracing` removes the variables that enable or
direct one and disables LangSmith's own tracing process-wide.

The one exception is a configured ``tracing`` section (ADR 0047): startup
resolves its key and address from the environment *before* the clearing
above runs, and the Worker then exports one content-free Attempt Trace
per Attempt through :class:`AttemptTraceRecorder` and
:func:`export_attempt_trace`. That exporter never re-enables LangSmith's
native callbacks -- building a model or calling a tool (both of which
call :func:`disable_langsmith_tracing`) cannot turn a configured export
off, because the resolved key and address are held by the Worker, not
read back from the environment.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
import langsmith

if TYPE_CHECKING:
    from coding_agent.runtime.redaction import Redactable
    from coding_agent.workflow.schema import TracingSettings

__all__ = [
    "ALLOWED_METADATA_KEYS",
    "ALLOWED_RUN_KEYS",
    "EXPORT_TIMEOUT_SECONDS",
    "LANGSMITH_ENV_VARS",
    "AttemptTraceRecorder",
    "ResolvedTracing",
    "TraceSpan",
    "canonical_tracing_url",
    "current_attempt_recorder",
    "disable_langsmith_tracing",
    "export_attempt_trace",
    "resolve_tracing",
    "trace_span",
]

LANGSMITH_ENV_VARS: tuple[str, ...] = (
    "LANGCHAIN_API_KEY",
    "LANGCHAIN_ENDPOINT",
    "LANGCHAIN_OTEL_ENABLED",
    "LANGCHAIN_OTEL_ONLY",
    "LANGCHAIN_PROJECT",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_MODE",
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_API_KEY",
    "LANGSMITH_ENDPOINT",
    "LANGSMITH_OTEL_ENABLED",
    "LANGSMITH_OTEL_ONLY",
    "LANGSMITH_PROJECT",
    "LANGSMITH_RUNS_ENDPOINTS",
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_MODE",
    "LANGSMITH_TRACING_V2",
)
"""The environment variables that enable or direct a LangSmith export.

Both the ``LANGSMITH_`` and ``LANGCHAIN_`` prefixes: LangSmith's
``get_env_var`` reads either. Unless the configuration names one of them
in its ``tracing`` section (resolved before any clearing), every one is
removed rather than honoured.
"""


def disable_langsmith_tracing() -> None:
    """Export nothing through LangSmith's native tracing, whatever the
    environment asks for.

    Removes :data:`LANGSMITH_ENV_VARS` from the process environment and
    disables LangSmith tracing process-wide via ``langsmith.configure``.
    Safe to call repeatedly and before any LangChain/LangGraph call. A
    configured ``tracing`` section is unaffected: its resolved key and
    address live in the Worker's startup state, not the environment.
    """
    for name in LANGSMITH_ENV_VARS:
        os.environ.pop(name, None)
    langsmith.configure(enabled=False)


# --- Resolving the configured `tracing` section -------------------------------


class TracingRefused(ValueError):
    """Startup refusal for a `tracing` section that cannot be resolved.

    The message names the configuration path and the environment variable
    involved, never a value (which may carry a credential).
    """


@dataclass(frozen=True)
class ResolvedTracing:
    """The LangSmith destination resolved once at startup (ADR 0047)."""

    api_key: str = field(repr=False)
    """The LangSmith API key value, read from `tracing.api-key-env`."""

    api_url: str
    """The canonical LangSmith API base URL (no trailing ``/``)."""


def canonical_tracing_url(raw: str) -> str:
    """Canonicalise a LangSmith address (ADR 0047).

    An ``http`` or ``https`` URL with a host, an optional port and an
    optional path. Userinfo, a query or a fragment is refused, as is any
    other scheme or a missing host. The canonical form lowercases the
    scheme and host and drops a trailing ``/``. Diagnostics name the rule
    only -- never the raw value, which may carry userinfo.
    """
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(
            "tracing address must be an http or https URL with a host and "
            "no userinfo, query or fragment"
        )
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise ValueError(
            "tracing address must be an http or https URL with a host and "
            "no userinfo, query or fragment"
        ) from None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "tracing address must be an http or https URL with a host and "
            "no userinfo, query or fragment"
        )
    host = parts.hostname.lower()
    netloc = host
    try:
        port = parts.port
    except ValueError:
        raise ValueError(
            "tracing address must be an http or https URL with a host and "
            "no userinfo, query or fragment"
        ) from None
    if port is not None:
        netloc = f"{host}:{port}"
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), netloc, path, "", ""))


def resolve_tracing(
    settings: TracingSettings, env: Mapping[str, str] | None = None
) -> ResolvedTracing:
    """Resolve one validated ``tracing`` section against the environment.

    The key variable named by ``api-key-env`` and, where configured, the
    address variable named by ``url-env`` are read here -- once per Worker
    process, at startup, before the environment is cleared. A missing or
    empty key, or a missing, empty or malformed address, raises
    :class:`TracingRefused` naming the variable or path, never the value,
    so the caller refuses startup with no Attempt opened.
    """
    source = os.environ if env is None else env
    key_env = settings.api_key_env
    if key_env not in source:
        raise TracingRefused(f"tracing.api-key-env: {key_env} is not set")
    api_key = source[key_env]
    if not api_key:
        raise TracingRefused(f"tracing.api-key-env: {key_env} is empty")
    if settings.url is not None:
        try:
            api_url = canonical_tracing_url(settings.url)
        except ValueError as exc:
            raise TracingRefused(f"tracing.url: {exc}") from None
    else:
        assert settings.url_env is not None
        url_env = settings.url_env
        if url_env not in source:
            raise TracingRefused(f"tracing.url-env: {url_env} is not set")
        raw_url = source[url_env]
        if not raw_url:
            raise TracingRefused(f"tracing.url-env: {url_env} is empty")
        try:
            api_url = canonical_tracing_url(raw_url)
        except ValueError as exc:
            raise TracingRefused(f"tracing.url-env: {url_env}: {exc}") from None
    return ResolvedTracing(api_key=api_key, api_url=api_url)


# --- The Attempt Trace recorder -----------------------------------------------

ALLOWED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "attempt_id",
        "workflow",
        "target_repository",
        "input_number",
        "input_type",
        "pinned_model",
        "pinned_provider",
        "pinned_endpoint",
        "outcome",
        "step_id",
        "seq",
        "result",
        "status",
        "error_type",
        "kind",
        "operation",
        "tool_name",
        "origin",
    }
)
"""Metadata keys an exported run may carry (ADR 0047).

An allowlist, not a denylist: a span metadata key outside this set is
dropped at serialisation, and scalar values only ever leave as-is. New
fields offered by a future SDK version therefore cannot widen the
export by accident.
"""

_TOKEN_METADATA_KEYS: tuple[str, ...] = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)

ALLOWED_RUN_KEYS: tuple[str, ...] = (
    "id",
    "trace_id",
    "parent_run_id",
    "dotted_order",
    "name",
    "run_type",
    "start_time",
    "end_time",
    "inputs",
    "outputs",
    "extra",
    "session_name",
    "error",
)
"""The run fields an exported trace record may contain (ADR 0047).

Serialisation builds each run dict from this list alone, so a new field
on an internal span record (or a future SDK shape) is dropped by
default rather than exported.
"""


@dataclass
class TraceSpan:
    """One recorded span of an Attempt Trace, before serialisation."""

    id: str
    parent_id: str | None
    name: str
    run_type: str
    start_time: datetime
    end_time: datetime | None = None
    metadata: dict[str, object] = field(default_factory=dict)
    outputs: dict[str, object] = field(default_factory=dict)
    error_type: str | None = None

    def set_metadata(self, key: str, value: object) -> None:
        """Record one metadata scalar (allowlist-filtered at export)."""
        self.metadata[key] = value

    def set_token_counts(
        self,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """Record one model call's token counts -- counts only, no content."""
        counts = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
        }
        self.outputs.update(counts)
        self.metadata.update(counts)


def _allowlisted_record(run: dict[str, Any]) -> dict[str, Any]:
    """Pick :data:`ALLOWED_RUN_KEYS` out of one built run dict, in order."""
    return {key: run[key] for key in ALLOWED_RUN_KEYS if key in run}


def _clean_metadata(metadata: Mapping[str, object]) -> dict[str, object]:
    """Keep allowlisted scalar metadata only (ADR 0047)."""
    cleaned: dict[str, object] = {}
    for key, value in metadata.items():
        if key in ALLOWED_METADATA_KEYS or key in _TOKEN_METADATA_KEYS:
            if value is None or isinstance(value, (str, int, float, bool)):
                cleaned[key] = value
    return cleaned


class AttemptTraceRecorder:
    """Records one Attempt's structure for LangSmith -- never its content.

    Spans are recorded at the Worker's own seams (Step Executions, model
    requests, ordinary tool calls, Sub-agents, Advisors and Runtime
    Operations, the last two as step spans). Callers pass identifiers and
    counts only: no prompt, response, tool argument or result, tool
    schema or exception text is ever accepted here, and serialisation
    emits ``inputs: {}`` for every run.

    The recorder is ambient while an Attempt runs (a context variable set
    by :meth:`activate` around the Workflow run), because the seams are
    deep inside the step loops; nesting follows a per-thread span stack,
    with the Attempt root as the fallback parent.
    """

    def __init__(
        self,
        *,
        attempt_id: str,
        workflow: str,
        target_repository: str,
        input_number: int,
        pinned_model: str,
        input_type: str | None = None,
        pinned_provider: str | None = None,
        pinned_endpoint: str | None = None,
    ) -> None:
        self._root_id = str(uuid4())
        self._root_start = datetime.now(timezone.utc)
        self._root_metadata: dict[str, object] = {
            "attempt_id": attempt_id,
            "workflow": workflow,
            "target_repository": target_repository,
            "input_number": input_number,
            "pinned_model": pinned_model,
        }
        if input_type is not None:
            self._root_metadata["input_type"] = input_type
        if pinned_provider is not None:
            self._root_metadata["pinned_provider"] = pinned_provider
        if pinned_endpoint is not None:
            self._root_metadata["pinned_endpoint"] = pinned_endpoint
        self.attempt_id = attempt_id
        self.workflow = workflow
        self.pinned_model = pinned_model
        self._spans: list[TraceSpan] = []
        self._root_end: datetime | None = None
        self._root_error_type: str | None = None
        self._lock = threading.Lock()
        self._local = threading.local()

    # -- span stack -----------------------------------------------------------

    def _stack(self) -> list[str]:
        stack: list[str] = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    @contextmanager
    def activate(self) -> Iterator[AttemptTraceRecorder]:
        """Make this recorder the ambient one for the enclosed Attempt run."""
        token = _CURRENT_RECORDER.set(self)
        stack = self._stack()
        stack.append(self._root_id)
        try:
            yield self
        finally:
            stack.pop()
            _CURRENT_RECORDER.reset(token)

    @contextmanager
    def span(
        self,
        name: str,
        run_type: str,
        metadata: Mapping[str, object] | None = None,
    ) -> Iterator[TraceSpan]:
        """Record one child span of the currently open span (or the root)."""
        stack = self._stack()
        parent_id = stack[-1] if stack else self._root_id
        record = TraceSpan(
            id=str(uuid4()),
            parent_id=parent_id,
            name=name,
            run_type=run_type,
            start_time=datetime.now(timezone.utc),
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self._spans.append(record)
        stack.append(record.id)
        try:
            yield record
        except BaseException as exc:
            record.error_type = type(exc).__name__
            raise
        finally:
            record.end_time = datetime.now(timezone.utc)
            stack.pop()

    def finish_root(
        self, *, outcome: str | None = None, error_type: str | None = None
    ) -> None:
        """Close the root span, recording the Terminal Outcome name only."""
        if outcome is not None:
            self._root_metadata["outcome"] = outcome
        if error_type is not None:
            self._root_error_type = error_type
        self._root_end = datetime.now(timezone.utc)

    # -- serialisation ---------------------------------------------------------

    def run_dicts(self) -> list[dict[str, Any]]:
        """The LangSmith batch records for this trace, allowlist-built."""
        root_end = self._root_end or datetime.now(timezone.utc)
        root = _build_run(
            run_id=self._root_id,
            trace_id=self._root_id,
            parent_run_id=None,
            dotted_order=_dotted(self._root_start, self._root_id, prefix=""),
            name=f"attempt:{self.attempt_id}",
            run_type="chain",
            start_time=self._root_start,
            end_time=root_end,
            metadata={**self._root_metadata, "status": "ok"},
            outputs={},
            error_type=self._root_error_type,
            session_name="coding-agent",
        )
        by_id: dict[str, dict[str, Any]] = {self._root_id: root}
        runs: list[dict[str, Any]] = [root]
        for record in self._spans:
            parent = by_id.get(record.parent_id or "", root)
            dotted = f"{parent['dotted_order']}.{_dotted(record.start_time, record.id, prefix='')}"
            run = _build_run(
                run_id=record.id,
                trace_id=self._root_id,
                parent_run_id=record.parent_id,
                dotted_order=dotted,
                name=record.name,
                run_type=record.run_type,
                start_time=record.start_time,
                end_time=record.end_time or record.start_time,
                metadata=_clean_metadata(record.metadata),
                outputs=dict(record.outputs),
                error_type=record.error_type,
                session_name="coding-agent",
            )
            runs.append(run)
            by_id[record.id] = run
        return [_allowlisted_record(run) for run in runs]


def _dotted(moment: datetime, run_id: str, *, prefix: str) -> str:
    return f"{prefix}{moment.isoformat()}{run_id}"


def _build_run(
    *,
    run_id: str,
    trace_id: str,
    parent_run_id: str | None,
    dotted_order: str,
    name: str,
    run_type: str,
    start_time: datetime,
    end_time: datetime,
    metadata: Mapping[str, object],
    outputs: dict[str, object],
    error_type: str | None,
    session_name: str,
) -> dict[str, Any]:
    """Build one run dict from the allowlist fields alone (ADR 0047).

    ``inputs`` is always empty: with `content: none` no run carries
    Attempt content. ``error`` carries the exception *class name* only,
    never its text.
    """
    run: dict[str, Any] = {
        "id": run_id,
        "trace_id": trace_id,
        "parent_run_id": parent_run_id,
        "dotted_order": dotted_order,
        "name": name,
        "run_type": run_type,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "inputs": {},
        "outputs": outputs,
        "extra": {"metadata": _clean_metadata(metadata)},
        "session_name": session_name,
    }
    if error_type is not None:
        run["error"] = error_type
        run["extra"]["metadata"]["status"] = "error"
        run["extra"]["metadata"]["error_type"] = error_type
    return run


_CURRENT_RECORDER: ContextVar[AttemptTraceRecorder | None] = ContextVar(
    "coding_agent_attempt_trace_recorder", default=None
)


@contextmanager
def trace_span(
    name: str,
    run_type: str,
    metadata: Mapping[str, object] | None = None,
) -> Iterator[TraceSpan | None]:
    """Open a span on the ambient recorder, or nothing when there is none.

    The seam helper for call sites that should record only inside a
    configured Attempt run (ADR 0047): outside one -- the Provider
    Capability Assertion, finalisation after a restart, every
    unconfigured run -- this is a no-op and nothing is exported.
    """
    recorder = current_attempt_recorder()
    if recorder is None:
        yield None
        return
    with recorder.span(name, run_type, metadata) as span:
        yield span


def current_attempt_recorder() -> AttemptTraceRecorder | None:
    """The recorder ambient for the running Attempt, or ``None``.

    ``None`` outside a configured Attempt run -- the Provider Capability
    Assertion, finalisation after a restart and every unconfigured run
    record nothing.
    """
    return _CURRENT_RECORDER.get()


# --- Export ---------------------------------------------------------------------

EXPORT_TIMEOUT_SECONDS = 2.0
"""Bound on one synchronous trace export (ADR 0047).

A single attempt with a short timeout and no retries: an unreachable
server costs at most this long, well inside the default
``worker.shutdown-grace-seconds``, and no background thread can delay
process exit.
"""


def export_attempt_trace(
    recorder: AttemptTraceRecorder,
    resolved: ResolvedTracing,
    *,
    redactions: Redactable = None,
    timeout_seconds: float = EXPORT_TIMEOUT_SECONDS,
    warn: Any = None,
) -> bool:
    """Post one Attempt Trace to LangSmith; warn -- never fail -- on error.

    The payload mirrors the LangSmith SDK's batch-ingest ``post`` body
    (the SDK client itself is not used: its retry backoff blocked for
    ~15 s against a closed port in probing, and its failure logging
    prints part of the API key). A rejected key (401/403) or any other
    transport or HTTP failure logs one warning naming the status or the
    exception *type* only -- never the key, never in part, and never a
    server body -- and returns ``False``; the Attempt's outcome is
    already recorded and is unaffected either way.
    """
    from coding_agent.runtime.redaction import registry_from

    registry = registry_from(redactions)
    runs = recorder.run_dicts()
    body = json.dumps({"post": runs}).encode("utf-8")

    def _warn(message: str) -> None:
        text = registry.redact(message)
        if warn is not None:
            warn(text)
        else:
            print(f"run: warning: {text}", file=sys.stderr)

    try:
        with httpx.Client(timeout=httpx.Timeout(timeout_seconds)) as client:
            response = client.post(
                f"{resolved.api_url}/runs/batch",
                content=body,
                headers={
                    "x-api-key": resolved.api_key,
                    "Content-Type": "application/json",
                },
            )
    except Exception as exc:  # noqa: BLE001 - export must never fail an Attempt
        _warn(
            "tracing export to LangSmith failed "
            f"({type(exc).__name__}); the Attempt outcome is unaffected"
        )
        return False
    if response.status_code >= 300:
        _warn(
            f"tracing export to LangSmith refused (HTTP {response.status_code}); "
            "the Attempt outcome is unaffected"
        )
        return False
    return True
