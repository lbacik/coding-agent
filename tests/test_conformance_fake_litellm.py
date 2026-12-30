"""The fake LiteLLM gateway sidecar, without Docker (issue #816).

``conformance/fake_litellm.py`` is the Model Gateway the verb-protocol
harness points the containerised Worker at: it speaks the OpenAI Responses
API subset the Worker uses (``POST /v1/responses`` only — the adapter never
calls a metadata endpoint) with scripted answers. The Provider Capability
Assertion's probe (a forced ``capability_probe`` tool call) is answered with
the probe call; every agent turn is answered with a ``report_step_result``
call reporting ``done``, so an Attempt completes without doing any work.
Every response carries the LiteLLM identity headers the Worker asserts
(§9.1): the pinned model group and zero attempted fallbacks/retries.

These tests drive the real HTTP server in-process (no Docker): they POST
the wire shapes the adapter sends and assert the scripted answers plus the
identity headers.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

fake_litellm = __import__("sys").modules.get("script_fake_litellm")
if fake_litellm is None:
    from support.scripts import load_script

    fake_litellm = load_script("fake_litellm.py", ROOT / "conformance")


def _post(port: int, body: dict[str, Any]) -> tuple[int, dict[str, str], dict[str, Any]]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/responses",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer test-key"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            return (
                response.status,
                dict(response.headers.items()),
                json.loads(response.read().decode("utf-8")),
            )
    except urllib.error.HTTPError as exc:
        payload: dict[str, Any] = {}
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except ValueError:
            pass
        return exc.code, dict(exc.headers.items()), payload


def test_capability_probe_is_answered_with_the_probe_call() -> None:
    """The forced probe tool is honoured under the pinned effort."""
    with fake_litellm.serve(port=0) as server:
        status, headers, body = _post(
            server.port,
            {
                "model": "conformance",
                "tools": [
                    {
                        "type": "function",
                        "name": "capability_probe",
                        "description": "probe",
                        "parameters": {"type": "object", "properties": {}},
                    }
                ],
            },
        )
    assert status == 200
    calls = [o for o in body["output"] if o.get("type") == "function_call"]
    assert [(c["name"], json.loads(c["arguments"])) for c in calls] == [
        ("capability_probe", {"city": "paris"})
    ]
    assert headers.get("x-litellm-model-group") == "conformance"
    assert headers.get("x-litellm-attempted-fallbacks") == "0"
    assert headers.get("x-litellm-attempted-retries") == "0"


def test_agent_turn_reports_done() -> None:
    """Any other turn ends the step: a ``report_step_result`` call with ``done``."""
    with fake_litellm.serve(port=0) as server:
        status, headers, body = _post(
            server.port,
            {
                "model": "conformance",
                "tools": [
                    {"type": "function", "name": "workspace_read"},
                    {"type": "function", "name": "report_step_result"},
                ],
            },
        )
    assert status == 200
    calls = [o for o in body["output"] if o.get("type") == "function_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "report_step_result"
    assert json.loads(calls[0]["arguments"])["result"] == "done"
    assert body["model"] == "conformance"
    assert headers.get("x-litellm-model-group") == "conformance"


def test_unknown_paths_are_not_found() -> None:
    """Nothing but the Responses API exists; metadata endpoints stay uncalled."""
    with fake_litellm.serve(port=0) as server:
        request = urllib.request.Request(f"http://127.0.0.1:{server.port}/v1/models")
        try:
            urllib.request.urlopen(request)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("expected 404")


def test_invalid_effort_is_refused_like_the_real_gateway() -> None:
    """The capability assertion's invalid-effort leg gets its 400."""
    with fake_litellm.serve(port=0) as server:
        status, _, body = _post(
            server.port,
            {
                "model": "conformance",
                "reasoning": {"effort": "not-an-effort-level"},
                "tools": [{"type": "function", "name": "capability_probe"}],
            },
        )
    assert status == 400
    assert "reasoning.effort" in body["error"]["message"]


