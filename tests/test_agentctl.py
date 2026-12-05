"""``agentctl`` grammar, envelope and exit codes (issue #247).

Contract: agent-operator-contract major 1 at ``06ee46c``, §4, §4.1, §5, §6.
Reference shapes: ``examples/agentctl/`` fixtures at that revision.

These tests call the entry point in-process with argv and assert only
stdout and the exit code.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from coding_agent import agentctl


def run_call(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = agentctl.main(argv)
    captured = capsys.readouterr()
    assert captured.err == ""
    return code, captured.out


def parse_envelope(stdout: str) -> dict[str, Any]:
    assert stdout.endswith("\n")
    assert stdout.count("\n") == 1
    envelope: dict[str, Any] = json.loads(stdout)
    return envelope


def test_without_contract_answers_usage(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in ([], ["status"], ["--contract"]):
        code, out = run_call(list(argv), capsys)
        assert code == 2
        envelope = parse_envelope(out)
        assert envelope["contract"] == "1.4"
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == "usage"


def test_contract_mismatch_executes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_call(["--contract", "2", "status"], capsys)
    assert code == 4
    assert out == (
        '{"contract":"1.4","error":{"code":"contract_mismatch",'
        '"details":{"supported":[1]},'
        '"message":"this instance speaks contract major 1",'
        '"retryable":false},"ok":false}\n'
    )
    # Contract is checked first: even a malformed operation still mismatches.
    code2, out2 = run_call(["--contract", "2", "bogus-op", "--bad"], capsys)
    assert code2 == 4
    assert json.loads(out2)["error"]["code"] == "contract_mismatch"


def test_usage_fixture_shape(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run_call(["--contract", "1", "stop", "--after"], capsys)
    assert code == 2
    assert out == (
        '{"contract":"1.4","error":{"code":"usage",'
        '"message":"argument --after: expected one argument",'
        '"retryable":false},"ok":false}\n'
    )


def test_unsupported_fixture_shape(capsys: pytest.CaptureFixture[str]) -> None:
    argv = [
        "--contract",
        "1",
        "handoff",
        "now",
        "--request-id",
        "req-5e6f7a8b9c0d",
        "--expect-repo",
        "example-owner/example-repo",
    ]
    code, out = run_call(argv, capsys)
    assert code == 3
    assert out == (
        '{"contract":"1.4","error":{"code":"unsupported",'
        '"details":{"capability":"operator-handoff"},'
        '"message":"this instance does not advertise operator-handoff",'
        '"request_id":"req-5e6f7a8b9c0d","retryable":false},"ok":false}\n'
    )


def test_agent_unreachable_fixture_shape(capsys: pytest.CaptureFixture[str]) -> None:
    argv = [
        "--contract",
        "1",
        "stop",
        "--request-id",
        "req-1a2b3c4d5e6f",
        "--expect-repo",
        "example-owner/example-repo",
    ]
    code, out = run_call(argv, capsys)
    assert code == 6
    assert out == (
        '{"contract":"1.4","error":{"code":"agent_unreachable",'
        '"message":"cannot reach the agent process; the outcome is unknown, '
        'retry with the same request ID",'
        '"request_id":"req-1a2b3c4d5e6f","retryable":true},"ok":false}\n'
    )


def test_exit_codes_are_distinct_per_outcome() -> None:
    assert agentctl.EXIT_FOR_CODE["rejected"] == 1
    assert agentctl.EXIT_FOR_CODE["repository_mismatch"] == 1
    assert agentctl.EXIT_FOR_CODE["payload_mismatch"] == 1
    assert agentctl.EXIT_FOR_CODE["invalid_argument"] == 1
    assert agentctl.EXIT_FOR_CODE["usage"] == 2
    assert agentctl.EXIT_FOR_CODE["unsupported"] == 3
    assert agentctl.EXIT_FOR_CODE["contract_mismatch"] == 4
    assert agentctl.EXIT_FOR_CODE["not_found"] == 5
    assert agentctl.EXIT_FOR_CODE["agent_unreachable"] == 6
    assert agentctl.EXIT_FOR_CODE["internal"] == 7
    assert agentctl.EXIT_FOR_CODE["unavailable"] == 8
    assert agentctl.RETRYABLE_FOR_CODE["unavailable"] is True
    codes = set(agentctl.EXIT_FOR_CODE.values())
    assert codes == {1, 2, 3, 4, 5, 6, 7, 8}


@pytest.mark.parametrize(
    "argv",
    [
        ["--contract", "1", "handoff", "now", "--request-id", "req-a1", "--expect-repo", "o/r"],
        [
            "--contract",
            "1",
            "recovery",
            "retry",
            "#1/1",
            "--request-id",
            "req-a2",
            "--expect-repo",
            "o/r",
        ],
        [
            "--contract",
            "1",
            "recovery",
            "release",
            "#1/1",
            "--saved-at",
            "/tmp/x",
            "--request-id",
            "req-a3",
            "--expect-repo",
            "o/r",
        ],
        ["--contract", "1", "errors", "reset", "--request-id", "req-a4", "--expect-repo", "o/r"],
    ],
)
def test_unsupported_operations_store_nothing(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = run_call(list(argv), capsys)
    assert code == 3
    envelope = parse_envelope(out)
    assert envelope["error"]["code"] == "unsupported"
    assert "capability" in envelope["error"]["details"]


def test_capability_gating_comes_before_argument_validation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Invalid request-id and repo values still answer unsupported for
    # unadvertised capabilities: capability precedes values, repository
    # and idempotency checks.
    argv = [
        "--contract",
        "1",
        "handoff",
        "now",
        "--request-id",
        "bad id!",
        "--expect-repo",
        "not-a-repo",
    ]
    code, out = run_call(argv, capsys)
    assert code == 3
    assert parse_envelope(out)["error"]["code"] == "unsupported"

    # ``stop --after`` is advertised, so ``--after 0`` answers
    # invalid_argument, not unsupported.
    argv2 = [
        "--contract",
        "1",
        "stop",
        "--after",
        "0",
        "--request-id",
        "req-b1",
        "--expect-repo",
        "o/r",
    ]
    code2, out2 = run_call(argv2, capsys)
    assert code2 == 1
    assert parse_envelope(out2)["error"]["code"] == "invalid_argument"


def test_stop_after_next_issue_and_pool_advertised(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert "pool" in agentctl.ADVERTISED_CAPABILITIES
    assert "stop-after" in agentctl.ADVERTISED_CAPABILITIES
    assert "next-issue" in agentctl.ADVERTISED_CAPABILITIES
    assert "queue" in agentctl.ADVERTISED_CAPABILITIES

    # ``stop --after`` is advertised: without an engine it reaches the
    # unreachable-engine path, not ``unsupported``.
    code, out = run_call(
        [
            "--contract",
            "1",
            "stop",
            "--after",
            "3",
            "--request-id",
            "req-c1",
            "--expect-repo",
            "o/r",
        ],
        capsys,
    )
    assert code == 6
    assert parse_envelope(out)["error"]["code"] == "agent_unreachable"

    # ``next issue`` is advertised: without an engine it answers
    # ``agent_unreachable`` (exit 6), not ``unsupported``.
    code2, out2 = run_call(
        [
            "--contract",
            "1",
            "next",
            "issue",
            "43",
            "--request-id",
            "req-c2",
            "--expect-repo",
            "o/r",
        ],
        capsys,
    )
    assert code2 == 6
    assert parse_envelope(out2)["error"]["code"] == "agent_unreachable"

    # ``pool`` is declaration-only: there is no pool operation.
    code3, out3 = run_call(["--contract", "1", "pool"], capsys)
    assert code3 == 2
    assert parse_envelope(out3)["error"]["code"] == "usage"


def test_same_bad_call_always_fails_same_check(capsys: pytest.CaptureFixture[str]) -> None:
    # Grammar (usage) beats capability: missing ``now`` is usage, not unsupported.
    code, out = run_call(["--contract", "1", "handoff"], capsys)
    assert code == 2
    assert parse_envelope(out)["error"]["code"] == "usage"

    # Values (invalid_argument) beat the engine: a bad request-id never
    # reaches agent_unreachable.
    code2, out2 = run_call(
        ["--contract", "1", "stop", "--request-id", "bad!", "--expect-repo", "o/r"],
        capsys,
    )
    assert code2 == 1
    assert parse_envelope(out2)["error"]["code"] == "invalid_argument"

    code3, out3 = run_call(
        ["--contract", "1", "stop", "--request-id", "req-d1", "--expect-repo", "no-slash"],
        capsys,
    )
    assert code3 == 1
    assert parse_envelope(out3)["error"]["code"] == "invalid_argument"

    # Determinism: repeat the same bad calls.
    for _ in range(2):
        c, o = run_call(["--contract", "1", "handoff"], capsys)
        assert (c, o) == (code, out)


def test_core_operations_without_engine_answer_unreachable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (
        ["--contract", "1", "identity"],
        ["--contract", "1", "status"],
        ["--contract", "1", "command", "req-000000000000"],
        ["--contract", "1", "resume", "--request-id", "req-e1", "--expect-repo", "o/r"],
    ):
        code, out = run_call(list(argv), capsys)
        assert code == 6
        envelope = parse_envelope(out)
        assert envelope["error"]["code"] == "agent_unreachable"
        assert envelope["error"]["retryable"] is True


def test_attempts_list_limit_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    code, out = run_call(["--contract", "1", "attempts", "list", "--limit", "0"], capsys)
    assert code == 1
    assert parse_envelope(out)["error"]["code"] == "invalid_argument"

    code2, out2 = run_call(
        ["--contract", "1", "attempts", "list", "--limit", "101"], capsys
    )
    assert code2 == 1
    assert parse_envelope(out2)["error"]["code"] == "invalid_argument"

    # A valid limit reads the volume directly: no engine to be unreachable.
    code3, out3 = run_call(
        ["--contract", "1", "attempts", "list", "--limit", "20"], capsys
    )
    assert code3 == 0
    assert parse_envelope(out3)["ok"] is True


def test_image_carries_no_discovery_label() -> None:
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(
        encoding="utf-8"
    )
    for line in dockerfile.splitlines():
        assert not line.strip().startswith("LABEL")
    assert "io.github.lbacik.agent-operator" not in dockerfile
    assert "io.github.lbacik.simple-coding-agent.role" not in dockerfile


# --- queue list (contract 1.3 §4.1, §6.1, §7.7) -------------------------------
#
# ``agentctl --contract 1 queue list [--limit N]`` follows the read check
# order: contract major, then argv grammar (usage), then capability or
# ``--offline`` (unsupported), then ``--limit`` (invalid_argument), and
# only then the tracker read (unavailable). ``status`` keeps its
# no-network rule.


def _queue_envelope(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    engine_reply: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    if engine_reply is not None:
        monkeypatch.setattr(
            agentctl, "_query_engine", lambda _body: dict(engine_reply)
        )
    code = agentctl.main(argv)
    captured = capsys.readouterr()
    assert captured.err == ""
    return code, json.loads(captured.out)


def test_queue_list_offline_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``queue list --offline`` answers ``unsupported`` without a tracker."""
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))

    def _boom(_body: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("offline queue must not reach the engine")

    monkeypatch.setattr(agentctl, "_query_engine", _boom)
    code, out = run_call(["--contract", "1", "--offline", "queue", "list"], capsys)
    assert code == 3
    envelope = parse_envelope(out)
    assert envelope["error"]["code"] == "unsupported"
    assert envelope["error"]["details"] == {"mode": "offline"}


def test_queue_list_usage_beats_capability(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Grammar comes first: a missing ``list`` is usage, not unsupported."""
    code, out = run_call(["--contract", "1", "queue"], capsys)
    assert code == 2
    assert parse_envelope(out)["error"]["code"] == "usage"


def test_queue_list_rejects_bad_limit_before_engine(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Limits outside 1–100 answer ``invalid_argument`` without an engine call."""
    called: list[str] = []

    def _boom(_body: dict[str, Any]) -> dict[str, Any]:
        called.append("engine")
        raise AssertionError("engine must not be reached")

    monkeypatch.setattr(agentctl, "_query_engine", _boom)
    for raw in ("0", "101"):
        code, envelope = _queue_envelope(
            monkeypatch, capsys, ["--contract", "1", "queue", "list", "--limit", raw]
        )
        assert code == 1
        assert envelope["error"]["code"] == "invalid_argument"
    assert called == []


def test_queue_list_unavailable_is_retryable_exit_8(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each ``unavailable`` reason exits 8 with ``retryable: true``."""
    for reason in ("tracker_unreachable", "credentials_missing", "rate_limited"):
        code, envelope = _queue_envelope(
            monkeypatch,
            capsys,
            ["--contract", "1", "queue", "list"],
            {"error_code": "unavailable", "reason": reason},
        )
        assert code == 8
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == "unavailable"
        assert envelope["error"]["retryable"] is True
        assert envelope["error"]["details"] == {"reason": reason}


def test_queue_list_success_emits_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A QueueList from the engine is emitted verbatim with contract 1.3."""
    result = {
        "items": [
            {
                "repository": "o/r",
                "kind": "issue",
                "number": 40,
                "lane": "selection",
            }
        ],
        "count": {"value": 1, "unit": "count", "basis": "measured"},
        "complete": True,
        "observed_at": "2026-11-06T08:00:00Z",
    }
    code, envelope = _queue_envelope(
        monkeypatch,
        capsys,
        ["--contract", "1", "queue", "list"],
        {"queue": result},
    )
    assert code == 0
    assert envelope["contract"] == "1.4"
    assert envelope["ok"] is True
    assert envelope["result"] == result
