"""Export an Attempt Trace to LangSmith without Attempt content (#889).

Contract: ADR 0047 and the `tracing` section of the step-workflow
contract. Seams: Workflow Configuration validation (`tracing.kind`,
`tracing.content`, `tracing.api-key-env`, `tracing.url` / `url-env`),
the startup resolution that reads the named environment variables
before the environment is cleared, and the Attempt Trace recorder and
exporter driven from the runtime seams (Step Executions, model
requests, ordinary tool calls, Sub-agents, Advisors, Runtime
Operations).

The sentinel test drives a real Step Execution (model request, tool
call, Sub-agent, report) through ``ProductionStepExecutor`` with
sentinel values in the prompt, the response, the tool arguments, the
tool result, the Sub-agent description/report and an exception text,
exports the trace to a local fake LangSmith server, and proves none of
the sentinels left the Worker.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langsmith.run_trees import _parse_dotted_order
from support.agent_step_deps import make_agent_step_deps
from support.scripted_model import ScriptedModel

from coding_agent.provider.tracing import (
    AttemptTraceRecorder,
    ResolvedTracing,
    TracingRefused,
    canonical_tracing_url,
    disable_langsmith_tracing,
    export_attempt_trace,
    resolve_tracing,
)
from coding_agent.runtime.graph.agent_step import (
    REPORT_TOOL_NAME,
    StepAttemptFacts,
    run_agent_step,
)
from coding_agent.runtime.graph.step_executor import ProductionStepExecutor
from coding_agent.runtime.graph.tool_call_turn import (
    execute_tool_call,
    invoke_tool_redacted,
)
from coding_agent.runtime.redaction import SecretRegistry
from coding_agent.runtime.result_capping import InMemoryArtifactStore
from coding_agent.worker.startup import (
    StartupRefused,
    _startup_phase_configuration,
    _startup_phase_redaction_registry,
    _startup_phase_tracing,
    _StartupState,
)
from coding_agent.workflow.checks.config import validate_configuration_text
from coding_agent.workflow.effective import _file_record
from coding_agent.workflow.schema import (
    Advisor,
    Agent,
    RouteTarget,
    TracingSettings,
    WorkflowStep,
)

KEY = "lsapi-sentinel-key-do-not-leak"
PROMPT_SENTINEL = "PROMPT-SENTINEL-9f27"
RESPONSE_SENTINEL = "RESPONSE-SENTINEL-41ab"
ARG_SENTINEL = "ARG-SENTINEL-77c0"
RESULT_SENTINEL = "RESULT-SENTINEL-2d55"
DESCRIPTION_SENTINEL = "DESCRIPTION-SENTINEL-63e8"
INSTRUCTIONS_SENTINEL = "INSTRUCTIONS-SENTINEL-0a19"
REPORT_SENTINEL = "REPORT-SENTINEL-b804"
EXCEPTION_SENTINEL = "EXCEPTION-SENTINEL-5c37"
SCHEMA_SENTINEL = "SCHEMA-SENTINEL-88d1"
QUESTION_SENTINEL = "QUESTION-SENTINEL-1f60"
ANSWER_SENTINEL = "ANSWER-SENTINEL-94e2"
# A registered secret whose value JSON escapes (quote, newline, backslash
# and non-ASCII): raw, ensure_ascii=False-escaped and ensure_ascii=True-
# escaped forms must all be gone from an exported payload.
REDACTED_SECRET = 'päss-"secret"\nsecond\\line'
REDACTED_MARKER = "«redacted:MY_SECRET»"


# --- Minimal configurations ---------------------------------------------------

_V4_TARGET = """\
target:
  kind: github
  repository: example-owner/example-repo
  base-branch: main
  token-env: GITHUB_TOKEN
"""

_V5_TARGET = """\
target:
  code-host:
    kind: github
    repository: example-owner/example-repo
    token-env: GITHUB_TOKEN
  base-branch: main
"""

_MODELS = """\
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
"""

_WORKFLOWS = """\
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

_TRACING_LITERAL = """\
tracing:
  kind: langsmith
  content: none
  api-key-env: LANGSMITH_API_KEY
  url: https://api.smith.langchain.com/
"""

_TRACING_ENV = """\
tracing:
  kind: langsmith
  content: none
  api-key-env: MY_TRACING_KEY
  url-env: LANGSMITH_ENDPOINT
"""


def _v4(tracing: str = "") -> str:
    return "version: 4\n" + _V4_TARGET + _MODELS + tracing + _WORKFLOWS


def _v5(tracing: str = "") -> str:
    return "version: 5\n" + _V5_TARGET + _MODELS + tracing + _WORKFLOWS


def _validate(text: str, tmp_path: Path) -> tuple[Any, list[Any]]:
    source = tmp_path / "workflows.yaml"
    source.write_text(text, encoding="utf-8")
    config, faults = validate_configuration_text(text, source)
    return config, faults


def _faults_at(faults: list[Any], path: str) -> list[str]:
    return [f.detail for f in faults if f.path == path]


# --- Config validation ----------------------------------------------------------


def test_config_validate_accepts_tracing_in_v4_and_v5(tmp_path: Path) -> None:
    config4, faults4 = _validate(_v4(_TRACING_LITERAL), tmp_path)
    assert faults4 == []
    assert config4 is not None
    assert config4.tracing is not None
    assert config4.tracing.kind == "langsmith"
    assert config4.tracing.content == "none"
    assert config4.tracing.api_key_env == "LANGSMITH_API_KEY"
    # The literal is canonicalised (trailing slash dropped).
    assert config4.tracing.url == "https://api.smith.langchain.com"
    assert config4.tracing.url_env is None
    assert config4.tracing.project == "coding-agent"

    config5, faults5 = _validate(_v5(_TRACING_ENV), tmp_path)
    assert faults5 == []
    assert config5 is not None
    assert config5.tracing is not None
    assert config5.tracing.url_env == "LANGSMITH_ENDPOINT"
    assert config5.tracing.url is None


def test_config_validate_refuses_unknown_kind(tmp_path: Path) -> None:
    text = _v4(_TRACING_LITERAL.replace("kind: langsmith", "kind: otlp"))
    config, faults = _validate(text, tmp_path)
    assert config is None
    assert any(
        "unknown tracing kind" in detail
        for detail in _faults_at(faults, "tracing.kind")
    )


def test_config_validate_refuses_unknown_content(tmp_path: Path) -> None:
    text = _v4(_TRACING_LITERAL.replace("content: none", "content: everything"))
    config, faults = _validate(text, tmp_path)
    assert config is None
    assert any(
        "unknown tracing content" in detail
        for detail in _faults_at(faults, "tracing.content")
    )


