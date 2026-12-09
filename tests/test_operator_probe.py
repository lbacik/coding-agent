"""Probe mode for a stopped Worker's ``queue list`` (issue #800).

Contract: agent-operator-contract major 1 ``v1.3.0`` §3.4, §4.1, §6, §12.2
and §7.7. ``agentctl --contract 1 --probe queue list [--limit N] -- <original
command arguments>`` answers the same QueueList the running Worker would
answer from the same volume and tracker, with no lock, no writes, no model
credentials and no engine.

Seams: ``agentctl.main`` argv/envelopes, ``operator.probe`` argv and queue
helpers, ``inputs.claim.attempt_finished_in_ledger`` with a read-only
ledger, ``inputs.queue.list_eligible_inputs`` with the ``FakeStepTracker``
double, and the conformance ``queue-list`` schema.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from support.fake_step_tracker import FakeStepTracker

from coding_agent import agentctl
from coding_agent.inputs.claim import ClaimConfig, attempt_finished_in_ledger
from coding_agent.inputs.port import LabeledEvent, TrackedInput
from coding_agent.inputs.queue import list_eligible_inputs
from coding_agent.ledger.store import RunLedger
from coding_agent.operator import probe as probe_module
from coding_agent.operator.probe import (
    MissingSeparator,
    ProbeConfigError,
    ProbeUnavailable,
    load_probe_context,
    parse_original_args,
    split_probe_argv,
)

LABEL = "implement"
REPO = "octocat/sandbox"


def _issue(
    *,
    number: int = 42,
    labels: tuple[str, ...] = (LABEL,),
    created_at: str = "2026-10-01T00:00:00Z",
) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=f"Add a greeting {number}",
        body="a body",
        is_open=True,
        labels=labels,
        assignees=(),
        created_at=created_at,
        author_login="human",
        author_id=7,
    )


def _human_event(number: int, label: str = LABEL) -> LabeledEvent:
    return LabeledEvent(
        label=label,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )


def _config(tracker: FakeStepTracker) -> ClaimConfig:
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login=tracker.agent_login,
        agent_id=tracker.agent_id,
    )


def _tracker() -> FakeStepTracker:
    fake = FakeStepTracker()
    fake.inputs[40] = _issue(number=40, created_at="2026-09-01T00:00:00Z")
    fake.inputs[41] = _issue(number=41, created_at="2026-10-01T00:00:00Z")
    fake.labeled_events[(40, LABEL)] = _human_event(40)
    fake.labeled_events[(41, LABEL)] = _human_event(41)
    return fake


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = agentctl.main(argv)
    captured = capsys.readouterr()
    assert captured.err == ""
    return code, json.loads(captured.out)


def _probe_context(
    tracker: FakeStepTracker, ledger_path: Path, state_dir: Path
) -> probe_module.ProbeContext:
    return probe_module.ProbeContext(
        target_repository=REPO,
        claim_config=_config(tracker),
        pickup=None,
        relay=None,
        resume=None,
        tracker_factory=lambda: tracker,
        identity_mode="dedicated",
        state_dir=state_dir,
        ledger_path=ledger_path,
    )


# --- Probe argv ------------------------------------------------------------


def test_split_probe_argv_ends_contract_at_first_standalone_separator() -> None:
    """The first ``--`` where an option would stand ends the contract argv."""
    contract, original = split_probe_argv(
        ["queue", "list", "--limit", "5", "--", "agent", "run", "--config", "w.yaml"]
    )
    assert contract == ["queue", "list", "--limit", "5"]
    assert original == ["agent", "run", "--config", "w.yaml"]


def test_split_probe_argv_keeps_flag_value_separator_as_value() -> None:
    """A ``--`` directly after a flag that consumes a value stays a value."""
    contract, original = split_probe_argv(
        ["queue", "list", "--limit", "--", "--", "agent", "run"]
    )
    assert contract == ["queue", "list", "--limit", "--"]
    assert original == ["agent", "run"]


def test_split_probe_argv_without_separator_raises() -> None:
    """No ``--`` where an option would stand is a grammar failure."""
    with pytest.raises(MissingSeparator):
        split_probe_argv(["queue", "list"])


def test_parse_original_args_needs_config_and_workflow() -> None:
    """The original arguments must carry ``--config`` and ``--workflow``."""
    parsed = parse_original_args(
        ["agent", "run", "--config", "w.yaml", "--workflow", "implement"]
    )
    assert parsed.config == Path("w.yaml")
    assert parsed.workflow == "implement"
    with pytest.raises(ProbeConfigError):
        parse_original_args(["agent", "run", "--workflow", "implement"])
    with pytest.raises(ProbeConfigError):
        parse_original_args(["agent", "run", "--config", "w.yaml"])


# --- Read-only ledger: missing means not finished ---------------------------


def test_attempt_finished_with_missing_record_is_not_finished() -> None:
    """The read-only reader returns ``None`` where the ledger asserts (§12.2)."""

    class _Missing:
        def get_attempt(self, attempt_id: str) -> None:
            return None

        def get_outcome(self, attempt_id: str) -> None:
            return None

    assert attempt_finished_in_ledger(_Missing(), "no-such-attempt") is False


def test_probe_enumeration_treats_unknown_claim_as_in_force(
    tmp_path: Path,
) -> None:
    """A Claim Comment for an attempt the ledger never saw stays in force."""
    from coding_agent.inputs.claim import claim_marker_for

    tracker = _tracker()
    marker = claim_marker_for("implement#40/1")
    tracker.comments.append(
        __import__("coding_agent.inputs.port", fromlist=["InputComment"]).InputComment(
            comment_id=1,
            body=f"claim\n\n{tracker.format_marker(marker)}",
            author_login=tracker.agent_login,
            author_id=tracker.agent_id,
            marker_present=True,
        )
    )
    ledger = RunLedger(tmp_path / "ledger.db")
    online = list_eligible_inputs(
        tracker, tracker, ledger, _config(tracker), identity_mode="dedicated"
    )
    context = _probe_context(tracker, tmp_path / "ledger.db", tmp_path)
    probed = probe_module.enumerate_probe_queue(context, limit=100)
    assert "queue" in probed
    # The fake scopes every input's comments together, so the one in-force
    # Claim Comment holds every candidate in both reads alike.
    assert [entry.number for entry in online.entries] == []
    assert probed["queue"]["items"] == []
    assert probed["queue"]["count"] == {"value": 0, "unit": "count", "basis": "measured"}


def test_probe_enumeration_matches_online_answer(tmp_path: Path) -> None:
    """The Probe answers the same QueueList the running Worker would."""
    from coding_agent.conformance.schemas import validate_result

    tracker = _tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    online = list_eligible_inputs(
        tracker, tracker, ledger, _config(tracker), identity_mode="dedicated"
    )
    context = _probe_context(tracker, tmp_path / "ledger.db", tmp_path)
    probed = probe_module.enumerate_probe_queue(context, limit=100)
    assert "queue" in probed
    queue = probed["queue"]
    assert [(item["number"], item["kind"], item["lane"]) for item in queue["items"]] == [
        (entry.number, entry.kind, entry.lane) for entry in online.entries
    ]
    assert queue["count"] == {"value": online.count, "unit": "count", "basis": "measured"}
    assert queue["complete"] is True
    assert validate_result("queue-list", queue) == []


def test_probe_enumeration_without_ledger_file_matches_empty_ledger(
    tmp_path: Path,
) -> None:
    """A never-started Worker has no ledger file; the Probe reads it as empty."""
    from coding_agent.conformance.schemas import validate_result

    tracker = _tracker()
    online = list_eligible_inputs(
        tracker,
        tracker,
        RunLedger(tmp_path / "online.db"),
        _config(tracker),
        identity_mode="dedicated",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    context = _probe_context(tracker, state_dir / "ledger.db", state_dir)
    probed = probe_module.enumerate_probe_queue(context, limit=100)
    assert "queue" in probed
    queue = probed["queue"]
    assert [(item["number"], item["kind"], item["lane"]) for item in queue["items"]] == [
        (entry.number, entry.kind, entry.lane) for entry in online.entries
    ]
    assert queue["count"]["value"] == online.count > 0
    assert validate_result("queue-list", queue) == []
    assert list(state_dir.iterdir()) == []


def test_probe_enumeration_without_ledger_file_keeps_unknown_claim_in_force(
    tmp_path: Path,
) -> None:
    """A Claim Comment with no ledger record never turns into Demand."""
    from coding_agent.inputs.claim import claim_marker_for
    from coding_agent.inputs.port import InputComment

    tracker = _tracker()
    marker = claim_marker_for("implement#40/1")
    tracker.comments.append(
        InputComment(
            comment_id=1,
            body=f"claim\n\n{tracker.format_marker(marker)}",
            author_login=tracker.agent_login,
            author_id=tracker.agent_id,
            marker_present=True,
        )
    )
    online = list_eligible_inputs(
        tracker,
        tracker,
        RunLedger(tmp_path / "online.db"),
        _config(tracker),
        identity_mode="dedicated",
    )
    context = _probe_context(tracker, tmp_path / "missing.db", tmp_path)
    probed = probe_module.enumerate_probe_queue(context, limit=100)
    assert [item["number"] for item in probed["queue"]["items"]] == [
        entry.number for entry in online.entries
    ]
    assert probed["queue"]["count"]["value"] == online.count == 0


def test_probe_enumeration_with_corrupt_ledger_is_internal(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.db"
    ledger_path.write_bytes(b"this is not a sqlite database" * 50)
    context = _probe_context(_tracker(), ledger_path, tmp_path)
    assert probe_module.enumerate_probe_queue(context, limit=100) == {
        "error_code": "internal"
    }


def test_probe_end_to_end_on_missing_state_dir_creates_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--probe queue list`` on an empty or absent state dir answers ok."""
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR, ledger_path_for_state

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    tracker = _tracker()
    for state_dir, create in ((tmp_path / "empty", True), (tmp_path / "absent", False)):
        if create:
            state_dir.mkdir()
        context = _probe_context(tracker, ledger_path_for_state(state_dir), state_dir)
        monkeypatch.setattr(probe_module, "load_probe_context", lambda _a, c=context: c)
        code, envelope = _run(
            ["--contract", "1", "--probe", "queue", "list", "--", "agent", "run"],
            capsys,
        )
        assert code == 0
        assert envelope["ok"] is True
        assert envelope["result"]["count"]["value"] == 2
        assert state_dir.exists() is create
        if create:
            assert list(state_dir.iterdir()) == []


