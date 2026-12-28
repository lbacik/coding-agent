"""LangSmith tracing is off, and environment variables cannot turn it on.

``langsmith`` is installed transitively through LangChain. When
``LANGSMITH_TRACING`` / ``LANGCHAIN_TRACING_V2`` and an API key are present
in the environment, LangChain and LangGraph export every run -- graph
state, prompts, model responses and raw tool results, recorded inside
``tool.invoke`` before this codebase's redaction can run (issue #887).
That export bypasses the redaction registry, the one choke point every
credential must pass through (`docs/contract/mvp-runtime-contract.md`
§18), so registered secrets could leave the process in clear text.

Until the Workflow Configuration can opt in to LangSmith, the Worker
exports nothing. :func:`disable_langsmith_tracing` is that decision,
applied at the entry points that build a model, assert provider
capability, dispatch a CLI command, or invoke a tool: it removes the
environment variables that enable or direct a LangSmith export (so
neither later library code nor a child process can resurrect one from
the environment a ``.env`` file loaded) and disables tracing through
LangSmith's own ``configure`` -- the setting LangChain's callback
manager consults before creating a tracer. The call is idempotent, so
applying it at several entry points is safe.
"""

from __future__ import annotations

import os

import langsmith

__all__ = ["LANGSMITH_ENV_VARS", "disable_langsmith_tracing"]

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
``get_env_var`` reads either. The application reads none of them -- no
Workflow Configuration key opts in to LangSmith -- so every one is
removed rather than honoured.
"""


def disable_langsmith_tracing() -> None:
    """Export nothing to LangSmith, whatever the environment asks for.

    Removes :data:`LANGSMITH_ENV_VARS` from the process environment and
    disables LangSmith tracing process-wide via ``langsmith.configure``.
    Safe to call repeatedly and before any LangChain/LangGraph call.
    """
    for name in LANGSMITH_ENV_VARS:
        os.environ.pop(name, None)
    langsmith.configure(enabled=False)