def test_config_validate_accepts_redacted_and_metadata_content(
    tmp_path: Path,
) -> None:
    redacted, redacted_faults = _validate(
        _v4(_TRACING_LITERAL.replace("content: none", "content: redacted")),
        tmp_path,
    )
    assert redacted_faults == []
    assert redacted is not None
    assert redacted.tracing is not None
    assert redacted.tracing.content == "redacted"
    record = _file_record(redacted, redacted.workflows["implement"])
    tracing_record = record["tracing"]
    assert isinstance(tracing_record, dict)
    assert tracing_record["content"] == "redacted"

    metadata, metadata_faults = _validate(
        _v4(_TRACING_LITERAL.replace("content: none", "content: metadata")),
        tmp_path,
    )
    assert metadata_faults == []
    assert metadata is not None
    assert metadata.tracing is not None
    assert metadata.tracing.content == "metadata"


def test_config_validate_defaults_tracing_content_to_metadata(
    tmp_path: Path,
) -> None:
    text = _v4(_TRACING_LITERAL.replace("  content: none\n", ""))
    config, faults = _validate(text, tmp_path)
    assert faults == []
    assert config is not None
    assert config.tracing is not None
    assert config.tracing.content == "metadata"


def test_config_validate_tracing_project_in_v4_and_v5_and_default(
    tmp_path: Path,
) -> None:
    for make, tracing in (
        (_v4, _TRACING_LITERAL),
        (_v5, _TRACING_LITERAL),
    ):
        custom, faults = _validate(
            make(tracing + "  project: deploy-a\n"), tmp_path
        )
        assert faults == []
        assert custom is not None
        assert custom.tracing is not None
        assert custom.tracing.project == "deploy-a"

        defaulted, default_faults = _validate(make(tracing), tmp_path)
        assert default_faults == []
        assert defaulted is not None
        assert defaulted.tracing is not None
        assert defaulted.tracing.project == "coding-agent"


def test_config_validate_refuses_empty_and_nonstring_tracing_project(
    tmp_path: Path,
) -> None:
    for make in (_v4, _v5):
        for value in ("''", "42"):
            config, faults = _validate(
                make(_TRACING_LITERAL + f"  project: {value}\n"), tmp_path
            )
            assert config is None
            assert _faults_at(faults, "tracing.project"), value


def test_config_validate_refuses_an_inline_key(tmp_path: Path) -> None:
    text = _v4(_TRACING_LITERAL.replace("api-key-env: LANGSMITH_API_KEY", "api-key: ls-inline-secret"))
    config, faults = _validate(text, tmp_path)
    assert config is None
    assert _faults_at(faults, "tracing.api-key")
    assert all("ls-inline-secret" not in f.detail for f in faults)


def test_config_validate_refuses_both_and_neither_url(tmp_path: Path) -> None:
    both = _TRACING_LITERAL + "  url-env: LANGSMITH_ENDPOINT\n"
    config, faults = _validate(_v4(both), tmp_path)
    assert config is None
    assert any(
        "exactly one of 'url' or 'url-env'" in detail
        for detail in _faults_at(faults, "tracing")
    )

    neither = _TRACING_LITERAL.replace(
        "  url: https://api.smith.langchain.com/\n", ""
    )
    config, faults = _validate(_v4(neither), tmp_path)
    assert config is None
    assert any(
        "exactly one of 'url' or 'url-env'" in detail
        for detail in _faults_at(faults, "tracing")
    )


def test_config_validate_refuses_malformed_literal_url(tmp_path: Path) -> None:
    text = _v4(
        _TRACING_LITERAL.replace(
            "url: https://api.smith.langchain.com/",
            "url: https://user@api.smith.langchain.com",
        )
    )
    config, faults = _validate(text, tmp_path)
    assert config is None
    assert _faults_at(faults, "tracing.url")


def test_effective_configuration_pins_tracing_without_the_key(
    tmp_path: Path,
) -> None:
    """The section is pinned by names/address only; absent, no key at all."""
    config, faults = _validate(_v5(_TRACING_ENV), tmp_path)
    assert faults == []
    assert config is not None
    record = _file_record(config, config.workflows["implement"])
    assert record["tracing"] == {
        "kind": "langsmith",
        "content": "none",
        "api_key_env": "MY_TRACING_KEY",
        "url_env": "LANGSMITH_ENDPOINT",
        "project": "coding-agent",
    }

    plain, plain_faults = _validate(_v4(), tmp_path)
    assert plain_faults == []
    assert plain is not None
    assert "tracing" not in _file_record(plain, plain.workflows["implement"])


def test_effective_configuration_pins_tracing_project(tmp_path: Path) -> None:
    """Omitted and explicit default pin alike; a custom project differs."""
    omitted, omitted_faults = _validate(_v4(_TRACING_LITERAL), tmp_path)
    explicit, explicit_faults = _validate(
        _v4(_TRACING_LITERAL + "  project: coding-agent\n"), tmp_path
    )
    custom, custom_faults = _validate(
        _v4(_TRACING_LITERAL + "  project: deploy-a\n"), tmp_path
    )
    assert omitted_faults == explicit_faults == custom_faults == []
    assert omitted is not None and explicit is not None and custom is not None
    omitted_record = _file_record(omitted, omitted.workflows["implement"])
    explicit_record = _file_record(explicit, explicit.workflows["implement"])
    custom_record = _file_record(custom, custom.workflows["implement"])
    assert omitted_record == explicit_record
    assert custom_record != omitted_record
    tracing_record = custom_record["tracing"]
    assert isinstance(tracing_record, dict)
    assert tracing_record["project"] == "deploy-a"


def test_config_validate_without_tracing_is_unchanged(tmp_path: Path) -> None:
    config, faults = _validate(_v4(), tmp_path)
    assert faults == []
    assert config is not None
    assert config.tracing is None


# --- Resolution -----------------------------------------------------------------


def test_resolve_tracing_reads_the_named_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", KEY)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9/")
    settings = TracingSettings(
        kind="langsmith",
        content="none",
        api_key_env="LANGSMITH_API_KEY",
        url=None,
        url_env="LANGSMITH_ENDPOINT",
    )
    resolved = resolve_tracing(settings, os.environ)
    assert resolved.api_key == KEY
    assert resolved.api_url == "http://127.0.0.1:9"
    assert resolved.project == "coding-agent"

    custom = TracingSettings(
        kind="langsmith",
        content="none",
        api_key_env="LANGSMITH_API_KEY",
        url=None,
        url_env="LANGSMITH_ENDPOINT",
        project="deploy-a",
    )
    resolved_custom = resolve_tracing(custom, os.environ)
    assert resolved_custom.project == "deploy-a"


