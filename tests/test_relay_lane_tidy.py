"""Relay/Pickup/Claim lane tidy (#723): shared structure, no behaviour change.

The Relay lane shares the Pickup lane's structure: one public priority
helper and one public Claim executor in the Claim lane, one ``LaneConfig``
base for both lane configs, one read-back skeleton with lane callbacks, and
top-level imports now the layering is fixed. Terminal finalisation loads the
pinned Effective Configuration once per path and propagates ledger-fetch
faults instead of silently skipping required Relay work — the one
intentional fault-path correction. Everything else (comment bytes, markers,
labels and ordering, intents/receipts, validation diagnostics, serialised
records, replay behaviour) is unchanged.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn

import pytest
from support.effective_config import full_effective_configuration, make_test_record
from support.fake_step_tracker import FakeStepTracker

from coding_agent.inputs import claim as claim_module
from coding_agent.inputs import pickup as pickup_module
from coding_agent.inputs import relay as relay_module
from coding_agent.inputs.claim import priority_issue_and_request
from coding_agent.inputs.lane import LaneConfig
from coding_agent.inputs.marker import AttemptMarker, format_attempt_marker
from coding_agent.inputs.pickup import PickupConfig
from coding_agent.inputs.port import InputComment, TrackedInput
from coding_agent.inputs.relay import RelayConfig, RelayExclusionReason
from coding_agent.ledger.store import AttemptPin, AttemptRecord, RunLedger
from coding_agent.operator.commands import CommandRecord
from coding_agent.runtime.relay import RelayReason
from coding_agent.runtime.step_finalisation import (
    FinalisationTarget,
    WorkflowEnded,
    finish_attempt,
)
from coding_agent.workflow.effective import (
    effective_relay_entries,
    effective_relay_target,
)
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    InputDecl,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "coding_agent"

NUMBER = 7
SENDER_ATTEMPT = "triage#7/1"
RELAY_LABEL = "triaged"


def _read_module(name: str) -> ast.Module:
    return ast.parse((SRC_ROOT / name).read_text(encoding="utf-8"))


def _function_local_imports(tree: ast.Module) -> list[str]:
    """Every function-local import's absolute module, except TYPE_CHECKING."""
    found: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._type_checking = 0

        def visit_If(self, node: ast.If) -> None:
            test = ast.dump(node.test)
            if "TYPE_CHECKING" in test:
                self._type_checking += 1
                for stmt in node.body:
                    self.visit(stmt)
                self._type_checking -= 1
                for stmt in node.orelse:
                    self.visit(stmt)
            else:
                self.generic_visit(node)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            for child in ast.walk(node):
                if isinstance(child, ast.Import):
                    for alias in child.names:
                        found.append(alias.name)
                elif (
                    isinstance(child, ast.ImportFrom)
                    and child.module
                    and self._type_checking == 0
                ):
                    found.append(child.module)
            # Do not recurse: nested defs are covered by walk.

    Visitor().visit(tree)
    return found


# --- shared lane configuration ------------------------------------------------


