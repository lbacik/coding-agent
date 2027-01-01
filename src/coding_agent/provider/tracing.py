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
above runs, and the Worker then exports one Attempt Trace per Attempt
through :class:`AttemptTraceRecorder` and :func:`export_attempt_trace`.
With the default ``content: metadata`` (``none`` is its original
spelling) the trace is content-free. With the explicit opt-in
``content: redacted`` (ADR 0048) the seams also record prompts,
responses, tool arguments and results, tool schemas and exception
texts, and :func:`export_attempt_trace` runs the whole record through
the redaction registry before anything is serialised -- a record that
cannot be redacted safely is dropped, never exported raw. That
exporter never re-enables LangSmith's native callbacks -- building a
model or calling a tool (both of which call
:func:`disable_langsmith_tracing`) cannot turn a configured export
off, because the resolved key and address are held by the Worker, not
read back from the environment.
"""

from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
    "SHUTDOWN_EXPORT_TIMEOUT_SECONDS",
    "AttemptTraceRecorder",
    "CapturedTraceParent",
    "ResolvedTracing",
    "TraceSpan",
    "canonical_tracing_url",
    "capture_trace_parent",
    "current_attempt_recorder",
    "disable_langsmith_tracing",
    "export_attempt_trace",
    "resolve_tracing",
    "tool_trace_schema",
    "trace_content",
    "trace_parent_scope",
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

    content: str = "metadata"
    """What the export may carry: `metadata`/`none` (structure only, the
    default) or `redacted` (ADR 0048, content after whole-record
    redaction)."""

    project: str = "coding-agent"
    """The LangSmith project name exported runs are posted under
    (`tracing.project`, #1009)."""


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
    return ResolvedTracing(
        api_key=api_key,
        api_url=api_url,
        content=settings.content,
        project=settings.project,
    )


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


def trace_content(value: object) -> object:
    """One piece of Attempt content as plain, JSON-shaped data (ADR 0048).

    Messages become their type/content/tool-calls, mappings and
    sequences recurse, scalars pass through, and anything else becomes
    its text. Only the model/tool seams call this, and only in
    ``content: redacted`` mode; the result is still raw until
    :func:`export_attempt_trace` runs the whole record through the
    redaction registry.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    message_type = getattr(value, "type", None)
    if isinstance(message_type, str) and hasattr(value, "content"):
        message: Any = value
        plain: dict[str, object] = {
            "type": message_type,
            "content": trace_content(message.content),
        }
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            plain["tool_calls"] = trace_content(tool_calls)
        return plain
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            dumped: object = model_dump()
        except Exception:
            dumped = None
        if isinstance(dumped, Mapping):
            return {str(key): trace_content(item) for key, item in dumped.items()}
    if isinstance(value, Mapping):
        return {str(key): trace_content(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [trace_content(item) for item in value]
    return str(value)


def tool_trace_schema(tool: object) -> dict[str, object]:
    """One tool's name, description and argument schema as plain data.

    The schema a model or tool seam saw (ADR 0048): exported only in
    ``content: redacted`` mode, and only after whole-record redaction,
    so a secret in a description or schema is replaced there too.
    """
    name = str(getattr(tool, "name", "unknown") or "unknown")
    description = str(getattr(tool, "description", "") or "")
    schema: object = {}
    args_schema = getattr(tool, "args_schema", None)
    json_schema = getattr(args_schema, "model_json_schema", None)
    if callable(json_schema):
        try:
            schema = trace_content(json_schema())
        except Exception:
            schema = {}
    if not schema:
        args = getattr(tool, "args", None)
        if isinstance(args, Mapping):
            schema = trace_content(args)
    return {"name": name, "description": description, "args_schema": schema}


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
    inputs: dict[str, object] = field(default_factory=dict)
    """Attempt content inputs (ADR 0048): serialised only in redacted mode."""
    content_outputs: dict[str, object] = field(default_factory=dict)
    """Attempt content outputs (ADR 0048): serialised only in redacted mode."""
    error_text: str | None = None
    """The exception text (ADR 0048): serialised only in redacted mode."""

    def set_metadata(self, key: str, value: object) -> None:
        """Record one metadata scalar (allowlist-filtered at export)."""
        self.metadata[key] = value

    def set_inputs(self, inputs: Mapping[str, object]) -> None:
        """Record content inputs (ADR 0048; dropped unless redacted mode)."""
        self.inputs.update(inputs)

    def set_content_output(self, key: str, value: object) -> None:
        """Record one content output (ADR 0048; dropped unless redacted mode)."""
        self.content_outputs[key] = value

    def set_token_counts(
        self,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """Record one model call's token counts -- counts only, no content.

        Alongside the flat keys, ``outputs`` carries the nested
        ``usage_metadata`` object LangSmith reads the prompt/completion
        split from (#1006): ``input_tokens`` / ``output_tokens`` /
        ``total_tokens`` plus ``input_token_details`` with ``cache_read``
        and ``cache_creation`` (the LangChain name for cache writes).
        The nested object is built only from these five counts and goes
        in ``outputs`` only, so ``extra.metadata`` stays scalar-only
        (ADR 0047) with no allowlist exception.
        """
        counts = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
        }
        self.outputs.update(counts)
        self.outputs["usage_metadata"] = {
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "input_token_details": {
                "cache_read": cache_read_tokens,
                "cache_creation": cache_write_tokens,
            },
        }
        self.metadata.update(counts)


def _allowlisted_record(run: dict[str, Any]) -> dict[str, Any]:
    """Pick :data:`ALLOWED_RUN_KEYS` out of one built run dict, in order."""
    return {key: run[key] for key in ALLOWED_RUN_KEYS if key in run}


def _clean_metadata(metadata: Mapping[str, object]) -> dict[str, object]:
    """Keep allowlisted scalar metadata only (ADR 0047)."""
    cleaned: dict[str, object] = {}
    for key, value in metadata.items():
        if (key in ALLOWED_METADATA_KEYS or key in _TOKEN_METADATA_KEYS) and (
            value is None or isinstance(value, (str, int, float, bool))
        ):
            cleaned[key] = value
    return cleaned


@dataclass
class _LlmBaseline:
    """The previous model call of one conversation, for delta recording."""

    run_id: str
    messages: object
    tools: object


class AttemptTraceRecorder:
    """Records one Attempt for LangSmith: structure, plus content if asked.

    Spans are recorded at the Worker's own seams (Step Executions, model
    requests, ordinary tool calls, Sub-agents, Advisors and Runtime
    Operations, the last two as step spans). In the default
    ``content: metadata`` mode (``none`` is its original spelling)
    callers pass identifiers and counts only, and serialisation emits
    ``inputs: {}`` for every run. In ``content: redacted`` mode
    (ADR 0048) the model and tool seams also record prompts, responses,
    tool arguments and results, tool schemas and exception texts on the
    span; they are serialised here and redacted as part of the whole
    record by :func:`export_attempt_trace` -- never before, and never
    through any second redaction path.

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
        content: str = "metadata",
        project: str = "coding-agent",
    ) -> None:
        self._root_id = str(uuid4())
        self._root_start = datetime.now(UTC)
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
        self.content = content
        self.project = project
        self._spans: list[TraceSpan] = []
        self._llm_baselines: dict[str | None, _LlmBaseline] = {}
        self._root_end: datetime | None = None
        self._root_error_type: str | None = None
        self._root_error_text: str | None = None
        self._lock = threading.Lock()
        self._local = threading.local()

    @property
    def exports_content(self) -> bool:
        """Whether this recorder may carry Attempt content (ADR 0048)."""
        return self.content == "redacted"

    # -- span stack -----------------------------------------------------------

    def _stack(self) -> list[str]:
        stack: list[str] | None = getattr(self._local, "stack", None)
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
        inputs: Mapping[str, object] | None = None,
    ) -> Iterator[TraceSpan]:
        """Record one child span of the currently open span (or the root).

        ``inputs`` is Attempt content and is kept only in redacted mode.
        """
        stack = self._stack()
        parent_id = stack[-1] if stack else self._root_id
        record = TraceSpan(
            id=str(uuid4()),
            parent_id=parent_id,
            name=name,
            run_type=run_type,
            start_time=datetime.now(UTC),
            metadata=dict(metadata or {}),
            inputs=dict(inputs or {}) if self.exports_content else {},
        )
        with self._lock:
            self._spans.append(record)
        stack.append(record.id)
        try:
            yield record
        except BaseException as exc:
            record.error_type = type(exc).__name__
            if self.exports_content:
                record.error_text = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            record.end_time = datetime.now(UTC)
            stack.pop()

    def record_llm_inputs(
        self,
        span: TraceSpan,
        traced_messages: object,
        traced_tools: object,
    ) -> None:
        """Record one model call's prompt as a delta on its conversation.

        The conversation is keyed by the span's parent (the step span for
        main calls, an ``advisor`` span for Advisor calls, a per-member
        ``subagent`` span for Sub-agent calls), so calls from different
        conversations never delta against each other (#1007). The first
        call of a conversation -- and any call whose messages do not have
        the previous call's traced messages as a prefix (a handoff, a
        compaction, an edited or shorter history) -- exports the full
        messages and tools with ``messages_delta_from: None``. A
        prefix-extending call exports only the suffix with
        ``messages_delta_from`` naming the previous run, and omits
        ``tools`` when they are unchanged. The recorder re-baselines to
        the current call either way, even if the call later raises.
        """
        if not self.exports_content:
            return
        key = span.parent_id
        current_messages = deepcopy(traced_messages)
        current_tools = deepcopy(traced_tools)
        with self._lock:
            baseline = self._llm_baselines.get(key)
            is_prefix = (
                baseline is not None
                and isinstance(current_messages, list)
                and isinstance(baseline.messages, list)
                and len(current_messages) >= len(baseline.messages)
                and current_messages[: len(baseline.messages)] == baseline.messages
            )
            if baseline is not None and is_prefix:
                previous_messages = baseline.messages
                assert isinstance(previous_messages, list)
                assert isinstance(current_messages, list)
                inputs: dict[str, object] = {
                    "messages": deepcopy(
                        current_messages[len(previous_messages) :]
                    ),
                    "messages_delta_from": baseline.run_id,
                }
                if current_tools != baseline.tools:
                    inputs["tools"] = deepcopy(current_tools)
            else:
                inputs = {
                    "messages": deepcopy(current_messages),
                    "messages_delta_from": None,
                    "tools": deepcopy(current_tools),
                }
            span.set_inputs(inputs)
            self._llm_baselines[key] = _LlmBaseline(
                run_id=span.id, messages=current_messages, tools=current_tools
            )

    def finish_root(
        self,
        *,
        outcome: str | None = None,
        error_type: str | None = None,
        error_text: str | None = None,
    ) -> None:
        """Close the root span, recording the Terminal Outcome name only.

        ``error_text`` is kept only in redacted mode (ADR 0048).
        """
        if outcome is not None:
            self._root_metadata["outcome"] = outcome
        if error_type is not None:
            self._root_error_type = error_type
        if error_text is not None and self.exports_content:
            self._root_error_text = error_text
        self._root_end = datetime.now(UTC)

    # -- serialisation ---------------------------------------------------------

    def run_dicts(self) -> list[dict[str, Any]]:
        """The LangSmith batch records for this trace, allowlist-built."""
        root_end = self._root_end or datetime.now(UTC)
        root = _build_run(
            run_id=self._root_id,
            trace_id=self._root_id,
            parent_run_id=None,
            dotted_order=_dotted(self._root_start, self._root_id),
            name=f"attempt:{self.attempt_id}",
            run_type="chain",
            start_time=self._root_start,
            end_time=root_end,
            metadata={**self._root_metadata, "status": "ok"},
            outputs={},
            error_type=self._root_error_type,
            error_text=self._root_error_text,
            session_name=self.project,
        )
        by_id: dict[str, dict[str, Any]] = {self._root_id: root}
        runs: list[dict[str, Any]] = [root]
        for record in self._spans:
            parent = by_id.get(record.parent_id or "", root)
            dotted = f"{parent['dotted_order']}.{_dotted(record.start_time, record.id)}"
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
                inputs=dict(record.inputs) if self.exports_content else {},
                outputs=(
                    {**record.outputs, **record.content_outputs}
                    if self.exports_content
                    else dict(record.outputs)
                ),
                error_type=record.error_type,
                error_text=record.error_text if self.exports_content else None,
                session_name=self.project,
            )
            runs.append(run)
            by_id[record.id] = run
        return [_allowlisted_record(run) for run in runs]