def test_resolve_tracing_refuses_missing_key_and_bad_address_without_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = TracingSettings(
        kind="langsmith",
        content="none",
        api_key_env="MY_TRACING_KEY",
        url=None,
        url_env="LANGSMITH_ENDPOINT",
    )
    monkeypatch.delenv("MY_TRACING_KEY", raising=False)
    with pytest.raises(TracingRefused, match="MY_TRACING_KEY"):
        resolve_tracing(settings, os.environ)

    monkeypatch.setenv("MY_TRACING_KEY", KEY)
    # A malformed address: the message names the variable, never the value.
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://user@bad.example")
    with pytest.raises(TracingRefused) as excinfo:
        resolve_tracing(settings, os.environ)
    assert "LANGSMITH_ENDPOINT" in str(excinfo.value)
    assert "user@" not in str(excinfo.value)
    assert KEY not in str(excinfo.value)

    monkeypatch.delenv("LANGSMITH_ENDPOINT")
    with pytest.raises(TracingRefused, match="LANGSMITH_ENDPOINT"):
        resolve_tracing(settings, os.environ)


def test_canonical_tracing_url_rules() -> None:
    assert canonical_tracing_url("HTTPS://Example.COM:8443/v1/") == (
        "https://example.com:8443/v1"
    )
    for bad in ("ftp://example.com", "https://", "example.com", "https://a.b?q=1"):
        with pytest.raises(ValueError, match="tracing address"):
            canonical_tracing_url(bad)


def _startup_state_with_tracing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[_StartupState, ExitStack]:
    """A startup state through configuration + registry, tracing unresolved."""
    config_path = tmp_path / "workflows.yaml"
    text = _v5(_TRACING_ENV)
    config_path.write_text(text, encoding="utf-8")
    stack = ExitStack()
    state = _StartupState(
        config=config_path,
        workflow="implement",
        state_dir=tmp_path,
        skill_deployment=cast(Any, None),
        toolchain_matrix_path=None,
        ports=cast(Any, None),
        stack=stack,
    )
    _startup_phase_configuration(state, config=config_path, workflow="implement")
    _startup_phase_redaction_registry(state, config=config_path)
    return state, stack