def test_lane_configs_share_the_common_base() -> None:
    """Both lanes extend ``LaneConfig`` without breaking construction."""
    assert issubclass(PickupConfig, LaneConfig)
    assert issubclass(RelayConfig, LaneConfig)

    pickup = PickupConfig(workflow_id="implement", pickup_label="resume", limit=2)
    relay = RelayConfig(workflow_id="implement", relay_label=RELAY_LABEL)
    assert pickup.base_branch == relay.base_branch == "main"
    assert pickup.agent_id is None and relay.agent_id is None
    assert pickup.effective_configuration == {}
    assert relay.effective_configuration == {}
    assert relay.prompt_texts == {} and relay.profile_text is None

    # Positional lane construction keeps working.
    assert PickupConfig("implement", "resume", 2).limit == 2
    assert RelayConfig("implement", RELAY_LABEL).relay_label == RELAY_LABEL

    # The pre-tidy positional-or-keyword order survives the shared base:
    # every shared field still accepts a positional value.
    full_pickup = PickupConfig(
        "implement",
        "resume",
        3,
        "bot",
        1001,
        "stable",
        {"k": "v"},
        {"p": "q"},
        {"d": "e"},
        {"c": {}},
        "profile",
        None,
    )
    assert (full_pickup.agent_login, full_pickup.agent_id) == ("bot", 1001)
    assert full_pickup.base_branch == "stable"
    assert full_pickup.effective_configuration == {"k": "v"}
    assert full_pickup.profile_text == "profile"
    assert full_pickup.verify_remote is None
    full_relay = RelayConfig(
        "implement",
        RELAY_LABEL,
        "bot",
        1001,
        "stable",
        {"k": "v"},
        {"p": "q"},
        {"d": "e"},
        {"c": {}},
        "profile",
    )
    assert (full_relay.agent_login, full_relay.agent_id) == ("bot", 1001)
    assert full_relay.base_branch == "stable"
    assert full_relay.effective_configuration == {"k": "v"}
    assert full_relay.profile_text == "profile"

    # Shared fields replace independently of lane fields.
    moved = replace(pickup, agent_id=1001, base_branch="stable")
    assert (moved.agent_id, moved.base_branch) == (1001, "stable")
    assert (moved.pickup_label, moved.limit) == ("resume", 2)
    assert replace(relay, agent_login="bot").agent_login == "bot"
    assert replace(full_pickup, limit=5).limit == 5
    assert replace(full_relay, relay_label="other").relay_label == "other"


# --- one public priority helper, one public executor --------------------------


def test_lanes_share_the_claim_helpers() -> None:
    """Pickup and Relay import the public Claim helpers; no local copies."""
    assert pickup_module.priority_issue_and_request is priority_issue_and_request
    assert relay_module.priority_issue_and_request is priority_issue_and_request
    assert pickup_module.execute_claim is claim_module.execute_claim
    assert relay_module.execute_claim is claim_module.execute_claim
    for module in (pickup_module, relay_module):
        assert not hasattr(module, "_priority_issue_and_request")
        assert not hasattr(module, "_execute_claim")

    for name in ("inputs/pickup.py", "inputs/relay.py"):
        tree = _read_module(name)
        defined = {
            node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        }
        assert "_priority_issue_and_request" not in defined
        assert "_execute_claim" not in defined


def test_priority_issue_and_request_cases() -> None:
    """Priority settlement, booleans, malformed inputs and request ids."""

    def _command(arguments: Mapping[str, Any], request_id: str) -> CommandRecord:
        return CommandRecord(
            request_id=request_id,
            sequence=1,
            kind="next",
            arguments=dict(arguments),
            repository="OWNER/REPO",
            acknowledgement="",
            detail="",
            created_at="2026-11-01T00:00:00Z",
            updated_at="2026-11-01T00:00:00Z",
            payload_digest="digest",
        )

    assert priority_issue_and_request(None) == (None, None)
    assert priority_issue_and_request(9) == (9, None)
    assert priority_issue_and_request(True) == (0, None)
    assert priority_issue_and_request(False) == (0, None)
    assert priority_issue_and_request(
        _command({"issue": 7}, "req-1")
    ) == (7, "req-1")
    assert priority_issue_and_request(
        _command({"issue": "nope"}, "req-2")
    ) == (0, "req-2")
    assert priority_issue_and_request(_command({}, "req-3")) == (0, "req-3")


# --- import layering ----------------------------------------------------------