def _dotted(moment: datetime, run_id: str) -> str:
    utc_moment = moment if moment.tzinfo is None else moment.astimezone(UTC)
    return f"{utc_moment.strftime('%Y%m%dT%H%M%S%fZ')}{run_id}"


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
    inputs: Mapping[str, object] | None = None,
    error_text: str | None = None,
) -> dict[str, Any]:
    """Build one run dict from the allowlist fields alone (ADR 0047).

    ``inputs`` is empty unless the recorder is in redacted mode
    (ADR 0048), in which case the caller passes the recorded content.
    ``error`` carries the exception *class name* only, unless
    ``error_text`` is given (redacted mode), when it carries the text
    that whole-record redaction at export will replace secrets in.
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
        "inputs": dict(inputs or {}),
        "outputs": outputs,
        "extra": {"metadata": _clean_metadata(metadata)},
        "session_name": session_name,
    }
    if error_type is not None or error_text is not None:
        run["error"] = error_text if error_text is not None else error_type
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
    inputs: Mapping[str, object] | None = None,
) -> Iterator[TraceSpan | None]:
    """Open a span on the ambient recorder, or nothing when there is none.

    The seam helper for call sites that should record only inside a
    configured Attempt run (ADR 0047): outside one -- the Provider
    Capability Assertion, finalisation after a restart, every
    unconfigured run -- this is a no-op and nothing is exported.
    ``inputs`` is content and is kept only in redacted mode (ADR 0048).
    """
    recorder = current_attempt_recorder()
    if recorder is None:
        yield None
        return
    with recorder.span(name, run_type, metadata, inputs) as span:
        yield span


def current_attempt_recorder() -> AttemptTraceRecorder | None:
    """The recorder ambient for the running Attempt, or ``None``.

    ``None`` outside a configured Attempt run -- the Provider Capability
    Assertion, finalisation after a restart and every unconfigured run
    record nothing.
    """
    return _CURRENT_RECORDER.get()


CapturedTraceParent = tuple[AttemptTraceRecorder, tuple[str, ...]]
"""One captured trace parentage: the ambient recorder and its span stack.