def test_startup_reads_tracing_variables_before_clearing_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The named variables are read, the key registered, then env cleared."""
    monkeypatch.setenv("MY_TRACING_KEY", KEY)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-other-key")
    state, stack = _startup_state_with_tracing(tmp_path, monkeypatch)
    try:
        _startup_phase_tracing(state)
        resolved = state.tracing
        assert resolved is not None
        assert resolved.api_key == KEY
        assert resolved.api_url == "http://127.0.0.1:9"
        # Cleared: the process and any child can no longer read them back.
        assert "MY_TRACING_KEY" not in os.environ
        assert "LANGSMITH_ENDPOINT" not in os.environ
        assert "LANGSMITH_API_KEY" not in os.environ
        # The key is in the redaction registry under its configured name.
        registry = state.early_registry
        assert registry is not None
        redacted = registry.redact(f"key is {KEY}")
        assert KEY not in redacted
        assert "MY_TRACING_KEY" in redacted
    finally:
        stack.close()


def test_startup_refuses_missing_tracing_key_before_any_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MY_TRACING_KEY", raising=False)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")
    state, stack = _startup_state_with_tracing(tmp_path, monkeypatch)
    try:
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_tracing(state)
        assert excinfo.value.phase == "tracing"
        assert "MY_TRACING_KEY" in excinfo.value.message
    finally:
        stack.close()


# --- Fake LangSmith server --------------------------------------------------------


class _FakeLangSmithServer:
    """A local HTTP server recording LangSmith batch-ingest requests."""

    def __init__(self, *, status: int = 200) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self._status = status
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append(
                    (self.command, self.path, dict(self.headers), body)
                )
                payload = b"{}"
                self.send_response(outer._status)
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

    def posts(self) -> list[dict[str, Any]]:
        """The parsed ``post`` runs of every batch request, in order."""
        runs: list[dict[str, Any]] = []
        for _method, path, _headers, body in self.requests:
            assert path == "/runs/batch"
            payload = json.loads(body.decode("utf-8"))
            runs.extend(payload["post"])
        return runs


@pytest.fixture
def fake_langsmith() -> Iterator[_FakeLangSmithServer]:
    server = _FakeLangSmithServer()
    try:
        yield server
    finally:
        server.close()


class _SlowDripServer:
    """A local server that drips its response body one byte at a time.

    One byte every 0.2 s for 6 s: every individual httpx read is well
    inside a 2-second per-operation timeout, so only a total bound on
    the whole request can cut the export off.
    """

    def __init__(self, *, interval: float = 0.2, size: int = 30) -> None:
        self._stop = threading.Event()
        self._interval = interval
        self._size = size
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                payload = b"x" * outer._size
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    for index in range(len(payload)):
                        self.wfile.write(payload[index : index + 1])
                        self.wfile.flush()
                        if outer._stop.wait(outer._interval):
                            break
                except OSError:
                    pass

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle

            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _recorder(
    content: str = "metadata", project: str = "coding-agent"
) -> AttemptTraceRecorder:
    return AttemptTraceRecorder(
        attempt_id="implement#7/1",
        workflow="implement",
        target_repository="example-owner/example-repo",
        input_number=7,
        pinned_model="claude-sonnet-5",
        input_type="issue",
        pinned_provider="anthropic",
        pinned_endpoint="messages",
        content=content,
        project=project,
    )


def _all_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in value.items():
            found.extend(_all_strings(key))
            found.extend(_all_strings(item))
        return found
    if isinstance(value, (list, tuple)):
        found = []
        for item in value:
            found.extend(_all_strings(item))
        return found
    return []


def _assert_secret_absent_everywhere(runs: list[dict[str, Any]]) -> None:
    escaped_forms = (
        REDACTED_SECRET,
        json.dumps(REDACTED_SECRET)[1:-1],
        json.dumps(REDACTED_SECRET, ensure_ascii=False)[1:-1],
    )
    for text in _all_strings(runs):
        for form in escaped_forms:
            assert form not in text


# --- Recorder / exporter ----------------------------------------------------------


def test_export_posts_one_trace_with_allowlisted_runs(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """One Attempt, one trace; fields are allowed by list (ADR 0047)."""
    recorder = _recorder()
    with recorder.activate(), recorder.span(
        "step:work", "chain", {"step_id": "work", "seq": 1}
    ) as step:
            with recorder.span("llm:claude-sonnet-5", "llm") as llm:
                llm.set_token_counts(prompt_tokens=11, completion_tokens=4, total_tokens=15)
            step.set_metadata("result", "done")
            # A field nobody allowlisted is dropped at serialisation.
            step.set_metadata("future_field", "should-not-export")
    recorder.finish_root(outcome="completed")

    ok = export_attempt_trace(
        recorder,
        ResolvedTracing(api_key=KEY, api_url=fake_langsmith.endpoint),
    )
    assert ok is True
    assert len(fake_langsmith.requests) == 1
    _method, _path, headers, _body = fake_langsmith.requests[0]
    assert headers.get("x-api-key") == KEY

    runs = fake_langsmith.posts()
    assert len(runs) == 3
    root, step_run, llm_run = runs
    root_meta = root["extra"]["metadata"]
    assert root["trace_id"] == root["id"]
    assert root_meta["attempt_id"] == "implement#7/1"
    assert root_meta["workflow"] == "implement"
    assert root_meta["target_repository"] == "example-owner/example-repo"
    assert root_meta["input_number"] == 7
    assert root_meta["pinned_model"] == "claude-sonnet-5"
    assert root_meta["outcome"] == "completed"
    assert step_run["parent_run_id"] == root["id"]
    assert step_run["extra"]["metadata"]["step_id"] == "work"
    assert step_run["extra"]["metadata"]["result"] == "done"
    assert llm_run["parent_run_id"] == step_run["id"]
    assert llm_run["outputs"]["prompt_tokens"] == 11
    assert llm_run["outputs"]["completion_tokens"] == 4
    for run in runs:
        assert run["inputs"] == {}
        assert run["session_name"] == "coding-agent"
        assert "should-not-export" not in json.dumps(run)


def test_export_uses_configured_project_for_root_and_child_runs(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    recorder = _recorder(project="deploy-a")
    with (
        recorder.activate(),
        recorder.span("step:work", "chain"),
        recorder.span("llm:claude-sonnet-5", "llm"),
    ):
        pass
    recorder.finish_root(outcome="completed")

    ok = export_attempt_trace(
        recorder,
        ResolvedTracing(
            api_key=KEY, api_url=fake_langsmith.endpoint, project="deploy-a"
        ),
    )
    assert ok is True
    runs = fake_langsmith.posts()
    assert len(runs) == 3
    assert [run["session_name"] for run in runs] == ["deploy-a"] * 3


def test_redacted_export_redacts_project_name_containing_a_secret(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """``session_name`` passes through whole-record redaction (ADR 0048)."""
    registry = SecretRegistry({"MY_SECRET": REDACTED_SECRET})
    recorder = _recorder(
        content="redacted", project=f"deploy-{REDACTED_SECRET}"
    )
    with recorder.activate(), recorder.span("step:work", "chain"):
        pass
    recorder.finish_root(outcome="completed")

    ok = export_attempt_trace(
        recorder,
        ResolvedTracing(
            api_key=KEY,
            api_url=fake_langsmith.endpoint,
            content="redacted",
            project=f"deploy-{REDACTED_SECRET}",
        ),
        redactions=registry,
    )
    assert ok is True
    body = fake_langsmith.requests[0][3].decode("utf-8")
    assert REDACTED_SECRET not in body
    assert json.dumps(REDACTED_SECRET)[1:-1] not in body
    assert json.dumps(REDACTED_SECRET, ensure_ascii=False)[1:-1] not in body
    runs = fake_langsmith.posts()
    _assert_secret_absent_everywhere(runs)
    assert runs
    assert all(REDACTED_MARKER in run["session_name"] for run in runs)


def test_export_llm_run_carries_langsmith_usage_metadata(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """LangSmith reads the split from ``outputs.usage_metadata`` (#1006).

    The flat keys stay, but they alone display as 0/0 in LangSmith; the
    nested object is the shape LangSmith and LangChain use, with
    ``cache_creation`` as the cache-write name. ``extra.metadata`` stays
    scalar-only: no ``usage_metadata`` key there.
    """
    recorder = _recorder()
    with recorder.activate(), recorder.span(
        "step:work", "chain", {"step_id": "work", "seq": 1}
    ), recorder.span("llm:claude-sonnet-5", "llm") as llm:
        llm.set_token_counts(
            prompt_tokens=100,
            completion_tokens=7,
            total_tokens=107,
            cache_read_tokens=40,
            cache_write_tokens=5,
        )
        llm.set_metadata("future_field", "should-not-export")
    recorder.finish_root(outcome="completed")

    assert export_attempt_trace(
        recorder,
        ResolvedTracing(api_key=KEY, api_url=fake_langsmith.endpoint),
    )

    llm_runs = [r for r in fake_langsmith.posts() if r["run_type"] == "llm"]
    assert len(llm_runs) == 1
    llm_run = llm_runs[0]
    assert llm_run["outputs"]["usage_metadata"] == {
        "input_tokens": 100,
        "output_tokens": 7,
        "total_tokens": 107,
        "input_token_details": {"cache_read": 40, "cache_creation": 5},
    }
    # The flat keys are retained unchanged in outputs and metadata.
    assert llm_run["outputs"]["prompt_tokens"] == 100
    assert llm_run["outputs"]["completion_tokens"] == 7
    assert llm_run["outputs"]["total_tokens"] == 107
    assert llm_run["outputs"]["cache_read_tokens"] == 40
    assert llm_run["outputs"]["cache_write_tokens"] == 5
    metadata = llm_run["extra"]["metadata"]
    assert metadata["prompt_tokens"] == 100
    assert metadata["completion_tokens"] == 7
    assert metadata["total_tokens"] == 107
    assert metadata["cache_read_tokens"] == 40
    assert metadata["cache_write_tokens"] == 5
    assert "usage_metadata" not in metadata
    assert "should-not-export" not in json.dumps(llm_run)


def test_export_llm_run_carries_langsmith_usage_metadata_in_redacted_mode(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """Redacted mode keeps the same ``usage_metadata`` beside the response."""
    secret = REDACTED_SECRET
    recorder = _recorder(content="redacted")
    with recorder.activate(), recorder.span(
        "step:work", "chain", {"step_id": "work", "seq": 1}
    ), recorder.span("llm:claude-sonnet-5", "llm") as llm:
        llm.set_token_counts(
            prompt_tokens=100,
            completion_tokens=7,
            total_tokens=107,
            cache_read_tokens=40,
            cache_write_tokens=5,
        )
        llm.set_content_output("response", f"response {secret} end")
    recorder.finish_root(outcome="completed")

    assert export_attempt_trace(
        recorder,
        ResolvedTracing(
            api_key=KEY, api_url=fake_langsmith.endpoint, content="redacted"
        ),
        redactions=SecretRegistry({"MY_SECRET": secret}),
    )

    body = fake_langsmith.requests[0][3].decode("utf-8")
    assert secret not in body
    llm_runs = [r for r in fake_langsmith.posts() if r["run_type"] == "llm"]
    assert len(llm_runs) == 1
    llm_run = llm_runs[0]
    assert llm_run["outputs"]["usage_metadata"] == {
        "input_tokens": 100,
        "output_tokens": 7,
        "total_tokens": 107,
        "input_token_details": {"cache_read": 40, "cache_creation": 5},
    }
    assert llm_run["outputs"]["prompt_tokens"] == 100
    assert llm_run["outputs"]["cache_read_tokens"] == 40
    assert REDACTED_MARKER in json.dumps(
        llm_run["outputs"]["response"], ensure_ascii=False
    )
    assert "usage_metadata" not in llm_run["extra"]["metadata"]


def test_export_llm_run_carries_zero_usage_metadata(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """No reported usage still exports an all-zero ``usage_metadata``."""
    recorder = _recorder()
    with recorder.activate(), recorder.span(
        "step:work", "chain", {"step_id": "work", "seq": 1}
    ), recorder.span("llm:claude-sonnet-5", "llm") as llm:
        llm.set_token_counts(prompt_tokens=0, completion_tokens=0, total_tokens=0)
    recorder.finish_root(outcome="completed")

    assert export_attempt_trace(
        recorder,
        ResolvedTracing(api_key=KEY, api_url=fake_langsmith.endpoint),
    )

    llm_runs = [r for r in fake_langsmith.posts() if r["run_type"] == "llm"]
    assert len(llm_runs) == 1
    assert llm_runs[0]["outputs"]["usage_metadata"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "input_token_details": {"cache_read": 0, "cache_creation": 0},
    }


def test_export_dotted_order_matches_langsmith_format(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """Every exported ``dotted_order`` parses with the SDK's own parser
    (#912): segments are ``%Y%m%dT%H%M%S%fZ`` plus the run id, joined by
    ``.`` from the root down to the run itself."""
    recorder = _recorder()
    with (
        recorder.activate(),
        recorder.span("step:work", "chain"),
        recorder.span("llm:claude-sonnet-5", "llm") as llm,
    ):
        llm.set_token_counts(prompt_tokens=11, completion_tokens=4, total_tokens=15)
    recorder.finish_root(outcome="completed")

    ok = export_attempt_trace(
        recorder,
        ResolvedTracing(api_key=KEY, api_url=fake_langsmith.endpoint),
    )
    assert ok is True

    runs = fake_langsmith.posts()
    assert len(runs) == 3
    by_id: dict[str, dict[str, Any]] = {run["id"]: run for run in runs}
    for run in runs:
        parsed = _parse_dotted_order(run["dotted_order"])
        parsed_ids = [str(parsed_id) for _parsed_time, parsed_id in parsed]
        assert parsed_ids[-1] == run["id"]
        assert parsed_ids[0] == run["trace_id"]
        ancestors: list[str] = []
        parent_id = run["parent_run_id"]
        while parent_id is not None:
            ancestors.append(parent_id)
            parent_id = by_id[parent_id]["parent_run_id"]
        assert parsed_ids[:-1] == list(reversed(ancestors))
        last_time, _last_id = parsed[-1]
        assert last_time.replace(tzinfo=UTC) == datetime.fromisoformat(run["start_time"])


def test_export_failure_only_warns_and_never_logs_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreachable server: warning without the outcome changing, and
    the key absent from the log even in part."""
    recorder = _recorder()
    with recorder.activate(), recorder.span("step:work", "chain"):
        pass
    recorder.finish_root(outcome="failed")
    registry = SecretRegistry({"LANGSMITH_API_KEY": KEY})
    started = time.monotonic()
    ok = export_attempt_trace(
        recorder,
        ResolvedTracing(api_key=KEY, api_url="http://127.0.0.1:9"),
        redactions=registry,
    )
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 5.0
    logged = capsys.readouterr().err
    assert "warning" in logged
    assert KEY not in logged
    for cut in range(4, len(KEY)):
        assert KEY[:cut] not in logged


def test_export_rejected_key_warns_without_side_effects(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 401 from the server is a warning, not an Attempt failure."""
    server = _FakeLangSmithServer(status=401)
    try:
        recorder = _recorder()
        with recorder.activate(), recorder.span("step:work", "chain"):
            pass
        recorder.finish_root(outcome="completed")
        ok = export_attempt_trace(
            recorder, ResolvedTracing(api_key=KEY, api_url=server.endpoint)
        )
    finally:
        server.close()
    assert ok is False
    logged = capsys.readouterr().err
    assert "401" in logged
    assert KEY not in logged


def test_export_process_exits_promptly_with_unreachable_server() -> None:
    """Process exit itself is bounded: no batch thread outlives the run."""
    script = (
        "from coding_agent.provider.tracing import (\n"
        "    AttemptTraceRecorder, ResolvedTracing, export_attempt_trace)\n"
        "r = AttemptTraceRecorder(attempt_id='a#1/1', workflow='w',\n"
        "    target_repository='o/r', input_number=1, pinned_model='m')\n"
        "with r.activate():\n"
        "    with r.span('step:s', 'chain'):\n"
        "        pass\n"
        "r.finish_root(outcome='completed')\n"
        "print(export_attempt_trace(r, ResolvedTracing("
        "api_key='k', api_url='http://127.0.0.1:9')))\n"
    )
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert time.monotonic() - started < 15.0
    assert proc.returncode == 0
    assert proc.stdout.strip().endswith("False")


def test_export_times_out_totally_against_a_slow_drip_server() -> None:
    """One total bound: a byte every 0.2 s cannot stretch the export (#913).

    httpx's per-operation timeout alone would let this server hold the
    POST for its full 6 s; the export must still return ``False`` inside
    3 s with exactly one warning naming ``TimeoutError`` and no key.
    """
    server = _SlowDripServer()
    warnings: list[str] = []
    try:
        recorder = _recorder()
        with recorder.activate(), recorder.span("step:work", "chain"):
            pass
        recorder.finish_root(outcome="completed")
        started = time.monotonic()
        ok = export_attempt_trace(
            recorder,
            ResolvedTracing(api_key=KEY, api_url=server.endpoint),
            warn=warnings.append,
        )
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert ok is False
    assert elapsed < 3.0
    assert len(warnings) == 1
    assert "TimeoutError" in warnings[0]
    assert KEY not in warnings[0]


def test_export_thread_start_failure_warns_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thread that cannot start warns once and returns False (#927)."""
    real_start = threading.Thread.start

    def failing_start(thread: threading.Thread) -> None:
        if thread.name == "langsmith-export":
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", failing_start)
    recorder = _recorder()
    with recorder.activate(), recorder.span("step:work", "chain"):
        pass
    recorder.finish_root(outcome="completed")
    warnings: list[str] = []
    ok = export_attempt_trace(
        recorder,
        ResolvedTracing(api_key=KEY, api_url="http://127.0.0.1:9"),
        warn=warnings.append,
    )
    assert ok is False
    assert warnings == [
        (
            "tracing export to LangSmith failed (RuntimeError); "
            "the Attempt outcome is unaffected"
        )
    ]


def test_export_process_exits_promptly_with_slow_drip_server() -> None:
    """A timed-out export thread is a daemon: process exit does not wait."""
    server = _SlowDripServer()
    try:
        script = (
            "from coding_agent.provider.tracing import (\n"
            "    AttemptTraceRecorder, ResolvedTracing, export_attempt_trace)\n"
            "r = AttemptTraceRecorder(attempt_id='a#1/1', workflow='w',\n"
            "    target_repository='o/r', input_number=1, pinned_model='m')\n"
            "with r.activate():\n"
            "    with r.span('step:s', 'chain'):\n"
            "        pass\n"
            "r.finish_root(outcome='completed')\n"
            "print(export_attempt_trace(r, ResolvedTracing("
            f"api_key={KEY!r}, api_url={server.endpoint!r})))\n"
        )
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert elapsed < 5.0
    assert proc.returncode == 0
    assert proc.stdout.strip().endswith("False")
    assert KEY not in proc.stderr
    assert KEY not in proc.stdout


def test_building_a_model_or_calling_a_tool_does_not_turn_export_off(
    fake_langsmith: _FakeLangSmithServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#887's switch-off calls run, yet the configured export still posts."""
    monkeypatch.setenv("LANGSMITH_API_KEY", KEY)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", fake_langsmith.endpoint)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    settings = TracingSettings(
        kind="langsmith",
        content="none",
        api_key_env="LANGSMITH_API_KEY",
        url=None,
        url_env="LANGSMITH_ENDPOINT",
    )
    resolved = resolve_tracing(settings, os.environ)
    disable_langsmith_tracing()
    assert "LANGSMITH_API_KEY" not in os.environ

    recorder = _recorder()
    with recorder.activate():
        # Both entry points call disable_langsmith_tracing() internally.
        registry = SecretRegistry({})
        invoke_tool_redacted(_sentinel_tool, {}, registry)
        with recorder.span("step:work", "chain"):
            execute_tool_call(
                _call("sentinel_tool", {"q": ARG_SENTINEL}, "c1"),
                index=0,
                tools_by_name={"sentinel_tool": _sentinel_tool},
                registry=registry,
                limit=10_000,
                store=InMemoryArtifactStore(),
            )
    recorder.finish_root(outcome="completed")
    assert export_attempt_trace(recorder, resolved) is True
    assert fake_langsmith.posts()


@tool
def _sentinel_tool(q: str = "") -> str:
    """SCHEMA-SENTINEL-88d1: a tool whose description must never export."""
    _ = q
    return RESULT_SENTINEL


def _call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def test_tool_span_carries_no_arguments_results_schemas_or_errors(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """Sentinels in tool args, result, schema and exception text stay home."""
    recorder = _recorder()
    registry = SecretRegistry({})
    with recorder.activate(), recorder.span("step:work", "chain"):
        execute_tool_call(
            _call("sentinel_tool", {"q": ARG_SENTINEL}, "c1"),
            index=0,
            tools_by_name={"sentinel_tool": _sentinel_tool},
            registry=registry,
            limit=10_000,
            store=InMemoryArtifactStore(),
        )

        @tool
        def _boom(q: str = "") -> str:
            """Raise with a sentinel exception text."""
            raise RuntimeError(EXCEPTION_SENTINEL)

        execute_tool_call(
            _call("boom", {"q": ARG_SENTINEL}, "c2"),
            index=1,
            tools_by_name={"boom": _boom},
            registry=registry,
            limit=10_000,
            store=InMemoryArtifactStore(),
        )
        try:
            with recorder.span("llm:claude-sonnet-5", "llm"):
                raise RuntimeError(EXCEPTION_SENTINEL)
        except RuntimeError:
            pass
    recorder.finish_root(outcome="error")
    assert export_attempt_trace(
        recorder, ResolvedTracing(api_key=KEY, api_url=fake_langsmith.endpoint)
    )

    body = fake_langsmith.requests[0][3].decode("utf-8")
    for sentinel in (ARG_SENTINEL, RESULT_SENTINEL, EXCEPTION_SENTINEL, SCHEMA_SENTINEL):
        assert sentinel not in body
    runs = fake_langsmith.posts()
    tool_runs = [r for r in runs if r["run_type"] == "tool"]
    assert [r["name"] for r in tool_runs] == ["tool:_sentinel_tool", "tool:_boom"]
    errored = [r for r in runs if r["name"] == "llm:claude-sonnet-5"]
    assert errored and errored[0]["error"] == "RuntimeError"


# --- Full Step Execution through the production executor -------------------------


def _usage(input_tokens: int, output_tokens: int) -> dict[str, object]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def _ai(calls: list[dict[str, object]], *, content: str = "") -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=list(calls),
        usage_metadata=_usage(10, 5),
    )


def _facts() -> StepAttemptFacts:
    return StepAttemptFacts(
        attempt_id="implement#7/1",
        workflow_id="implement",
        input_type="issue",
        input_number=7,
        title=f"Fix {PROMPT_SENTINEL}",
        body=f"Body {PROMPT_SENTINEL}",
        base_revision="abc123",
        current_revision="abc123",
    )


def test_step_execution_trace_hierarchy_and_no_attempt_content(
    tmp_path: Path,
    workspace: Path,
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """Executor → step → llm/tool/subagent spans, sentinels all withheld.

    The scripted conversation: the model writes a sentinel file, spawns
    a Sub-agent (sentinel description/instructions/report), then reports.
    """
    step = WorkflowStep(
        id="process",
        agent=Agent(
            tools=("workspace-read", "workspace-write", "subagents"),
            results={"done": {}},
        ),
        max_executions=1,
        routes={"done": RouteTarget(end="completed")},
    )
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "write_file",
                        {"path": "note.txt", "content": ARG_SENTINEL},
                        "w1",
                    ),
                    _call(
                        "spawn_subagent",
                        {
                            "description": DESCRIPTION_SENTINEL,
                            "instructions": INSTRUCTIONS_SENTINEL,
                        },
                        "s1",
                    ),
                ],
                content=RESPONSE_SENTINEL,
            ),
            _ai(
                [_call("report_subagent", {"report": REPORT_SENTINEL}, "sub-1")],
                content=RESPONSE_SENTINEL,
            ),
            _ai(
                [
                    _call(
                        REPORT_TOOL_NAME,
                        {
                            "result": "done",
                            "payload_json": "{}",
                        },
                        "report-1",
                    )
                ],
                content=RESPONSE_SENTINEL,
            ),
        ],
        response_models=["test-model"] * 3,
    )
    deps = make_agent_step_deps(
        model=model,
        workspace=workspace,
        tmp_path=tmp_path,
        attempt=_facts(),
    )
    executor = ProductionStepExecutor(agent_deps=deps, operation_runner=None)

    recorder = _recorder()
    with recorder.activate():
        outcome = executor.execute(step, 1, "implement#7/1", deps.recording.ledger)
    assert outcome.result == "done"
    recorder.finish_root(outcome="completed")
    assert export_attempt_trace(
        recorder, ResolvedTracing(api_key=KEY, api_url=fake_langsmith.endpoint)
    )

    body = fake_langsmith.requests[0][3].decode("utf-8")
    for sentinel in (
        PROMPT_SENTINEL,
        RESPONSE_SENTINEL,
        ARG_SENTINEL,
        DESCRIPTION_SENTINEL,
        INSTRUCTIONS_SENTINEL,
        REPORT_SENTINEL,
        EXCEPTION_SENTINEL,
    ):
        assert sentinel not in body, sentinel

    all_runs = fake_langsmith.posts()
    runs = {run["name"]: run for run in all_runs}
    root = runs[f"attempt:{recorder.attempt_id}"]
    step_run = runs["step:process"]
    assert step_run["parent_run_id"] == root["id"]
    assert step_run["extra"]["metadata"]["result"] == "done"

    # Keyed by name the llm runs would collapse into one (they share a
    # name), so select them from the full run list.
    llm_runs = [r for r in all_runs if r["run_type"] == "llm"]
    assert llm_runs
    for llm_run in llm_runs:
        assert llm_run["outputs"]["prompt_tokens"] == 10
        assert llm_run["outputs"]["completion_tokens"] == 5
        assert llm_run["outputs"]["usage_metadata"] == {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "input_token_details": {"cache_read": 0, "cache_creation": 0},
        }
    main_llm = llm_runs[0]
    assert main_llm["parent_run_id"] == step_run["id"]

    tool_runs = {r["name"]: r for r in runs.values() if r["run_type"] == "tool"}
    assert tool_runs["tool:write_file"]["parent_run_id"] == step_run["id"]

    subagent_runs = [r for r in all_runs if r["name"] == "subagent"]
    assert len(subagent_runs) == 1
    subagent_run = subagent_runs[0]
    assert subagent_run["parent_run_id"] == step_run["id"]
    nested_llm = [r for r in llm_runs if r["parent_run_id"] == subagent_run["id"]]
    assert nested_llm


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "note.txt").write_text("seed")
    return root


