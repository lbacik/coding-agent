"""The fake LiteLLM gateway sidecar for the verb-protocol harness (#816).

The containerised Worker speaks OpenAI Responses to its Model Gateway
(``POST {url}/v1``); this sidecar answers that subset with scripted turns
so the Worker starts and Attempts complete without a real provider:

- a turn binding ``capability_probe`` (the Provider Capability Assertion's
  tool-call probes) is answered with the probe call (``city: paris``). A
  ``--startup-gate-file`` holding ``hold`` keeps these answers back, and with
  them the Worker in ``starting``, until the fixture writes ``proceed`` or its
  timeout expires (#929);
- any other turn is answered with a ``report_step_result`` call reporting
  ``done``, so the Attempt completes without doing any work. A ``--gate-file``
  holding ``hold`` keeps that workflow-step answer (and the active Claim)
  observable until the fixture writes ``proceed`` or its timeout expires;
  the probe never waits on this gate (#867).

Every response carries the LiteLLM identity headers the Worker asserts
(``x-litellm-model-group`` naming the requested model, zero attempted
fallbacks/retries). Nothing else exists: metadata endpoints answer 404,
like the redacted recordings the in-repo gateway tests replay
(``tests/fixtures/gateway/``).

Run: ``python3 fake_litellm.py --port 8081``. Only the standard library is
used, so the sidecar runs from the base image with no install.
"""

from __future__ import annotations

import argparse
import json
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

GATEWAY_VERSION = "conformance-fake-1"
"""The ``x-litellm-version`` the fake reports; recorded, never asserted."""

VALID_EFFORTS = frozenset({"low", "medium", "high"})
"""The efforts the fake gateway accepts, per the redacted recording."""

GATE_HOLD = "hold"
GATE_PROCEED = "proceed"
DEFAULT_GATE_TIMEOUT_S = 25.0
"""How long a held workflow step waits for ``proceed`` before answering anyway (#867)."""

DEFAULT_STARTUP_GATE_TIMEOUT_S = 300.0
"""How long a held startup probe waits for ``proceed`` before answering anyway (#929).

Longer than the suite needs between ``start-container`` and ``release``, and
below the 600 s read timeout of the Worker's model client, so a held probe is
always answered and never fails startup by itself.
"""

GATE_POLL_S = 0.05
"""How often a held answer re-reads its gate file."""


def _gate_blocks(gate_file: Path | None) -> bool:
    """Whether an answer must be held back: the gate says ``hold`` (#867, #929).

    A missing gate file, an unreadable one or one saying ``proceed`` lets the
    answer go at once, so teardown or a crashed harness never hangs the
    Worker; only an explicit ``hold`` keeps the active Claim (or the
    ``starting`` state) observable for the suite's read or control operation.
    """
    if gate_file is None:
        return False
    try:
        content = gate_file.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return content != GATE_PROCEED


def _wait_for_gate(gate_file: Path | None, timeout_s: float) -> None:
    """Hold a response until the fixture lets it proceed (#867, #929)."""
    if gate_file is None:
        return
    deadline = time.monotonic() + timeout_s
    while _gate_blocks(gate_file):
        if time.monotonic() >= deadline:
            return
        time.sleep(GATE_POLL_S)


def _request_effort(body: dict[str, Any]) -> str | None:
    reasoning = body.get("reasoning")
    if not isinstance(reasoning, dict):
        return None
    effort = reasoning.get("effort")
    return effort if isinstance(effort, str) else None


def effort_refusal(body: dict[str, Any]) -> dict[str, Any] | None:
    """The 400 error where the request names an effort no provider honours.

    An absent effort is the provider default and is accepted; only a
    named-but-unknown effort is refused, like the redacted recording.
    """
    effort = _request_effort(body)
    if effort is None or effort in VALID_EFFORTS:
        return None
    return {
        "error": {
            "message": (
                f"Invalid value: {effort!r}. Supported values are: "
                "'low', 'medium', and 'high' for reasoning.effort."
            ),
            "type": "invalid_request_error",
            "param": "reasoning.effort",
            "code": "invalid_value",
        }
    }


def _tool_names(body: dict[str, Any]) -> list[str]:
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    names: list[str] = []
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            names.append(tool["name"])
    return names