The stack is the per-thread span stack's contents at capture time, root
first; installing it on another thread makes that thread's next span a
child of the capturing thread's innermost open span.
"""


def capture_trace_parent() -> CapturedTraceParent | None:
    """Capture the ambient recorder and span stack for a worker thread.

    Spawn-group members run on pool threads (ADR 0020), which inherit
    neither the ``threading.local`` span stack nor — without an explicit
    context copy — the recorder ``ContextVar``. Capturing here, on the
    submitting thread, and installing in the worker (see
    :func:`trace_parent_scope`) makes the member's ``subagent`` span a
    child of the caller's span instead of the Attempt root.
    """
    recorder = current_attempt_recorder()
    if recorder is None:
        return None
    return recorder, tuple(recorder._stack())


@contextmanager
def trace_parent_scope(parent: CapturedTraceParent | None) -> Iterator[None]:
    """Install a captured trace parentage for the enclosed worker work.

    Restores the worker thread's own stack and the ambient recorder on
    exit, so pooled threads never leak one submission's parentage into
    the next. A ``None`` parent (no recorder ambient at capture) installs
    nothing.
    """
    if parent is None:
        yield
        return
    recorder, stack_snapshot = parent
    token = _CURRENT_RECORDER.set(recorder)
    previous: list[str] | None = getattr(recorder._local, "stack", None)
    recorder._local.stack = list(stack_snapshot)
    try:
        yield
    finally:
        if previous is None:
            try:
                del recorder._local.stack
            except AttributeError:
                pass
        else:
            recorder._local.stack = previous
        _CURRENT_RECORDER.reset(token)


# --- Export ---------------------------------------------------------------------

EXPORT_TIMEOUT_SECONDS = 10.0
"""Bound on one whole trace export (ADR 0047, amended by #1007).

A single attempt with no retries, bounded in total rather than per
operation: httpx's timeout limits each connect, read and write
separately, so a server dripping one byte at a time could hold the
POST far past this bound. The POST therefore runs in a daemon thread
that the caller joins in short slices for at most this long (#913);
a server that keeps dripping loses the race, the caller warns once,
and process exit never waits for the thread. Building and redacting
the records stays in the calling thread, outside this bound.
"""

SHUTDOWN_EXPORT_TIMEOUT_SECONDS = 2.0
"""Bound on an Attempt Trace export once shutdown is requested (#1007).

When shutdown was already requested before the POST starts, the whole
export waits at most this long; when the request arrives during the
export, the wait ends at most this long after it is observed (and
never past the total :data:`EXPORT_TIMEOUT_SECONDS` bound).
"""


def export_attempt_trace(
    recorder: AttemptTraceRecorder,
    resolved: ResolvedTracing,
    *,
    redactions: Redactable = None,
    timeout_seconds: float | None = None,
    warn: Callable[[str], None] | None = None,
    shutdown_requested: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Post one Attempt Trace to LangSmith; warn -- never fail -- on error.

    Every record is redacted whole -- inputs, outputs, error text,
    tool schemas, metadata, name, the lot -- through the one redaction
    registry (ADR 0048, §18) before serialisation, in both export
    modes. If redacting or serialising a record fails, or a registered
    secret (raw or JSON-escaped) is still present afterwards, that
    record is dropped and never exported raw; the remaining records
    still post.

    The payload mirrors the LangSmith SDK's batch-ingest ``post`` body
    (the SDK client itself is not used: its retry backoff blocked for
    ~15 s against a closed port in probing, and its failure logging
    prints part of the API key). A rejected key (401/403) or any other
    transport or HTTP failure logs one warning naming the status or the
    exception *type* only -- never the key, never in part, and never a
    server body -- and returns ``False``; the Attempt's outcome is
    already recorded and is unaffected either way.

    One POST under one total bound of 10 seconds (``timeout_seconds``
    may lower it, never raise it past 10). Once shutdown is requested
    the bound shrinks to :data:`SHUTDOWN_EXPORT_TIMEOUT_SECONDS`: at
    most that long from the POST's start if shutdown was already
    requested then, or that long from when a mid-export request is
    first observed (#1007). Every export logs exactly one outcome line
    -- the body size in bytes, the run count, the dropped count, the
    POST-wait duration and the result, never content or a key -- through
    ``log`` on success and ``warn`` on failure (stderr ``run:`` lines
    by default). A non-finite or non-positive ``timeout_seconds``
    posts nothing, logs one failed line and returns ``False``.
    """
    from coding_agent.runtime.redaction import registry_from
    from coding_agent.runtime.shutdown import is_shutdown_requested

    registry = registry_from(redactions)
    shutdown_predicate: Callable[[], bool] = (
        shutdown_requested
        if shutdown_requested is not None
        else is_shutdown_requested
    )

    # Outcome-line fields (#1007): known once the body exists, ``unknown``
    # before that (and for a dropped record count before any record ran).
    bytes_field: str = "unknown"
    runs_field: str = "unknown"
    dropped_field: str = "unknown"

    def _fields(result: str, duration_ms: int) -> str:
        return (
            f"result={result} bytes={bytes_field} runs={runs_field} "
            f"dropped={dropped_field} duration_ms={duration_ms}"
        )

    def _emit(
        message: str,
        sink: Callable[[str], None] | None,
        stderr_prefix: str,
    ) -> None:
        # Every line built here carries only fixed labels, a status or
        # an exception type and counts -- never content or a key -- so
        # it is safe to deliver as-is if redaction itself fails.
        try:
            text = registry.redact(message)
        except Exception:
            text = message
        try:
            if sink is not None:
                sink(text)
            else:
                print(f"run: {stderr_prefix}{text}", file=sys.stderr)
        except Exception:
            pass

    def _warn(message: str) -> None:
        _emit(message, warn, "warning: ")

    def _log(message: str) -> None:
        _emit(message, log, "")

    def _fail(leading: str, duration_ms: int = 0) -> bool:
        _warn(
            f"{leading}; {_fields('failed', duration_ms)}; "
            "the Attempt outcome is unaffected"
        )
        return False

    def _shutdown() -> bool:
        try:
            return bool(shutdown_predicate())
        except Exception:
            return False

    # An unusable explicit bound posts nothing and never raises: callers
    # do not guard the exporter, and the Attempt outcome is unaffected.
    post_bound_seconds = EXPORT_TIMEOUT_SECONDS
    if timeout_seconds is not None:
        try:
            requested = float(timeout_seconds)
        except (TypeError, ValueError, OverflowError):
            return _fail("tracing export to LangSmith failed (ValueError)")
        if not math.isfinite(requested) or requested <= 0:
            return _fail("tracing export to LangSmith failed (ValueError)")
        post_bound_seconds = min(requested, EXPORT_TIMEOUT_SECONDS)

    try:
        raw_runs = recorder.run_dicts()
    except Exception:
        return _fail("tracing export to LangSmith failed to build its records")

    runs: list[dict[str, Any]] = []
    dropped = 0
    for run in raw_runs:
        try:
            redacted = registry.redact_json(run)
            if not isinstance(redacted, dict):
                raise TypeError("redacted trace record is not a mapping")
            serialized = json.dumps(redacted)
            if registry.redact(serialized) != serialized:
                raise ValueError("registered secret survived redaction")
        except Exception:
            dropped += 1
            _warn(
                "tracing export dropped a record that could not be "
                "redacted safely; the Attempt outcome is unaffected"
            )
            continue
        runs.append(redacted)
    body = json.dumps({"post": runs}).encode("utf-8")
    bytes_field = str(len(body))
    runs_field = str(len(runs))
    dropped_field = str(dropped)

    # The bound covers the POST wait only: if shutdown was requested by
    # now, the whole wait is the short shutdown bound at most.
    if _shutdown():
        post_bound_seconds = min(post_bound_seconds, SHUTDOWN_EXPORT_TIMEOUT_SECONDS)

    # One total bound on the POST (#913, #1007): httpx's timeout limits
    # each connect, read and write separately, so a server dripping
    # bytes could hold the request open indefinitely. Run the POST in a
    # daemon thread and join it in short slices; the first slice that
    # observes a shutdown request shortens the deadline to at most two
    # seconds from that observation, never extending it. The records
    # above were built and redacted in this thread. A request that
    # finishes after the join only appends to ``outcome`` -- it prints
    # nothing and raises nothing -- and a daemon thread never delays
    # process exit.
    outcome: list[httpx.Response | Exception] = []

    def _post() -> None:
        try:
            with httpx.Client(timeout=httpx.Timeout(post_bound_seconds)) as client:
                outcome.append(
                    client.post(
                        f"{resolved.api_url}/runs/batch",
                        content=body,
                        headers={
                            "x-api-key": resolved.api_key,
                            "Content-Type": "application/json",
                        },
                    )
                )
        except Exception as exc:
            outcome.append(exc)

    poster = threading.Thread(target=_post, daemon=True, name="langsmith-export")
    try:
        poster.start()
    except RuntimeError as exc:
        return _fail(
            f"tracing export to LangSmith failed ({type(exc).__name__})"
        )
    wait_started = time.monotonic()
    deadline = wait_started + post_bound_seconds
    shutdown_observed = False
    while poster.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        poster.join(min(0.05, remaining))
        if poster.is_alive() and not shutdown_observed and _shutdown():
            shutdown_observed = True
            deadline = min(
                deadline, time.monotonic() + SHUTDOWN_EXPORT_TIMEOUT_SECONDS
            )
    duration_ms = max(0, int((time.monotonic() - wait_started) * 1000))
    if poster.is_alive():
        return _fail(
            "tracing export to LangSmith failed (TimeoutError)", duration_ms
        )
    result = (
        outcome[0]
        if outcome
        else RuntimeError("export thread produced no result")
    )
    if isinstance(result, Exception):
        return _fail(
            f"tracing export to LangSmith failed ({type(result).__name__})",
            duration_ms,
        )
    if result.status_code >= 300:
        return _fail(
            f"tracing export to LangSmith refused (HTTP {result.status_code})",
            duration_ms,
        )
    _log(f"tracing export to LangSmith: {_fields('ok', duration_ms)}")
    return True