def test_advisor_span_nests_inside_the_step(tmp_path: Path, workspace: Path) -> None:
    """One ask_advisor call: an advisor span holding its model call."""
    step = WorkflowStep(
        id="process",
        agent=Agent(
            tools=("workspace-read", "advisor"),
            results={"done": {}},
            advisor=Advisor(prompt="advisor.md"),
        ),
        max_executions=1,
        routes={"done": RouteTarget(end="completed")},
    )
    model = ScriptedModel(
        [
            _ai([_call("ask_advisor", {"question": QUESTION_SENTINEL}, "ad1")]),
            _ai([_call("report_advice", {"answer": ANSWER_SENTINEL}, "adv-1")]),
            _ai(
                [
                    _call(
                        REPORT_TOOL_NAME,
                        {"result": "done", "payload_json": "{}"},
                        "report-1",
                    )
                ]
            ),
        ],
        response_models=["test-model"] * 3,
    )
    deps = make_agent_step_deps(
        model=model,
        workspace=workspace,
        tmp_path=tmp_path,
        attempt=_facts(),
        prompt_texts={"advisor.md": "Advise well."},
    )
    recorder = _recorder()
    with recorder.activate():
        outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    recorder.finish_root(outcome="completed")
    runs = recorder.run_dicts()
    body = json.dumps(runs)
    assert QUESTION_SENTINEL not in body
    assert ANSWER_SENTINEL not in body
    by_name = {run["name"]: run for run in runs}
    assert "advisor" in by_name
    advisor_run = by_name["advisor"]
    nested = [r for r in runs if r["parent_run_id"] == advisor_run["id"]]
    assert nested
    assert any(r["run_type"] == "llm" for r in nested)
    assert advisor_run["extra"]["metadata"]["origin"] == "advisor"