def scripted_output(model: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """The Responses ``output`` for one request: probe call or step report."""
    del model  # the model name travels in the body and the headers, not the output
    if "capability_probe" in _tool_names(body):
        return [
            {
                "type": "reasoning",
                "id": f"rs-{secrets.token_hex(4)}",
                "summary": [],
                "encrypted_content": "Y29uZm9ybWFuY2UtcHJvYmU=",
            },
            {
                "type": "function_call",
                "id": f"fc-{secrets.token_hex(4)}",
                "call_id": f"call-{secrets.token_hex(4)}",
                "name": "capability_probe",
                "arguments": json.dumps({"city": "paris"}),
                "status": "completed",
            },
        ]
    return [
        {
            "type": "function_call",
            "id": f"fc-{secrets.token_hex(4)}",
            "call_id": f"call-{secrets.token_hex(4)}",
            "name": "report_step_result",
            "arguments": json.dumps({"result": "done", "payload_json": "{}"}),
            "status": "completed",
        },
    ]


def scripted_response(model: str, body: dict[str, Any]) -> dict[str, Any]:
    """One Responses body answering ``body`` for ``model``."""
    return {
        "id": f"resp-{secrets.token_hex(8)}",
        "object": "response",
        "created_at": int(time.time()),
        "model": model,
        "output": scripted_output(model, body),
        "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20},
    }


def identity_headers(model: str) -> dict[str, str]:
    """The LiteLLM identity headers naming ``model`` as the answering group."""
    return {
        "x-request-id": f"req-{secrets.token_hex(4)}",
        "x-litellm-model-group": model,
        "x-litellm-model-id": "conformance-fake-deployment-1",
        "x-litellm-model-name": model,
        "x-litellm-attempted-fallbacks": "0",
        "x-litellm-attempted-retries": "0",
        "x-litellm-version": GATEWAY_VERSION,
    }


class _Handler(BaseHTTPRequestHandler):
    """Serve ``POST /v1/responses`` and ``GET /healthz``; 404 otherwise."""

    server_version = "ConformanceFakeLiteLLM/1"

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": f"no such endpoint: {self.path}"})

    def do_POST(self) -> None:
        if self.path != "/v1/responses":
            self._send_json(404, {"error": f"no such endpoint: {self.path}"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            self._send_json(400, {"error": "request is not JSON"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "request must be an object"})
            return
        model = body.get("model")
        if not isinstance(model, str) or not model:
            self._send_json(400, {"error": "request needs a model name"})
            return
        refused = effort_refusal(body)
        if refused is not None:
            self._send_json(400, refused)
            return
        server = self.server
        assert isinstance(server, _GatewayServer)
        if "capability_probe" in _tool_names(body):
            _wait_for_gate(server.startup_gate_file, server.startup_gate_timeout)
        else:
            _wait_for_gate(server.gate_file, server.gate_timeout)
        payload = json.dumps(scripted_response(model, body)).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in identity_headers(model).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)


class _GatewayServer(ThreadingHTTPServer):
    """The HTTP server carrying the two gates its handler waits on."""

    def __init__(
        self,
        address: tuple[str, int],
        *,
        gate_file: Path | None,
        gate_timeout: float,
        startup_gate_file: Path | None,
        startup_gate_timeout: float,
    ) -> None:
        super().__init__(address, _Handler)
        self.gate_file = gate_file
        self.gate_timeout = gate_timeout
        self.startup_gate_file = startup_gate_file
        self.startup_gate_timeout = startup_gate_timeout


class FakeLitellmServer:
    """A running fake gateway; ``port`` is the bound port."""

    def __init__(self, server: ThreadingHTTPServer) -> None:
        self._server = server

    @property
    def port(self) -> int:
        address = self._server.server_address
        return int(address[1])

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@contextmanager
def serve(
    *,
    port: int,
    host: str = "127.0.0.1",
    gate_file: Path | None = None,
    gate_timeout: float = DEFAULT_GATE_TIMEOUT_S,
    startup_gate_file: Path | None = None,
    startup_gate_timeout: float = DEFAULT_STARTUP_GATE_TIMEOUT_S,
) -> Iterator[FakeLitellmServer]:
    """Serve the fake gateway in a background thread until the block ends."""
    import threading

    server = _GatewayServer(
        (host, port),
        gate_file=gate_file,
        gate_timeout=gate_timeout,
        startup_gate_file=startup_gate_file,
        startup_gate_timeout=startup_gate_timeout,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield FakeLitellmServer(server)
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake LiteLLM gateway sidecar (#816).")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--gate-file", default=None)
    parser.add_argument("--gate-timeout", type=float, default=DEFAULT_GATE_TIMEOUT_S)
    parser.add_argument("--startup-gate-file", default=None)
    parser.add_argument(
        "--startup-gate-timeout", type=float, default=DEFAULT_STARTUP_GATE_TIMEOUT_S
    )
    args = parser.parse_args(argv)
    server = _GatewayServer(
        (args.host, args.port),
        gate_file=Path(args.gate_file) if args.gate_file else None,
        gate_timeout=args.gate_timeout,
        startup_gate_file=Path(args.startup_gate_file) if args.startup_gate_file else None,
        startup_gate_timeout=args.startup_gate_timeout,
    )
    print(f"fake litellm on {args.host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
