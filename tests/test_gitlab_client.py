"""GitLab transport timeouts (#970).

Every GitLab request carries a connect and read timeout from the one
transport (``GitLabClient``). A stalled socket — accepted, never
answered — must time out promptly through the real ``requests`` stack,
and a timeout must follow the existing retry classification in
``request_with_retry``.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import requests

from coding_agent.gitlab.client import DEFAULT_TIMEOUT, GitLabClient
from coding_agent.gitlab.errors import GitLabFailure, request_with_retry
from coding_agent.inputs.errors import HostFailure

_TOKEN = "gitlab-token"


class _RecordingSession:
    """A session double recording the kwargs ``GitLabClient`` passes."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.hooks: dict[str, Any] = {"response": []}

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append({"method": method, "url": url, **kwargs})
        return requests.Response()


def _client(session: _RecordingSession, **kwargs: Any) -> GitLabClient:
    return GitLabClient(
        _TOKEN, base_url="https://gitlab.example.test/api/v4", session=session, **kwargs  # type: ignore[arg-type]
    )


def test_default_timeout_reaches_session_request() -> None:
    session = _RecordingSession()
    client = _client(session)
    client.request("GET", "/projects/77")
    assert DEFAULT_TIMEOUT == (10.0, 10.0)
    assert session.calls[0]["timeout"] == (10.0, 10.0)


def test_constructor_timeout_override_reaches_session_request() -> None:
    session = _RecordingSession()
    client = _client(session, timeout=(2.0, 5.0))
    client.request("GET", "/projects/77")
    assert session.calls[0]["timeout"] == (2.0, 5.0)


def test_constructor_timeout_list_is_normalised_to_tuple() -> None:
    session = _RecordingSession()
    client = _client(session, timeout=[1, 2])
    client.request("GET", "/projects/77")
    assert session.calls[0]["timeout"] == (1, 2)
    assert isinstance(session.calls[0]["timeout"], tuple)


def test_scalar_timeout_reaches_session_request() -> None:
    session = _RecordingSession()
    client = _client(session, timeout=3)
    client.request("GET", "/projects/77")
    assert session.calls[0]["timeout"] == 3


def test_per_call_timeout_override_reaches_session_request() -> None:
    session = _RecordingSession()
    client = _client(session, timeout=(2.0, 5.0))
    client.request("GET", "/projects/77", timeout=(1.0, 4.0))
    assert session.calls[0]["timeout"] == (1.0, 4.0)


_INVALID_TIMEOUTS: list[Any] = [
    None,
    (None, 10.0),
    (10.0, None),
    0,
    -1,
    0.0,
    True,
    False,
    float("inf"),
    float("nan"),
    (1.0, 2.0, 3.0),
    (10.0,),
    "10",
    [10.0, "x"],
]


@pytest.mark.parametrize("bad", _INVALID_TIMEOUTS)
def test_invalid_constructor_timeout_rejected_before_any_request(bad: Any) -> None:
    session = _RecordingSession()
    with pytest.raises(ValueError):
        _client(session, timeout=bad)
    assert session.calls == []


@pytest.mark.parametrize("bad", _INVALID_TIMEOUTS)
def test_invalid_per_call_timeout_rejected_before_any_request(bad: Any) -> None:
    session = _RecordingSession()
    client = _client(session)
    with pytest.raises(ValueError):
        client.request("GET", "/projects/77", timeout=bad)
    assert session.calls == []


@contextmanager
def _stalled_server() -> Iterator[tuple[str, list[socket.socket]]]:
    """A socket that accepts and never answers; yields (base_url, accepted)."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.05)
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _addr = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            accepted.append(conn)
            conn.settimeout(0.05)
            while not stop.is_set():
                try:
                    data = conn.recv(4096)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not data:
                    break

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/api/v4", accepted
    finally:
        stop.set()
        thread.join(timeout=2.0)
        for conn in accepted:
            conn.close()
        listener.close()


def test_stalled_socket_times_out_promptly() -> None:
    with _stalled_server() as (base_url, _accepted):
        client = GitLabClient(_TOKEN, base_url=base_url, timeout=(0.2, 0.2))
        started = time.monotonic()
        with pytest.raises(requests.Timeout):
            client.request("GET", "/projects/77")
        assert time.monotonic() - started < 5.0


def test_timed_out_get_retries_then_raises_gitlab_failure_status_zero() -> None:
    with _stalled_server() as (base_url, accepted):
        client = GitLabClient(_TOKEN, base_url=base_url, timeout=(0.2, 0.2))
        with pytest.raises(HostFailure) as excinfo:
            request_with_retry(
                client,
                "GET",
                "/projects/77",
                sleep=lambda _seconds: None,
                initial_backoff_seconds=0.0,
                max_attempts=3,
            )
        assert isinstance(excinfo.value, GitLabFailure)
        assert excinfo.value.status_code == 0
        assert excinfo.value.failure_class == "gitlab"
        assert len(accepted) == 3


def test_timed_out_post_propagates_after_exactly_one_attempt() -> None:
    with _stalled_server() as (base_url, accepted):
        client = GitLabClient(_TOKEN, base_url=base_url, timeout=(0.2, 0.2))
        with pytest.raises(requests.Timeout):
            request_with_retry(
                client,
                "POST",
                "/projects/77/issues/30/notes",
                sleep=lambda _seconds: None,
                initial_backoff_seconds=0.0,
                max_attempts=3,
            )
        assert len(accepted) == 1