def test_operation_step_appears_as_a_step(tmp_path: Path) -> None:
    """A Runtime Operation is a step span under the Attempt root."""

    class _FakeExecution:
        result = "published"
        payload: dict[str, object] = {}
        facts: dict[str, object] = {}

    class _FakeRunner:
        def run(
            self, step: WorkflowStep, seq: int, attempt_id: str, ledger: Any
        ) -> _FakeExecution:
            _ = (step, seq, attempt_id, ledger)
            return _FakeExecution()

    step = WorkflowStep(
        id="publish",
        operation="publish-review",
        routes={"published": RouteTarget(end="completed")},
    )
    executor = ProductionStepExecutor(
        agent_deps=None, operation_runner=cast(Any, _FakeRunner())
    )
    recorder = _recorder()
    with recorder.activate():
        outcome = executor.execute(step, 1, "implement#7/1", cast(Any, None))
    assert outcome.result == "published"
    recorder.finish_root(outcome="completed")
    runs = recorder.run_dicts()
    by_name = {run["name"]: run for run in runs}
    root = by_name[f"attempt:{recorder.attempt_id}"]
    step_run = by_name["step:publish"]
    assert step_run["parent_run_id"] == root["id"]
    meta = step_run["extra"]["metadata"]
    assert meta["kind"] == "operation"
    assert meta["operation"] == "publish-review"
    assert meta["result"] == "published"


