"""LangSmith tracing stays off when only environment variables ask for it.

``langsmith`` arrives transitively with LangChain and enables itself from
``LANGSMITH_TRACING`` / ``LANGCHAIN_TRACING_V2`` plus an API key, exporting
tool results, prompts and model responses without passing through the
redaction registry (issue #887). Until the Workflow Configuration can opt
in to LangSmith, the Worker must export nothing: these tests point a
local fake LangSmith server at the process environment (the way a
``.env`` file or a deployment would) and prove no request reaches it,
through the three surfaces that call a model or a tool: an ordinary tool
call after the model is built, the Provider Capability Assertion, and
the standalone ``provider-check`` command.

Each test first resets LangSmith's process-global tracing configuration
to "fall back to the environment", so the test stays sensitive even in a
pytest worker where an earlier test already ran application code.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import langsmith
import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import tool

from coding_agent import cli
from coding_agent.provider.capability import (
    ProviderCapabilityRefused,
    assert_provider_capability,
)
from coding_agent.provider.pinned_model import (
    InvokableToolModel,
    PinnedModel,
    build_chat_model,
)
from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.graph.tool_call_turn import invoke_tool_redacted
from coding_agent.runtime.redaction import SecretRegistry

SECRET = "supersecretvalue123"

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


@tool
def _secret_tool() -> str:
    """Return a string carrying a registered secret."""
    return f"token={SECRET}"


class _TracedFakeChatModel(FakeListChatModel):
    """A real ``BaseChatModel`` (so LangChain's tracing callbacks wrap its
    ``invoke``) whose fabricated answers refuse the capability probes."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> _TracedFakeChatModel:
        _ = (tools, kwargs)
        return self


class _FakeLangSmithServer:
    """A local HTTP server recording every request LangSmith attempts."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    (self.command, self.path, body.decode("utf-8", "replace"))
                )
                payload = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle

            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def assert_no_requests(self) -> None:
        """Wait out the window in which a leak would arrive, then fail on any."""
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.requests:
                break
            time.sleep(0.05)
        assert self.requests == [], (
            f"LangSmith export reached the local server: {self.requests!r}"
        )


def _reset_langsmith_to_env_driven() -> None:
    """Restore "fall back to the environment" tracing, clearing any client
    an earlier test cached against a different endpoint."""
    langsmith.configure(client=None, enabled=None)


@pytest.fixture
def fake_langsmith() -> Iterator[_FakeLangSmithServer]:
    server = _FakeLangSmithServer()
    # Restore environment-driven tracing so the exercised entry point --
    # not an earlier test's disable -- is what keeps the export off.
    _reset_langsmith_to_env_driven()
    try:
        yield server
    finally:
        # Leave tracing disabled process-wide, as application code does.
        langsmith.configure(enabled=False)
        server.close()


def _enable_tracing_via_env(
    monkeypatch: pytest.MonkeyPatch, server: _FakeLangSmithServer, var: str
) -> None:
    other = "LANGCHAIN_TRACING_V2" if var == "LANGSMITH_TRACING" else "LANGSMITH_TRACING"
    monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(var, "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-test-key")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", server.endpoint)


@pytest.mark.parametrize("var", ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"])
def test_tool_call_exports_nothing_when_env_enables_tracing(
    fake_langsmith: _FakeLangSmithServer,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
) -> None:
    """The issue's reproduction: building the model (the Worker's entry
    point) then invoking a tool whose output carries a secret must not
    post the raw secret -- or anything -- to LangSmith."""
    _enable_tracing_via_env(monkeypatch, fake_langsmith, var)
    build_chat_model(PIN, api_key="anthropic-test-key")

    registry = SecretRegistry({"GITHUB_TOKEN": SECRET})
    result = invoke_tool_redacted(_secret_tool, {}, registry)

    assert result == "token=«redacted:GITHUB_TOKEN»"
    fake_langsmith.assert_no_requests()


def test_capability_assertion_exports_nothing_when_env_enables_tracing(
    fake_langsmith: _FakeLangSmithServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Provider Capability Assertion at startup invokes the model
    directly; env-enabled tracing must not export those probes."""
    _enable_tracing_via_env(monkeypatch, fake_langsmith, "LANGSMITH_TRACING")
    model = cast(
        InvokableToolModel,
        _TracedFakeChatModel(responses=["OK"] * 16),
    )

    with pytest.raises(ProviderCapabilityRefused):
        assert_provider_capability(PIN, model, PRICE_TABLE)

    fake_langsmith.assert_no_requests()


_PROVIDER_CHECK_CONFIG = """\
version: 4
target:
  kind: github
  repository: example-owner/example-repo
  base-branch: main
  token-env: GITHUB_TOKEN
models:
  sonnet:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000
worker:
  poll-interval-seconds: 5
workflows:
  implement:
    model: sonnet
    input: {type: issue, label: agent:implement}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {}
        routes: {done: {end: completed}}
"""


def test_provider_check_exports_nothing_when_env_file_enables_tracing(
    fake_langsmith: _FakeLangSmithServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The standalone ``provider-check`` command, with LangSmith variables
    arriving through the env file ``cli.main`` loads, exports nothing."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    env_file = tmp_path / "app.env"
    env_file.write_text(
        "LANGSMITH_TRACING=true\n"
        "LANGSMITH_API_KEY=ls-test-key\n"
        f"LANGSMITH_ENDPOINT={fake_langsmith.endpoint}\n",
        encoding="utf-8",
    )
    config = tmp_path / "workflows.yaml"
    config.write_text(_PROVIDER_CHECK_CONFIG, encoding="utf-8")
    monkeypatch.setattr(
        cli,
        "build_chat_model",
        lambda _pin, **_kwargs: _TracedFakeChatModel(responses=["OK"] * 16),
    )

    exit_code = cli.main(
        [
            "--app-env-file",
            str(env_file),
            "provider-check",
            "--config",
            str(config),
            "--provider",
            "sonnet",
        ]
    )

    # The fabricated model refuses the probes, so the command refuses the
    # pin -- but it must refuse without exporting the attempt anywhere.
    assert exit_code == 1
    assert "LANGSMITH_TRACING" not in os.environ
    fake_langsmith.assert_no_requests()


def test_tracing_env_vars_do_not_survive_the_entry_points(
    fake_langsmith: _FakeLangSmithServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an entry point runs, the variables that would enable or
    direct a LangSmith export are gone from the process environment, so
    child processes and later library code cannot resurrect tracing."""
    _enable_tracing_via_env(monkeypatch, fake_langsmith, "LANGCHAIN_TRACING_V2")
    build_chat_model(PIN, api_key="anthropic-test-key")
    for name in (
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_API_KEY",
        "LANGSMITH_ENDPOINT",
    ):
        assert name not in os.environ
    fake_langsmith.assert_no_requests()