# --- Offline identity advertises queue ---------------------------------------


def test_offline_identity_advertises_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Offline ``identity`` lists ``queue`` so a consumer may probe (#800)."""
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    code, envelope = _run(["--contract", "1", "--offline", "identity"], capsys)
    assert code == 0
    assert envelope["ok"] is True
    assert "queue" in envelope["result"]["capabilities"]
    assert envelope["result"]["mode"] == "offline"


# --- Probe check order through agentctl -------------------------------------


def test_probe_and_offline_exclude_each_other(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--probe --offline`` and ``--offline --probe`` answer ``usage``."""
    code, envelope = _run(
        ["--contract", "1", "--probe", "--offline", "queue", "list", "--", "agent"],
        capsys,
    )
    assert code == 2
    assert envelope["error"]["code"] == "usage"
    code, envelope = _run(
        ["--contract", "1", "--offline", "--probe", "queue", "list", "--", "agent"],
        capsys,
    )
    assert code == 2
    assert envelope["error"]["code"] == "usage"


def test_double_dash_without_probe_is_usage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without ``--probe``, ``--`` is ``usage`` unless it is a flag's value."""
    code, envelope = _run(["--contract", "1", "queue", "list", "--", "agent"], capsys)
    assert code == 2
    assert envelope["error"]["code"] == "usage"


def test_double_dash_as_flag_value_is_accepted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``--`` given as a flag's value stays a value (then fails the value)."""
    called: list[str] = []

    def _boom(_body: dict[str, Any]) -> dict[str, Any]:
        called.append("engine")
        raise AssertionError("engine must not be reached")

    monkeypatch.setattr(agentctl, "_query_engine", _boom)
    code, envelope = _run(
        ["--contract", "1", "queue", "list", "--limit", "--"], capsys
    )
    assert code == 1
    assert envelope["error"]["code"] == "invalid_argument"
    assert called == []


def test_probe_requires_separator_and_original_args(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Probe without ``--`` or without original args answers ``usage``."""
    code, envelope = _run(["--contract", "1", "--probe", "queue", "list"], capsys)
    assert code == 2
    assert envelope["error"]["code"] == "usage"
    code, envelope = _run(["--contract", "1", "--probe", "queue", "list", "--"], capsys)
    assert code == 2
    assert envelope["error"]["code"] == "usage"


def test_probe_non_queue_operations_are_unsupported(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--probe status`` and ``--probe identity`` answer ``unsupported``."""
    for argv in (
        ["--contract", "1", "--probe", "status", "--", "agent", "run"],
        ["--contract", "1", "--probe", "identity", "--", "agent", "run"],
        [
            "--contract",
            "1",
            "--probe",
            "stop",
            "--request-id",
            "req-p1",
            "--expect-repo",
            "o/r",
            "--",
            "agent",
            "run",
        ],
    ):
        code, envelope = _run(argv, capsys)
        assert code == 3
        assert envelope["error"]["code"] == "unsupported"
        assert envelope["error"]["details"] == {"mode": "probe"}
    # The stop request id echoes on the unsupported envelope.
    _, envelope = _run(
        [
            "--contract",
            "1",
            "--probe",
            "stop",
            "--request-id",
            "req-p1",
            "--expect-repo",
            "o/r",
            "--",
            "agent",
            "run",
        ],
        capsys,
    )
    assert envelope["error"].get("request_id") == "req-p1"


def test_probe_queue_without_list_is_usage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--probe queue`` without ``list`` is malformed argv, not a mode."""
    code, envelope = _run(["--contract", "1", "--probe", "queue", "--", "agent"], capsys)
    assert code == 2
    assert envelope["error"]["code"] == "usage"


def test_probe_limit_is_validated_before_state(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bad ``--limit`` answers ``invalid_argument`` without a Probe read."""

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the Probe must not run on a bad limit")

    monkeypatch.setattr(probe_module, "serve_probe_queue", _boom)
    code, envelope = _run(
        ["--contract", "1", "--probe", "queue", "list", "--limit", "0", "--", "agent"],
        capsys,
    )
    assert code == 1
    assert envelope["error"]["code"] == "invalid_argument"


def test_probe_answers_rejected_while_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the volume lock held, ``--probe queue list`` answers ``rejected``."""
    from coding_agent.operator import offline as offline_reader
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    monkeypatch.setattr(offline_reader, "instance_running", lambda _state: True)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the Probe must not read while running")

    monkeypatch.setattr(probe_module, "serve_probe_queue", _boom)
    code, envelope = _run(
        ["--contract", "1", "--probe", "queue", "list", "--", "agent", "run"],
        capsys,
    )
    assert code == 1
    assert envelope["error"]["code"] == "rejected"
    assert envelope["error"]["details"] == {"reason": "instance_running"}


def test_probe_missing_tracker_token_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No tracker token answers ``unavailable`` / ``credentials_missing``."""
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "sentinel")
    monkeypatch.delenv("GITHUB_TOKEN")
    code, envelope = _run(
        [
            "--contract",
            "1",
            "--probe",
            "queue",
            "list",
            "--",
            "agent",
            "run",
            "--config",
            "examples/workflows.yaml",
            "--workflow",
            "implement",
        ],
        capsys,
    )
    assert code == 8
    assert envelope["error"]["code"] == "unavailable"
    assert envelope["error"]["details"] == {"reason": "credentials_missing"}
    assert envelope["error"]["retryable"] is True


def test_probe_unreachable_tracker_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unreachable tracker answers ``unavailable``, never a zero count."""
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    monkeypatch.setattr(
        probe_module,
        "serve_probe_queue",
        lambda limit, original: {
            "error_code": "unavailable",
            "reason": "tracker_unreachable",
        },
    )
    code, envelope = _run(
        ["--contract", "1", "--probe", "queue", "list", "--", "agent", "run"],
        capsys,
    )
    assert code == 8
    assert envelope["error"]["code"] == "unavailable"
    assert envelope["error"]["details"] == {"reason": "tracker_unreachable"}


def test_probe_queue_success_matches_online_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Probe read answers the schema-valid QueueList the online read would."""
    from coding_agent.conformance.schemas import validate_result
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    tracker = _tracker()
    ledger = RunLedger(tmp_path / "ledger.db")
    online = list_eligible_inputs(
        tracker, tracker, ledger, _config(tracker), identity_mode="dedicated"
    )
    queue = {
        "items": [
            {
                "repository": REPO,
                "kind": entry.kind,
                "number": entry.number,
                "lane": entry.lane,
            }
            for entry in online.entries
        ],
        "count": {"value": online.count, "unit": "count", "basis": "measured"},
        "complete": online.complete,
        "observed_at": "2026-11-06T08:00:00Z",
    }
    monkeypatch.setattr(
        probe_module, "serve_probe_queue", lambda limit, original: {"queue": queue}
    )

    def _boom(_body: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("a Probe never queries the engine")

    monkeypatch.setattr(agentctl, "_query_engine", _boom)
    code, envelope = _run(
        ["--contract", "1", "--probe", "queue", "list", "--", "agent", "run"],
        capsys,
    )
    assert code == 0
    assert envelope["ok"] is True
    assert envelope["result"] == queue
    assert validate_result("queue-list", envelope["result"]) == []


def test_probe_read_takes_no_lock_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The Probe serves from a read-only tree: no lock file, bytes unchanged."""
    from coding_agent.operator import offline as offline_reader
    from coding_agent.operator.paths import STATE_DIR_ENV_VAR
    from coding_agent.worker.volume import VOLUME_LOCK_FILE_NAME

    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sentinel")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    tracker = _tracker()
    _ledger = RunLedger(tmp_path / "ledger.db")
    context = _probe_context(tracker, tmp_path / "ledger.db", tmp_path)

    def _fake_load(original_args: list[str]) -> probe_module.ProbeContext:
        assert not os.environ.get("ANTHROPIC_API_KEY")
        return context

    monkeypatch.setattr(probe_module, "load_probe_context", _fake_load)
    assert offline_reader.instance_running(tmp_path) is False

    def _snapshot(root: Path) -> dict[str, bytes]:
        data: dict[str, bytes] = {}
        for path in sorted(root.rglob("*")):
            if path.is_file():
                data[str(path.relative_to(root))] = path.read_bytes()
        return data

    before = _snapshot(tmp_path)

    def _boom(_body: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("a Probe never queries the engine")

    monkeypatch.setattr(agentctl, "_query_engine", _boom)
    code, envelope = _run(
        [
            "--contract",
            "1",
            "--probe",
            "queue",
            "list",
            "--",
            "agent",
            "run",
            "--config",
            "w.yaml",
            "--workflow",
            "implement",
        ],
        capsys,
    )
    assert code == 0
    assert envelope["ok"] is True
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / VOLUME_LOCK_FILE_NAME).exists()


def test_load_probe_context_without_token_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slim startup needs only the tracker token: none means unavailable."""
    monkeypatch.setenv("GITHUB_TOKEN", "sentinel")
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(ProbeUnavailable) as excinfo:
        load_probe_context(
            ["agent", "run", "--config", "examples/workflows.yaml", "--workflow", "implement"]
        )
    assert excinfo.value.reason == "credentials_missing"


def test_probe_never_serves_identity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Probe never answers ``identity``, even where the volume is idle."""
    code, envelope = _run(
        ["--contract", "1", "--probe", "identity", "--", "agent", "run"], capsys
    )
    assert code == 3
    assert envelope["error"]["code"] == "unsupported"
    assert envelope["error"]["details"] == {"mode": "probe"}


def test_probe_enumeration_with_directory_at_ledger_path_is_internal(
    tmp_path: Path,
) -> None:
    """Only a *missing* ledger is empty; an unreadable path stays ``internal``."""
    ledger_path = tmp_path / "ledger.db"
    ledger_path.mkdir()
    context = _probe_context(_tracker(), ledger_path, tmp_path)
    assert probe_module.enumerate_probe_queue(context, limit=100) == {
        "error_code": "internal"
    }