def test_lane_modules_use_top_level_imports() -> None:
    """No function-local workarounds remain for the claim/pickup/relay cycle."""
    for name in ("inputs/claim.py", "inputs/pickup.py", "inputs/relay.py"):
        locals_ = _function_local_imports(_read_module(name))
        assert f"coding_agent.{name[:-3]}" not in locals_
        if name == "inputs/relay.py":
            assert "coding_agent.inputs.pickup" not in locals_
            assert "coding_agent.inputs.github" not in locals_
        if name == "inputs/pickup.py":
            assert "coding_agent.inputs.relay" not in locals_
    # The orchestration entry point keeps its lazy lane imports by design.
    assert "coding_agent.inputs.pickup" in _function_local_imports(
        _read_module("inputs/claim.py")
    )
    assert "coding_agent.inputs.relay" in _function_local_imports(
        _read_module("inputs/claim.py")
    )
    # The marker formatter is adapter-independent; the adapter re-exports it.
    assert "coding_agent.inputs.marker" in _function_local_imports(
        _read_module("inputs/claim.py")
    )
    import coding_agent.inputs.github as github_module

    assert github_module.format_attempt_marker is format_attempt_marker


def test_lane_import_order_smoke() -> None:
    """Every lane import order resolves without a cycle."""
    orders = [
        "import coding_agent.inputs.relay",
        "import coding_agent.inputs.pickup",
        "import coding_agent.inputs.claim",
        "import coding_agent.inputs.relay, coding_agent.inputs.pickup",
        "import coding_agent.runtime.step_finalisation",
    ]
    for statement in orders:
        completed = subprocess.run(
            [sys.executable, "-c", statement],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert completed.returncode == 0, (statement, completed.stderr)


# --- markers ------------------------------------------------------------------


def test_adapter_marker_matches_the_structured_rendering() -> None:
    """The adapter delegates: marker bytes are identical either way."""
    from coding_agent.github.client import GitHubClient
    from coding_agent.inputs.github import GitHubStepTracker

    tracker = GitHubStepTracker(
        owner="octocat",
        repo="sandbox",
        client=GitHubClient("github_pat_testtoken"),
        agent_login="agent",
        agent_id=1,
    )
    marker = AttemptMarker(
        attempt=SENDER_ATTEMPT, kind="terminal", step="", execution_number=0, ordinal=0
    )
    assert tracker.format_marker(marker) == format_attempt_marker(marker)
    assert "attempt=triage#7/1 kind=terminal step=- n=0 ordinal=0" in tracker.format_marker(
        marker
    )


def test_terminal_relay_marker_default_matches_injection() -> None:
    """``format_marker=None`` falls back to the identical legacy rendering."""
    from support.markers import terminal_marker_text

    from coding_agent.runtime.relay import (
        OriginAuthorisation,
        RelayRecord,
        render_relay_section,
    )

    comments: Sequence[InputComment] = []
    assert (
        relay_module.newest_terminal_relay(
            comments,
            agent_id=None,
            workflow_id="implement",
            relay_label=RELAY_LABEL,
            issue_number=NUMBER,
        )
        is None
    )
    assert (
        relay_module.newest_terminal_relay(
            comments,
            agent_id=None,
            workflow_id="implement",
            relay_label=RELAY_LABEL,
            issue_number=NUMBER,
            format_marker=format_attempt_marker,
        )
        is None
    )

    record = RelayRecord(
        source_attempt=SENDER_ATTEMPT,
        source_workflow="triage",
        target_workflow="implement",
        issue=NUMBER,
        outcome="completed",
        relay_label=RELAY_LABEL,
        origin=OriginAuthorisation(actor="alice", actor_id=42),
    )
    trusted = InputComment(
        comment_id=11,
        body=terminal_marker_text(SENDER_ATTEMPT)
        + "\n"
        + render_relay_section(record),
        author_login="coding-agent",
        author_id=1001,
    )
    default = relay_module.newest_terminal_relay(
        [trusted],
        agent_id=1001,
        workflow_id="implement",
        relay_label=RELAY_LABEL,
        issue_number=NUMBER,
    )
    injected = relay_module.newest_terminal_relay(
        [trusted],
        agent_id=1001,
        workflow_id="implement",
        relay_label=RELAY_LABEL,
        issue_number=NUMBER,
        format_marker=format_attempt_marker,
    )
    assert default is not None and injected is not None
    assert default[0] == injected[0] == record
    assert default[1] == injected[1] == trusted


# --- typed relay entries ------------------------------------------------------


def test_effective_relay_entries_are_typed_and_defensive() -> None:
    """Valid entries parse to ``RelayEntry``; malformed entries read as absent."""
    sender = make_test_record(
        relays={"completed": {"workflow": "implement", "label": RELAY_LABEL}}
    )
    entries = effective_relay_entries(sender)
    assert entries["completed"].workflow == "implement"
    assert entries["completed"].label == RELAY_LABEL
    assert effective_relay_target(sender, "completed") == ("implement", RELAY_LABEL)

    malformed: dict[str, object] = {
        "workflow": {
            "id": "test",
            "relays": {
                "ok": {"workflow": "implement", "label": RELAY_LABEL},
                "no-mapping": "implement",
                "empty-workflow": {"workflow": "", "label": RELAY_LABEL},
                "empty-label": {"workflow": "implement", "label": ""},
                "missing-label": {"workflow": "implement"},
            },
        }
    }
    # A non-string outcome key (untrusted pinned data) reads as absent,
    # matching the old exact-lookup behaviour.
    raw: Any = malformed
    raw["workflow"]["relays"][7] = {"workflow": "implement", "label": RELAY_LABEL}
    assert list(effective_relay_entries(malformed).keys()) == ["ok"]
    assert effective_relay_target(malformed, "no-mapping") is None
    assert effective_relay_target(make_test_record(), "completed") is None
    assert effective_relay_entries({}) == {}


def test_relay_reason_spellings_are_unchanged() -> None:
    """The ``Literal`` aliases name the same emitted reason strings."""
    assert set(RelayExclusionReason.__args__) == {  # type: ignore[attr-defined]
        "relay-label",
        "relay-replaced",
        "relay-undeclared",
        "closed",
        "assigned",
        "blocker",
        "claim",
        "agent-pr",
        "require-all",
        "require-any",
        "exclude",
        "draft",
        "ci-status",
        "ci-status-unavailable",
    }
    assert set(RelayReason.__args__) == {  # type: ignore[attr-defined]
        "relay-label",
        "relay-replaced",
        "relay-undeclared",
    }


# --- terminal finalisation: single load, loud faults --------------------------


def _workflow(
    workflow_id: str,
    label: str,
    *,
    relay_label: str | None = None,
    relays: dict[str, str] | None = None,
    outcomes: dict[str, tuple[str, ...]] | None = None,
) -> Workflow:
    return Workflow(
        id=workflow_id,
        model="sonnet",
        input=InputDecl(type="issue", label=label, relay_label=relay_label),
        ceiling=AttemptCeiling(
            cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5
        ),
        outcomes=outcomes or {},
        relays=relays or {},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="failed"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=Agent(results={"done": {}}),
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )


TRIAGE = _workflow(
    "triage",
    "agent:triage",
    relays={"completed": "implement"},
    outcomes={"completed": ("triage-done",)},
)
IMPLEMENT = _workflow("implement", "ready-for-agent", relay_label=RELAY_LABEL)
ENDED = WorkflowEnded(
    category="completed",
    reason="ended at end completed after result done of step work",
    ending_step="work",
    step_result="done",
    workflow_end="completed",
)


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


def _issue(*labels: str) -> TrackedInput:
    return TrackedInput(
        number=NUMBER,
        input_type="issue",
        title="t",
        body="b",
        is_open=True,
        labels=labels,
        assignees=("coding-agent",),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        merged=False,
    )


def _open(ledger: RunLedger, attempt: str, workflow: Workflow) -> None:
    others = (IMPLEMENT,) if workflow.id == "triage" else (TRIAGE,)
    ledger.open_attempt(
        attempt,
        effective_configuration=full_effective_configuration(
            workflow, other_workflows=others
        ),
    )
    ledger.record_attempt_pin(
        AttemptPin(
            attempt_id=attempt,
            workflow_id=workflow.id,
            input_type="issue",
            input_number=NUMBER,
            title="t",
            body="b",
            fingerprint="f",
            base_revision="a" * 40,
            selection_actor="alice",
            selection_actor_id=42,
            selection_actor_type="User",
            selection_actor_at="2026-11-28T10:00:00Z",
            identity_mode="dedicated",
        )
    )


def _finish(
    tracker: FakeStepTracker, ledger: RunLedger, attempt: str
) -> str:
    finish_attempt(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        attempt_id=attempt,
        target=FinalisationTarget(
            number=NUMBER, input_type="issue", selection_label="agent:triage"
        ),
        decision=ENDED,
        end_labels_for={},
    )
    bodies = [c.body for c in tracker.comments if "kind=terminal" in c.body]
    assert len(bodies) == 1
    return bodies[0]


def test_finalisation_loads_the_pinned_record_once_per_path(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ledger load serves the live path and one serves the replay path."""
    tracker = FakeStepTracker()
    tracker.inputs[NUMBER] = _issue("agent:triage")
    _open(ledger, SENDER_ATTEMPT, TRIAGE)

    loads = 0
    real_get_attempt = ledger.get_attempt

    def _counting(attempt_id: str) -> AttemptRecord:
        nonlocal loads
        loads += 1
        return real_get_attempt(attempt_id)

    monkeypatch.setattr(ledger, "get_attempt", _counting)
    first = _finish(tracker, ledger, SENDER_ATTEMPT)
    assert loads == 1
    assert "triaged" in first

    replayed = _finish(tracker, ledger, SENDER_ATTEMPT)
    assert replayed == first
    assert loads == 2


def test_finalisation_propagates_a_ledger_fetch_fault(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetch fault never silently completes without the required Relay."""

    def _boom(attempt_id: str) -> NoReturn:
        raise RuntimeError("ledger unavailable")

    tracker = FakeStepTracker()
    tracker.inputs[NUMBER] = _issue("agent:triage")
    _open(ledger, SENDER_ATTEMPT, TRIAGE)

    monkeypatch.setattr(ledger, "get_attempt", _boom)
    with pytest.raises(RuntimeError, match="ledger unavailable"):
        _finish(tracker, ledger, SENDER_ATTEMPT)
    assert tracker.comments == []
    # Recovery after the fault finishes the Relay unchanged.
    monkeypatch.undo()
    body = _finish(tracker, ledger, SENDER_ATTEMPT)
    assert "triaged" in body


def test_finalisation_propagates_a_pin_fetch_fault(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin fault never silently skips the required Relay write."""

    def _boom_pin(attempt_id: str) -> NoReturn:
        raise RuntimeError("pin unavailable")

    tracker = FakeStepTracker()
    tracker.inputs[NUMBER] = _issue("agent:triage")
    _open(ledger, SENDER_ATTEMPT, TRIAGE)

    monkeypatch.setattr(ledger, "get_attempt_pin", _boom_pin)
    with pytest.raises(RuntimeError, match="pin unavailable"):
        _finish(tracker, ledger, SENDER_ATTEMPT)


def test_replay_propagates_a_ledger_fetch_fault(
    ledger: RunLedger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay path also refuses to finish through a fetch fault."""
    tracker = FakeStepTracker()
    tracker.inputs[NUMBER] = _issue("agent:triage")
    _open(ledger, SENDER_ATTEMPT, TRIAGE)
    first = _finish(tracker, ledger, SENDER_ATTEMPT)

    def _boom(attempt_id: str) -> NoReturn:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(ledger, "get_attempt", _boom)
    with pytest.raises(RuntimeError, match="ledger unavailable"):
        finish_attempt(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            attempt_id=SENDER_ATTEMPT,
            target=FinalisationTarget(
                number=NUMBER, input_type="issue", selection_label="agent:triage"
            ),
            decision=ENDED,
            end_labels_for={},
        )
    monkeypatch.undo()
    assert _finish(tracker, ledger, SENDER_ATTEMPT) == first