def test_provider_capability_assertion_is_not_exported() -> None:
    """No recorder is ambient at startup: capability work records nothing."""
    from coding_agent.provider.tracing import current_attempt_recorder

    assert current_attempt_recorder() is None


def test_model_request_span_without_recorder_is_unchanged(tmp_path: Path) -> None:
    """Without activation the seams behave exactly as before (#887)."""
    recorder = _recorder()
    assert recorder.run_dicts()[0]["extra"]["metadata"]["attempt_id"] == (
        "implement#7/1"
    )
    # A bare HumanMessage import guard: prompts never enter a span record.
    _ = HumanMessage(content=PROMPT_SENTINEL)


# --- Redacted content mode (#890) ----------------------------------------------


def test_redacted_step_execution_exports_content_with_only_the_marker(
    tmp_path: Path,
    workspace: Path,
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """Prompt, response, tool argument and tool result leave redacted.

    The registered secret sits in the prompt (the Attempt facts), the
    model response, a tool argument (raw and JSON-escaped) and a tool
    result (the file the first tool wrote, read back by the second).
    In the exported payload only ``«redacted:MY_SECRET»`` remains of it,
    while the surrounding non-secret content is exported.
    """
    secret = REDACTED_SECRET
    registry = SecretRegistry({"MY_SECRET": secret})
    step = WorkflowStep(
        id="process",
        agent=Agent(
            tools=("workspace-read", "workspace-write"),
            results={"done": {}},
        ),
        max_executions=1,
        routes={"done": RouteTarget(end="completed")},
    )
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "write_file",
                        {
                            "path": "note.txt",
                            "content": (
                                f"arg-start {secret} arg-end "
                                f"{json.dumps({'k': secret})}"
                            ),
                        },
                        "w1",
                    )
                ],
                content=f"response-start {secret} response-end",
            ),
            _ai([_call("read_file", {"path": "note.txt"}, "r1")], content="reading"),
            _ai(
                [
                    _call(
                        REPORT_TOOL_NAME,
                        {"result": "done", "payload_json": "{}"},
                        "report-1",
                    )
                ]
            ),
        ],
        response_models=["test-model"] * 3,
    )
    facts = StepAttemptFacts(
        attempt_id="implement#7/1",
        workflow_id="implement",
        input_type="issue",
        input_number=7,
        title=f"Fix {secret}",
        body=f"Body {secret}",
        base_revision="abc123",
        current_revision="abc123",
    )
    deps = make_agent_step_deps(
        model=model,
        workspace=workspace,
        tmp_path=tmp_path,
        attempt=facts,
        redactions=registry,
    )
    executor = ProductionStepExecutor(agent_deps=deps, operation_runner=None)

    recorder = _recorder(content="redacted")
    with recorder.activate():
        outcome = executor.execute(step, 1, "implement#7/1", deps.recording.ledger)
    assert outcome.result == "done"
    recorder.finish_root(outcome="completed")
    assert export_attempt_trace(
        recorder,
        ResolvedTracing(
            api_key=KEY, api_url=fake_langsmith.endpoint, content="redacted"
        ),
        redactions=registry,
    )

    body = fake_langsmith.requests[0][3].decode("utf-8")
    assert REDACTED_SECRET not in body
    assert json.dumps(REDACTED_SECRET)[1:-1] not in body
    runs = fake_langsmith.posts()
    _assert_secret_absent_everywhere(runs)

    llm_runs = [r for r in runs if r["run_type"] == "llm"]
    assert llm_runs
    first_llm = llm_runs[0]
    # Prompt (inputs) and response (outputs) are exported, redacted.
    assert REDACTED_MARKER in json.dumps(first_llm["inputs"], ensure_ascii=False)
    first_outputs = json.dumps(first_llm["outputs"], ensure_ascii=False)
    assert REDACTED_MARKER in first_outputs
    assert "response-start" in first_outputs
    assert "response-end" in first_outputs
    assert first_llm["outputs"]["prompt_tokens"] == 10
    assert first_llm["outputs"]["usage_metadata"] == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "input_token_details": {"cache_read": 0, "cache_creation": 0},
    }

    tool_runs = {r["name"]: r for r in runs if r["run_type"] == "tool"}
    write_run = tool_runs["tool:write_file"]
    write_inputs = json.dumps(write_run["inputs"], ensure_ascii=False)
    assert REDACTED_MARKER in write_inputs
    assert "arg-start" in write_inputs
    assert "note.txt" in write_inputs

    read_run = tool_runs["tool:read_file"]
    read_outputs = json.dumps(read_run["outputs"], ensure_ascii=False)
    assert REDACTED_MARKER in read_outputs
    assert "arg-start" in read_outputs