def test_real_adapter_passes_capability_against_the_fake() -> None:
    """The Provider Capability Assertion passes over real HTTP to the fake."""
    from coding_agent.provider.capability import (
        CHECK_EFFORT,
        CHECK_TOOL_CALL_AUTO,
        CHECK_TOOL_CALL_FORCED,
        OUTCOME_PASSED,
        assert_provider_capability,
    )
    from coding_agent.provider.pinned_model import PinnedModel, build_chat_model
    from coding_agent.provider.price_table import TokenPrices

    with fake_litellm.serve(port=0) as server:
        pin = PinnedModel(
            provider="litellm",
            model="conformance",
            endpoint="responses",
            effort="medium",
            gateway_url=f"http://127.0.0.1:{server.port}",
            output_cap_tokens=32000,
            context_threshold_tokens=100000,
            context_window_tokens=1000000,
        )
        model = build_chat_model(pin, api_key="test-gateway-key")
        result = assert_provider_capability(
            pin,
            model,
            {pin.key: TokenPrices(input=2.0, output=10.0, cache_read=0.20, cache_write=2.50)},
            max_tokens=32000,
        )
    by_check = {check.check: check for check in result.report.checks}
    assert by_check[CHECK_TOOL_CALL_AUTO].outcome == OUTCOME_PASSED
    assert by_check[CHECK_TOOL_CALL_FORCED].outcome == OUTCOME_PASSED
    assert by_check[CHECK_EFFORT].outcome == OUTCOME_PASSED


def _workflow_body() -> dict[str, Any]:
    return {
        "model": "conformance",
        "tools": [
            {"type": "function", "name": "workspace_read"},
            {"type": "function", "name": "report_step_result"},
        ],
    }


def _probe_body() -> dict[str, Any]:
    return {
        "model": "conformance",
        "tools": [{"type": "function", "name": "capability_probe"}],
    }


def test_workflow_step_waits_for_gate_proceed(tmp_path: Path) -> None:
    """A held workflow step stays active until the fixture lets it proceed (#867)."""
    gate = tmp_path / "model-gate"
    gate.write_text("hold", encoding="utf-8")
    with fake_litellm.serve(port=0, gate_file=gate, gate_timeout=5.0) as server:
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def _call() -> None:
            status, _, body = _post(server.port, _workflow_body())
            outcome["status"] = status
            outcome["body"] = body
            done.set()

        worker = threading.Thread(target=_call, daemon=True)
        worker.start()
        assert done.wait(timeout=0.4) is False, "held workflow step must stay active"
        gate.write_text("proceed", encoding="utf-8")
        assert done.wait(timeout=5.0) is True, "proceed must let the attempt finish"
        worker.join(timeout=5.0)
    assert outcome["status"] == 200
    calls = [o for o in outcome["body"]["output"] if o.get("type") == "function_call"]
    assert len(calls) == 1
    assert calls[0]["name"] == "report_step_result"


def test_probe_answers_immediately_while_gate_holds(tmp_path: Path) -> None:
    """The startup probe never blocks on the workflow-step hold (#867)."""
    gate = tmp_path / "model-gate"
    gate.write_text("hold", encoding="utf-8")
    with fake_litellm.serve(port=0, gate_file=gate, gate_timeout=5.0) as server:
        started = time.monotonic()
        status, _, body = _post(server.port, _probe_body())
        elapsed = time.monotonic() - started
    assert status == 200
    assert elapsed < 2.0, "probe must not wait for the workflow-step gate"
    calls = [o for o in body["output"] if o.get("type") == "function_call"]
    assert [c["name"] for c in calls] == ["capability_probe"]


def test_held_workflow_step_times_out_bounded(tmp_path: Path) -> None:
    """A gate that never opens still answers within its timeout (#867)."""
    gate = tmp_path / "model-gate"
    gate.write_text("hold", encoding="utf-8")
    with fake_litellm.serve(port=0, gate_file=gate, gate_timeout=0.3) as server:
        started = time.monotonic()
        status, _, body = _post(server.port, _workflow_body())
        elapsed = time.monotonic() - started
    assert status == 200
    assert elapsed < 5.0, "a missing proceed must still finish bounded"
    calls = [o for o in body["output"] if o.get("type") == "function_call"]
    assert calls[0]["name"] == "report_step_result"


def test_probe_waits_for_the_startup_gate(tmp_path: Path) -> None:
    """A held startup probe keeps the Worker in ``starting`` until released (#929)."""
    gate = tmp_path / "startup-gate"
    gate.write_text("hold", encoding="utf-8")
    with fake_litellm.serve(
        port=0, startup_gate_file=gate, startup_gate_timeout=5.0
    ) as server:
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def _call() -> None:
            status, _, body = _post(server.port, _probe_body())
            outcome["status"] = status
            outcome["body"] = body
            done.set()

        worker = threading.Thread(target=_call, daemon=True)
        worker.start()
        assert done.wait(timeout=0.4) is False, "a held startup probe must not answer"
        gate.write_text("proceed", encoding="utf-8")
        assert done.wait(timeout=5.0) is True, "proceed must let startup continue"
        worker.join(timeout=5.0)
    assert outcome["status"] == 200
    calls = [o for o in outcome["body"]["output"] if o.get("type") == "function_call"]
    assert [c["name"] for c in calls] == ["capability_probe"]
