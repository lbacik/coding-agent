"""Queue socket timeout: live queue reads outlive the ordinary timeout (#854).

The Worker's queue enumeration has a 20 s budget while the shared socket
timeout was 5 s, so a slow-but-complete queue read timed out into
``agent_unreachable``. The queue path now waits on its own bounded
timeout that covers the enumeration budget inside agentfleet's 30 s
Docker-call timeout; every other operator call keeps the ordinary
timeout.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from coding_agent import agentctl
from coding_agent.operator import paths as operator_paths
from coding_agent.operator import sources


def _partial_queue_reply() -> dict[str, Any]:
    """A valid but incomplete QueueList the producer answers on budget."""
    return {
        "queue": {
            "items": [
                {
                    "repository": "o/r",
                    "kind": "issue",
                    "number": 40,
                    "lane": "selection",
                }
            ],
            "count": {"value": 2, "unit": "count", "basis": "measured"},
            "complete": False,
            "observed_at": "2026-11-06T08:00:00Z",
        }
    }


def _start_delayed_socket_server(
    sock_path: Path,
    replies: list[dict[str, Any]],
    delay_seconds: float,
) -> threading.Thread:
    """Serve each reply in order after ``delay_seconds`` on ``sock_path``."""
    if sock_path.exists():
        sock_path.unlink()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(len(replies))
    server.settimeout(5.0)

    def _serve() -> None:
        try:
            for reply in replies:
                try:
                    conn, _ = server.accept()
                except (TimeoutError, OSError):
                    return
                try:
                    data = b""
                    conn.settimeout(5.0)
                    while not data.endswith(b"\n"):
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    time.sleep(delay_seconds)
                    try:
                        conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
        finally:
            try:
                server.close()
            except OSError:
                pass

    thread = threading.Thread(target=_serve, name="queue-timeout-fake", daemon=True)
    thread.start()
    return thread


def test_queue_timeout_covers_enumeration_budget_within_docker_timeout() -> None:
    """The queue timeout covers the 20 s budget inside the 30 s Docker call."""
    assert sources.ENGINE_TIMEOUT_SECONDS < 20.0
    assert sources.ENGINE_QUEUE_TIMEOUT_SECONDS >= 20.0
    assert sources.ENGINE_QUEUE_TIMEOUT_SECONDS < 30.0
    assert sources.ENGINE_QUEUE_TIMEOUT_SECONDS > sources.ENGINE_TIMEOUT_SECONDS


def test_queue_list_waits_past_ordinary_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A queue reply after the ordinary timeout still reaches agentfleet."""
    monkeypatch.setattr(sources, "ENGINE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(sources, "ENGINE_QUEUE_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(agentctl, "_ENGINE_TIMEOUT_SECONDS", 0.05)
    sock_path = tmp_path / "agent.sock"
    monkeypatch.setenv(operator_paths.OPERATOR_SOCKET_ENV_VAR, str(sock_path))
    queue_reply = _partial_queue_reply()
    status_reply: dict[str, Any] = {"status": {"ok": True}}
    thread = _start_delayed_socket_server(
        sock_path, [queue_reply, status_reply], delay_seconds=0.2
    )
    try:
        # Live socket path: the queue reply arrives after the ordinary
        # 0.05 s timeout but inside the 1.0 s queue timeout.
        reply = sources.query_engine({"op": "queue", "limit": 1})
        assert reply == queue_reply
        # Any other operator call keeps the ordinary timeout and still
        # maps the late reply to unreachable.
        try:
            sources.query_engine({"op": "status"})
        except sources.EngineUnreachable:
            pass
        else:
            raise AssertionError("status must still time out on a slow reply")
    finally:
        thread.join(timeout=5.0)

    # The same delayed partial result flows through ``agentctl queue list``.
    sock_path2 = tmp_path / "agent2.sock"
    monkeypatch.setenv(operator_paths.OPERATOR_SOCKET_ENV_VAR, str(sock_path2))
    server_thread = _start_delayed_socket_server(
        sock_path2, [queue_reply], delay_seconds=0.2
    )
    try:
        code = agentctl.main(["--contract", "1", "queue", "list"])
        captured = capsys.readouterr()
        assert captured.err == ""
        envelope = json.loads(captured.out)
        assert code == 0
        assert envelope["ok"] is True
        assert envelope["result"]["complete"] is False
        assert envelope["result"]["count"]["value"] == 2
    finally:
        server_thread.join(timeout=5.0)