def test_redacted_export_covers_exception_schema_and_metadata(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """Whole-record redaction: error text, tool schema, metadata, name."""
    secret = REDACTED_SECRET
    registry = SecretRegistry({"MY_SECRET": secret})

    @tool(description=f"schema {secret} text")
    def _leaky(q: str = "") -> str:
        """Raise with the secret in the exception text."""
        _ = q
        raise RuntimeError(f"boom {secret}")

    recorder = _recorder(content="redacted")
    with recorder.activate(), recorder.span(
        "step:work", "chain", {"step_id": f"step-{secret}"}
    ):
        execute_tool_call(
            _call("leaky", {"q": f"arg {secret}"}, "c1"),
            index=0,
            tools_by_name={"leaky": _leaky},
            registry=registry,
            limit=10_000,
            store=InMemoryArtifactStore(),
        )
        try:
            with recorder.span(
                "llm:claude-sonnet-5",
                "llm",
                {"pinned_model": f"model-{secret}"},
            ):
                raise RuntimeError(f"bad {secret} failure")
        except RuntimeError:
            pass
    recorder.finish_root(outcome="error")
    assert export_attempt_trace(
        recorder,
        ResolvedTracing(
            api_key=KEY, api_url=fake_langsmith.endpoint, content="redacted"
        ),
        redactions=registry,
    )

    runs = fake_langsmith.posts()
    _assert_secret_absent_everywhere(runs)

    by_name = {r["name"]: r for r in runs}
    step_run = by_name["step:work"]
    assert REDACTED_MARKER in step_run["extra"]["metadata"]["step_id"]

    tool_run = by_name["tool:_leaky"]
    tool_inputs = json.dumps(tool_run["inputs"], ensure_ascii=False)
    assert REDACTED_MARKER in tool_inputs
    assert "schema" in tool_inputs
    tool_outputs = json.dumps(tool_run["outputs"], ensure_ascii=False)
    assert REDACTED_MARKER in tool_outputs
    assert "boom" in tool_outputs

    llm_run = by_name["llm:claude-sonnet-5"]
    assert REDACTED_MARKER in llm_run["error"]
    assert "bad" in llm_run["error"]
    assert REDACTED_MARKER in llm_run["extra"]["metadata"]["pinned_model"]


def test_redacted_export_drops_a_record_whose_redaction_fails(
    fake_langsmith: _FakeLangSmithServer,
) -> None:
    """A redaction failure drops that record; it is never sent raw."""

    class _ExplodingRegistry(SecretRegistry):
        def redact(self, text: str) -> str:
            if "REDACT-BOOM" in text:
                raise RuntimeError("redaction boom")
            return super().redact(text)

    warnings: list[str] = []
    recorder = _recorder(content="redacted")
    with recorder.activate(), recorder.span("step:work", "chain"):
        with recorder.span("tool:good", "tool") as good:
            good.set_content_output("result", "good-result")
        with recorder.span("tool:bad", "tool") as bad:
            bad.set_content_output("result", "REDACT-BOOM raw")
    recorder.finish_root(outcome="completed")
    assert export_attempt_trace(
        recorder,
        ResolvedTracing(
            api_key=KEY, api_url=fake_langsmith.endpoint, content="redacted"
        ),
        redactions=_ExplodingRegistry({"MY_SECRET": REDACTED_SECRET}),
        warn=warnings.append,
    )

    body = fake_langsmith.requests[0][3].decode("utf-8")
    assert "REDACT-BOOM" not in body
    names = [r["name"] for r in fake_langsmith.posts()]
    assert "tool:good" in names
    assert "tool:bad" not in names
    assert warnings
    assert all("REDACT-BOOM" not in warning for warning in warnings)
