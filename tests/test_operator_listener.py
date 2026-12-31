"""Control listener: identity and status from a running Worker (issue #248).

Contract: adoption step 4 of the operator contract (#245). An operator can
``docker exec`` into a running Worker and get ``identity`` and a minimal
``status`` back, even while an Attempt is blocked on a model call. Tests
call ``agentctl``'s entry point in-process over a Worker driven through
``supervisor.run_worker`` with the startup externals behind fake worker
ports, the ``FakeStepTracker`` for GitHub and a blocking ``workflow_runner``
stub for the provider.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import init_origin_repo
from support.fake_step_tracker import FakeStepTracker
from support.scripted_model import ScriptedModel
from test_worker_run import _remote_head
from worker_fakes import make_worker_ports

from coding_agent import agentctl
from coding_agent.identity.startup import Identity
from coding_agent.inputs.authorisation import IdentityMode
from coding_agent.inputs.claim import ClaimConfig, ConfirmedClaim, sweep_and_claim
from coding_agent.inputs.port import CodeHostPort, LabeledEvent, TrackedInput
from coding_agent.ledger.store import RunLedger
from coding_agent.operator import listener as operator_listener
from coding_agent.operator.live import LiveView
from coding_agent.operator.paths import (
    OPERATOR_SOCKET_ENV_VAR,
    clear_current_socket,
    get_current_socket,
)
from coding_agent.operator.store import OperatorStore
from coding_agent.runtime.graph.workflow_graph import WorkflowResult
from coding_agent.runtime.shutdown import request_shutdown, reset_shutdown
from coding_agent.worker import supervisor

IDENTITY = Identity(account_id=999, login="coding-agent")

LABEL = "agent:implement"
BODY = "## Acceptance criteria\n- [ ] `greet` returns a greeting\n"

_RUN_CONFIG = """\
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


def _write_run_config(tmp_path: Path, text: str = _RUN_CONFIG) -> Path:
    path = tmp_path / "workflow.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _write_run_matrix(tmp_path: Path) -> Path:
    path = tmp_path / "toolchain-matrix.json"
    path.write_text(
        json.dumps(
            {
                "schema": 2,
                "toolchains": {
                    "python": {
                        "version": "3.13.9",
                        "package_managers": {"uv": {"version": "0.12.8"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def _bare_remote(tmp_path: Path) -> Path:
    from conftest import commit_validation_profile

    src = tmp_path / "origin-src"
    init_origin_repo(src)
    commit_validation_profile(src)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return bare


def _tracker_with_issue() -> FakeStepTracker:
    tracker = FakeStepTracker(agent_login=IDENTITY.login, agent_id=IDENTITY.account_id)
    tracker.inputs[40] = TrackedInput(
        number=40,
        input_type="issue",
        title="Add a greeting",
        body=BODY,
        is_open=True,
        labels=(LABEL,),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
    )
    tracker.labeled_events[(40, LABEL)] = LabeledEvent(
        label=LABEL,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )
    return tracker


def _run_in_background(
    base_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tracker: FakeStepTracker,
    model: ScriptedModel,
    *,
    remote: Path | None = None,
    sleep_seconds: float = 0.05,
    max_sweeps: int | None = 40,
    max_attempts: int | None = None,
    workflow_runner: Callable[..., WorkflowResult] | None = None,
) -> tuple[threading.Thread, dict[str, Any]]:
    """Start ``run_worker`` in a daemon thread; return it and its result slot."""
    clear_current_socket()
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_testtoken")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    fakes = make_worker_ports(
        model=model,
        tracker=tracker,
        repository_url=str(remote) if remote is not None else None,
    )

    slot: dict[str, Any] = {}

    def _target() -> None:
        slot["exit"] = supervisor.run_worker(
            config=_write_run_config(base_dir),
            workflow="implement",
            state_dir=base_dir / "state",
            skill_deployment=supervisor.SkillDeploymentCheck(
                policy=base_dir / "skill-policy.json",
                bundle_dir=base_dir / "bundle",
                home=base_dir / "home",
            ),
            toolchain_matrix_path=_write_run_matrix(base_dir),
            ports=fakes.ports,
            sleep=lambda seconds: time.sleep(sleep_seconds),
            max_sweeps=max_sweeps,
            max_attempts=max_attempts,
            workflow_runner=workflow_runner,
        )

    thread = threading.Thread(target=_target, name="test-worker", daemon=True)
    thread.start()
    return thread, slot


def _stop_idle_worker(thread: threading.Thread) -> None:
    """Stop an idle background Worker as SIGTERM would, then join it.

    Without this the test waits for the Worker to exhaust ``max_sweeps``:
    each idle sweep sleeps the configured poll interval in
    ``POLL_SLEEP_SLICE_SECONDS`` slices and the fake ``sleep`` spends
    ``sleep_seconds`` per slice, so 40 sweeps at a 5s interval cost ~20s
    after the assertions already passed. The flag is process-wide, so it is
    reset once the thread is gone.
    """
    request_shutdown()
    try:
        thread.join(timeout=30.0)
        assert not thread.is_alive(), "Worker did not stop after shutdown"
    finally:
        reset_shutdown()


def _call_agentctl(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    # The background Worker prints progress lines to stdout (``run: worker
    # started ...``, per-Attempt ``run: delivered ...``); drain those before
    # invoking agentctl so only the envelope is parsed. The envelope is the
    # last JSON line agentctl emits.
    capsys.readouterr()
    code = agentctl.main(argv)
    out = capsys.readouterr().out
    assert out.endswith("\n")
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines, f"agentctl emitted no output: {out!r}"
    return code, json.loads(lines[-1])


def _default_socket_for(base_dir: Path) -> Path:
    """The default-layout socket a background Worker on ``base_dir`` binds."""
    return base_dir / "state" / "operator" / "agent.sock"


def _wait_for_socket(
    timeout_seconds: float = 10.0, *, expected: Path | None = None
) -> Path:
    """Wait for this process's background Worker socket.

    The in-process listener records its socket via ``set_current_socket``;
    waiting on ``client_socket_path()`` instead would return the ambient
    production default immediately wherever a live Worker already bound it
    (for example when the suite itself runs inside a Worker), dialling the
    wrong Worker. Poll the in-process socket so the wait below always
    reaches the background Worker this test started. Pass ``expected`` to
    wait for one specific default-layout socket.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if expected is not None:
            current = get_current_socket()
            if expected.exists() and current == expected:
                return expected
            # Fall back to the expected path once bound even if the
            # in-process pointer lags one poll behind the bind.
            if expected.exists():
                return expected
            time.sleep(0.05)
            continue
        current = get_current_socket()
        if current is not None and current.exists():
            return current
        time.sleep(0.05)
    raise AssertionError("operator socket never appeared")


def _calls_besides_intake_polling(tracker: FakeStepTracker) -> list[tuple[str, tuple[object, ...]]]:
    """Tracker calls other than the idle Worker's background Intake sweeps."""
    ignored = {
        "fetch_repository_owner_id",
        "fetch_agent_identity",
        "list_issue_candidates",
        "list_pull_request_candidates",
    }
    return [call for call in list(tracker.calls) if call[0] not in ignored]


def test_identity_from_running_worker(
    short_work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    skills_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``identity`` returns every contracted field from a live Worker."""
    _ = skills_dir
    monkeypatch.delenv(OPERATOR_SOCKET_ENV_VAR, raising=False)
    # Default layout: no env override, so ``state_dir`` lives under the
    # short directory (``tmp_path`` exceeds the ``sun_path`` limit).
    # Drop any in-process socket from an earlier Worker (or the outer
    # Worker when running under one) so ``agentctl`` cannot dial a stale
    # socket before this Worker's listener binds.
    clear_current_socket()
    tracker = FakeStepTracker(agent_login=IDENTITY.login, agent_id=IDENTITY.account_id)
    thread, _ = _run_in_background(
        short_work_dir, monkeypatch, tracker, ScriptedModel([])
    )
    try:
        _wait_for_socket(expected=_default_socket_for(short_work_dir))
        calls_before = _calls_besides_intake_polling(tracker)
        code, envelope = _call_agentctl(["--contract", "1", "identity"], capsys)
        assert code == 0
        assert envelope["contract"] == "1.4"
        assert envelope["ok"] is True
        result = envelope["result"]
        assert result["backend"] == "coding-agent"
        assert result.get("agent_version") or result.get("version")
        assert result["contract"] == {"major": 1, "minor": 4}
        assert (
            result.get("repository") == "example-owner/example-repo"
            or result.get("target_repository") == "example-owner/example-repo"
        )
        assert result["mode"] == "online"
        assert "process_started_at" in result
        assert result["process_started_at"] is not None
        assert str(result["process_started_at"]).endswith("Z")
        assert result["capabilities"] == ["next-issue", "pool", "queue", "stop-after"]
        # No network, git or provider call at the fakes. The Worker's own
        # Intake loop keeps polling in the background and
        # may sweep at any moment during the call, so its polling is not
        # attributed to ``identity``.
        assert _calls_besides_intake_polling(tracker) == calls_before
    finally:
        _stop_idle_worker(thread)


def test_status_idle_with_no_attempt(
    short_work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    skills_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With no Attempt open, ``status`` reports an idle instance, Intake open."""
    _ = skills_dir
    monkeypatch.delenv(OPERATOR_SOCKET_ENV_VAR, raising=False)
    # Default layout (see ``test_identity_from_running_worker``).
    clear_current_socket()
    tracker = FakeStepTracker(agent_login=IDENTITY.login, agent_id=IDENTITY.account_id)
    tracker.inputs.clear()
    thread, _ = _run_in_background(
        short_work_dir, monkeypatch, tracker, ScriptedModel([])
    )
    try:
        _wait_for_socket(expected=_default_socket_for(short_work_dir))
        # The socket binds before the Worker marks readiness: poll until
        # the instance leaves ``starting``/``recovering`` so the assertion
        # does not race startup.
        result: dict[str, Any] = {}
        deadline = time.monotonic() + 10.0
        while True:
            code, envelope = _call_agentctl(["--contract", "1", "status"], capsys)
            assert code == 0
            assert envelope["ok"] is True
            result = envelope["result"]
            if result["instance"]["state"] not in ("starting", "recovering"):
                break
            assert time.monotonic() < deadline, (
                f"status never left starting: {result['instance']['state']!r}"
            )
            time.sleep(0.05)
        assert result["instance"]["state"] == "idle"
        assert result["intake"]["state"] == "open"
        assert "generated_at" in result
        assert str(result["generated_at"]).endswith("Z")
        assert "process_started_at" in result["identity"]
        assert result["identity"]["mode"] == "online"
        assert result["identity"]["contract"] == {"major": 1, "minor": 4}
        assert "identity" in result
        assert "observed_at" in result["instance"]
        assert str(result["instance"]["observed_at"]).endswith("Z")
        assert "observed_at" in result["intake"]
        assert str(result["intake"]["observed_at"]).endswith("Z")
        assert result["intake"]["stop_plan"] is None
        assert result["intake"]["priority"] is None
    finally:
        _stop_idle_worker(thread)


def test_status_active_while_model_blocked(
    short_work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    skills_dir: Path,
    _bare_remote: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``status`` answers quickly as active while an Attempt blocks on a call."""
    _ = skills_dir
    monkeypatch.delenv(OPERATOR_SOCKET_ENV_VAR, raising=False)
    # Default layout (see ``test_identity_from_running_worker``).
    entered = threading.Event()
    release = threading.Event()

    def _blocking_workflow(**kwargs: Any) -> WorkflowResult:
        attempt_id = str(kwargs["attempt_id"])
        ledger: RunLedger = kwargs["ledger"]
        entered.set()
        assert release.wait(timeout=30.0), "workflow wait timed out"
        ledger.record_terminal_outcome(
            attempt_id, outcome="completed", reason="verified-completion"
        )
        return WorkflowResult(
            attempt_id=attempt_id,
            outcome="completed",
            reason="verified-completion",
            ending_step="work",
            step_result="done",
            workflow_end="completed",
        )

    tracker = _tracker_with_issue()
    tracker.base_tip = _remote_head(_bare_remote)
    thread, _ = _run_in_background(
        short_work_dir,
        monkeypatch,
        tracker,
        ScriptedModel([]),
        remote=_bare_remote,
        max_sweeps=None,
        max_attempts=1,
        workflow_runner=_blocking_workflow,
    )
    try:
        assert entered.wait(timeout=30.0), "Attempt never reached the workflow"
        # The Attempt row is unfinished while the workflow blocks.
        calls_at_query = len(tracker.calls)
        started = time.monotonic()
        code, envelope = _call_agentctl(["--contract", "1", "status"], capsys)
        elapsed = time.monotonic() - started
        assert code == 0
        assert envelope["result"]["instance"]["state"] == "active"
        assert envelope["result"]["intake"]["state"] == "open"
        assert elapsed < 3.0
        # Observation made no tracker call.
        assert len(tracker.calls) == calls_at_query
        current = envelope["result"]["current_attempt"]
        assert current is not None
        assert current["attempt_id"] == "implement#40/1"
    finally:
        release.set()
        thread.join(timeout=60.0)


def test_missing_socket_answers_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing socket answers ``agent_unreachable`` (exit 6)."""
    clear_current_socket()
    monkeypatch.setenv(
        OPERATOR_SOCKET_ENV_VAR, str(tmp_path / "no-such-dir" / "agent.sock")
    )
    code, envelope = _call_agentctl(["--contract", "1", "identity"], capsys)
    assert code == 6
    assert envelope["error"]["code"] == "agent_unreachable"
    code2, envelope2 = _call_agentctl(["--contract", "1", "status"], capsys)
    assert code2 == 6
    assert envelope2["error"]["code"] == "agent_unreachable"


def test_malformed_engine_answer_is_internal(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Garbage on the socket answers ``internal`` (exit 7)."""
    clear_current_socket()
    # A raw ``bind`` is subject to the same macOS 104-byte ``sun_path``
    # limit as the Worker socket, so serve from the short directory.
    sock_path = short_socket_dir / "agent.sock"
    stop = threading.Event()
    listening = threading.Event()

    def _serve_garbage() -> None:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(sock_path))
            server.listen(5)
            # The path exists from bind(); a connect before listen() is
            # refused (exit 6), so signal readiness only once listening.
            listening.set()
            server.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                try:
                    try:
                        conn.recv(4096)
                    except OSError:
                        pass
                    conn.sendall(b"not-json\n")
                except OSError:
                    pass
                finally:
                    conn.close()
        finally:
            server.close()

    thread = threading.Thread(target=_serve_garbage, daemon=True)
    thread.start()
    monkeypatch.setenv(OPERATOR_SOCKET_ENV_VAR, str(sock_path))
    try:
        assert listening.wait(timeout=5.0)
        code, envelope = _call_agentctl(["--contract", "1", "status"], capsys)
        assert code == 7
        assert envelope["error"]["code"] == "internal"
    finally:
        stop.set()
        thread.join(timeout=5.0)


def test_socket_permissions_and_no_network_listener(
    short_work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    skills_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The directory is 0700, the socket 0600, served over AF_UNIX only."""
    _ = skills_dir
    _ = capsys
    monkeypatch.delenv(OPERATOR_SOCKET_ENV_VAR, raising=False)
    # Default layout (see ``test_identity_from_running_worker``), so this
    # still asserts 0700/0600 on a really bound default-layout socket.
    clear_current_socket()
    tracker = FakeStepTracker(agent_login=IDENTITY.login, agent_id=IDENTITY.account_id)
    thread, _ = _run_in_background(
        short_work_dir, monkeypatch, tracker, ScriptedModel([])
    )
    try:
        sock = _wait_for_socket(expected=_default_socket_for(short_work_dir))
        directory = sock.parent
        assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(5.0)
            probe.connect(str(sock))
            probe.sendall(b'{"op": "identity"}\n')
            data = b""
            while not data.endswith(b"\n"):
                chunk = probe.recv(4096)
                if not chunk:
                    break
                data += chunk
            payload = json.loads(data.decode("utf-8"))
            assert payload["backend"] == "coding-agent"
        finally:
            probe.close()
    finally:
        _stop_idle_worker(thread)


def test_compose_worker_has_tmpfs_mount() -> None:
    """The Compose ``worker`` gains the tmpfs mount; others are unchanged."""
    compose_path = Path(__file__).resolve().parent.parent / "compose.yaml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    worker = compose["services"]["worker"]
    agent = compose["services"]["agent"]
    validate = compose["services"]["validate"]
    worker_tmpfs = [str(entry) for entry in worker.get("tmpfs", [])]
    entry = _operator_tmpfs_entry(worker)
    options = _tmpfs_options(entry)
    assert options.get("uid") == "1000", entry
    assert options.get("gid") == "1000", entry
    assert options.get("mode") == "0700", entry
    assert any(entry == "/tmp" for entry in worker_tmpfs)
    for service in (agent, validate):
        entries = [str(entry) for entry in service.get("tmpfs", [])]
        assert not any("operator" in item for item in entries), entries
    assert "ports" not in worker
    assert "expose" not in worker


def _compose_services() -> dict[str, Any]:
    """The parsed Compose services mapping."""
    compose_path = Path(__file__).resolve().parent.parent / "compose.yaml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    assert isinstance(services, dict)
    return services


def _operator_tmpfs_entry(worker: dict[str, Any]) -> str:
    """The worker tmpfs entry for the operator socket directory."""
    entries = [str(item) for item in worker.get("tmpfs", [])]
    matches = [item for item in entries if "operator" in item]
    assert len(matches) == 1, entries
    return matches[0]


def _tmpfs_options(entry: str) -> dict[str, str]:
    """The comma options after the tmpfs path (``path:opt=val,...``)."""
    _, _, option_text = entry.partition(":")
    options: dict[str, str] = {}
    for option in option_text.split(","):
        assert option, entry
        name, _, value = option.partition("=")
        assert name and value, entry
        options[name] = value
    return options


def _dockerfile_agent_uid() -> int:
    """The uid the Dockerfile gives the ``agent`` user."""
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(
        encoding="utf-8"
    )
    match = re.search(r"useradd\b[^\n]*?--uid\s+(\d+)", dockerfile)
    assert match is not None, "Dockerfile must pin the agent uid via --uid"
    return int(match.group(1))


def test_compose_operator_tmpfs_matches_dockerfile_agent_uid() -> None:
    """The operator tmpfs uid/gid track the Dockerfile's ``agent`` uid."""
    services = _compose_services()
    worker = services["worker"]
    assert isinstance(worker, dict)
    options = _tmpfs_options(_operator_tmpfs_entry(worker))
    agent_uid = _dockerfile_agent_uid()
    assert options.get("uid") == str(agent_uid), options
    assert options.get("gid") == str(agent_uid), options


def test_listener_refuses_unowned_socket_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory owned by another user refuses startup naming both owners."""
    from datetime import datetime

    from coding_agent.operator.live import LiveView

    socket_path = tmp_path / "operator" / "agent.sock"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    expected_uid = 1000
    actual_uid = 0 if expected_uid != 0 else 1
    assert actual_uid != expected_uid
    directory = socket_path.parent

    real_chmod = os.chmod
    real_stat = os.stat

    def _raise_chmod(
        path: str | os.PathLike[str], mode: int, *args: Any, **kwargs: Any
    ) -> None:
        if str(path) == str(directory):
            raise PermissionError(1, "Operation not permitted", str(directory))
        real_chmod(path, mode, *args, **kwargs)

    class _StatResult:
        st_uid = actual_uid
        st_mode = 0o40755

    def _fake_stat(
        path: str | os.PathLike[str], *args: Any, **kwargs: Any
    ) -> os.stat_result:
        if str(path) == str(directory):
            return _StatResult()  # type: ignore[return-value]
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", _raise_chmod)
    monkeypatch.setattr(os, "stat", _fake_stat)
    monkeypatch.setattr(os, "geteuid", lambda: expected_uid)
    listener = operator_listener.OperatorListener(
        ledger_path=tmp_path / "run-ledger.sqlite3",
        socket_path=socket_path,
        live=LiveView(process_started_at=datetime.now(UTC)),
    )
    with pytest.raises(PermissionError) as excinfo:
        listener.start()
    message = str(excinfo.value)
    assert str(directory) in message
    assert str(expected_uid) in message
    assert str(actual_uid) in message


def test_compose_worker_discovery_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Compose ``worker`` is the one Managed Instance: four discovery labels.

    Contract spec §2.1 (adoption step 4, #245): the labels sit on the managed
    service through the deployment, never as an image ``LABEL``. The instance
    name resolves from ``AGENT_INSTANCE_NAME`` with a safe default, so the
    service is discoverable with nothing set.
    """
    compose_path = Path(__file__).resolve().parent.parent / "compose.yaml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    worker = services["worker"]
    labels = worker.get("labels", {})
    assert isinstance(labels, dict), labels
    assert labels.get("io.github.lbacik.agent-operator.contract") == "1"
    instance = labels.get("io.github.lbacik.agent-operator.instance", "")
    assert isinstance(instance, str), instance
    match = re.fullmatch(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([a-z0-9][a-z0-9-]{0,62})\}",
        instance,
    )
    assert match is not None, instance
    assert labels.get("io.github.lbacik.agent-operator.exec-user") == "agent"
    assert labels.get("io.github.lbacik.agent-operator.backend") == "coding-agent"
    assert worker.get("restart") == "no"
    var_name, default = match.group(1), match.group(2)
    monkeypatch.delenv(var_name, raising=False)
    resolved = os.environ.get(var_name, default)
    assert resolved == default
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", resolved) is not None
    for name in ("agent", "validate"):
        other = services[name].get("labels", {})
        assert not any(
            str(key).startswith("io.github.lbacik.agent-operator.")
            for key in other
        ), (name, other)


# --- ``next issue N`` priority: commit path and Claim boundary (S10) -----------


def _started_at() -> datetime:
    return datetime(2026, 11, 6, 8, 0, 0, tzinfo=UTC)


def _ledger_with_instance(tmp_path: Path) -> tuple[RunLedger, OperatorStore]:
    ledger_path = tmp_path / "run-ledger.sqlite3"
    ledger = RunLedger(ledger_path)
    store = OperatorStore(ledger_path)
    store.write_instance_metadata(
        target_repository="example-owner/example-repo",
        process_started_at=_started_at(),
    )
    return ledger, store


def _claim_config() -> ClaimConfig:
    return ClaimConfig(
        workflow_id="implement",
        input_type="issue",
        selection_label=LABEL,
        base_branch="main",
        agent_login=IDENTITY.login,
        agent_id=IDENTITY.account_id,
        effective_configuration={"workflow": "implement"},
    )


def _tracker_with_two_inputs() -> FakeStepTracker:
    tracker = FakeStepTracker(agent_login=IDENTITY.login, agent_id=IDENTITY.account_id)
    for number, created in ((40, "2026-10-01T00:00:00Z"), (41, "2026-10-02T00:00:00Z")):
        tracker.inputs[number] = TrackedInput(
            number=number,
            input_type="issue",
            title="Add a greeting",
            body=BODY,
            is_open=True,
            labels=(LABEL,),
            assignees=(),
            created_at=created,
            author_login="human",
            author_id=7,
        )
        tracker.labeled_events[(number, LABEL)] = LabeledEvent(
            label=LABEL,
            actor_login="human",
            actor_id=7,
            actor_type="User",
            created_at=created,
        )
    return tracker


def _next_request(request_id: str, issue: int) -> bytes:
    body: dict[str, Any] = {
        "op": "next",
        "request_id": request_id,
        "expect_repo": "example-owner/example-repo",
        "issue": issue,
    }
    return (json.dumps(body) + "\n").encode("utf-8")


def _tracker_factory_for(tracker: FakeStepTracker) -> Callable[[], CodeHostPort]:
    def factory() -> CodeHostPort:
        return tracker

    return factory


def test_next_issue_commits_eligible_and_priority_claims_it(tmp_path: Path) -> None:
    """An eligible ``next`` commits; the priority sweep claims it first."""
    ledger, store = _ledger_with_instance(tmp_path)
    try:
        tracker = _tracker_with_two_inputs()
        live = LiveView(process_started_at=_started_at())
        live.set_ready()
        config = _claim_config()
        mode: IdentityMode = "shared-identity"
        reply = operator_listener._handle_one(
            _next_request("req-next-1", 41),
            ledger_path=ledger.path,
            live=live,
            claim_config=config,
            tracker_factory=_tracker_factory_for(tracker),
            ledger=ledger,
            identity_mode=mode,
        )
        assert reply is not None
        assert reply.get("replayed") is False
        assert reply["command"]["arguments"] == {"issue": 41}
        claimed = sweep_and_claim(tracker, tracker, ledger, config, priority=41)
        assert isinstance(claimed, ConfirmedClaim)
        assert claimed.input_number == 41
        assert claimed.attempt_id == "implement#41/1"
        ledger.record_terminal_outcome(
            claimed.attempt_id, outcome="completed", reason="verified-completion"
        )
        ledger.set_attempt_state(claimed.attempt_id, "finished")
        tracker.remove_label(41, "issue", LABEL)
        tracker.unassign_input(41, "issue")
        following = sweep_and_claim(tracker, tracker, ledger, config)
        assert isinstance(following, ConfirmedClaim)
        assert following.input_number == 40
    finally:
        store.close()
        ledger.close()


def test_next_issue_rejects_definitely_ineligible(tmp_path: Path) -> None:
    """A closed priority input is rejected with its guard reason."""
    ledger, store = _ledger_with_instance(tmp_path)
    try:
        tracker = _tracker_with_two_inputs()
        held = tracker.inputs[41]
        tracker.inputs[41] = TrackedInput(
            number=held.number,
            input_type=held.input_type,
            title=held.title,
            body=held.body,
            is_open=False,
            labels=held.labels,
            assignees=held.assignees,
            created_at=held.created_at,
            author_login=held.author_login,
            author_id=held.author_id,
        )
        live = LiveView(process_started_at=_started_at())
        live.set_ready()
        reply = operator_listener._handle_one(
            _next_request("req-next-closed", 41),
            ledger_path=ledger.path,
            live=live,
            claim_config=_claim_config(),
            tracker_factory=_tracker_factory_for(tracker),
            ledger=ledger,
            identity_mode="shared-identity",
        )
        assert reply is not None
        assert reply["error_code"] == "rejected"
        assert reply["details"] == {"issue": 41, "reason": "closed"}
    finally:
        store.close()
        ledger.close()


def test_next_issue_rejects_unreadable_commit_time_read(tmp_path: Path) -> None:
    """A failed commit-time read rejects as ``unreadable`` (S10 §5.4)."""

    class _UnreadableTracker(FakeStepTracker):
        def fetch_input(self, number: int, input_type: Any) -> TrackedInput:
            raise RuntimeError("commit-time read failed")

    ledger, store = _ledger_with_instance(tmp_path)
    try:
        tracker = _UnreadableTracker(
            agent_login=IDENTITY.login, agent_id=IDENTITY.account_id
        )
        live = LiveView(process_started_at=_started_at())
        live.set_ready()
        reply = operator_listener._handle_one(
            _next_request("req-next-unreadable", 41),
            ledger_path=ledger.path,
            live=live,
            claim_config=_claim_config(),
            tracker_factory=_tracker_factory_for(tracker),
            ledger=ledger,
            identity_mode="shared-identity",
        )
        assert reply is not None
        assert reply["error_code"] == "rejected"
        assert reply["details"] == {"issue": 41, "reason": "unreadable"}
    finally:
        store.close()
        ledger.close()


def test_next_issue_rejects_when_code_host_shows_open_agent_pr(tmp_path: Path) -> None:
    """#996: next-eligibility reads the separate code host for the MR scan."""
    import dataclasses

    ledger, store = _ledger_with_instance(tmp_path)
    try:
        tracker = _tracker_with_two_inputs()
        host = FakeStepTracker(
            agent_login=IDENTITY.login, agent_id=IDENTITY.account_id
        )
        host.open_pull_requests.append(
            TrackedInput(
                number=21,
                input_type="pull-request",
                title="Part of #41",
                body="<!-- coding-agent attempt=implement#41/1 -->",
                is_open=True,
                labels=(),
                assignees=(),
                created_at="2026-10-02T00:00:00Z",
                author_login=IDENTITY.login,
                author_id=IDENTITY.account_id,
            )
        )
        live = LiveView(process_started_at=_started_at())
        live.set_ready()
        config = dataclasses.replace(_claim_config(), skip_open_agent_pr=True)
        reply = operator_listener._handle_one(
            _next_request("req-next-skip-open-pr", 41),
            ledger_path=ledger.path,
            live=live,
            claim_config=config,
            tracker_factory=_tracker_factory_for(tracker),
            code_host_factory=_tracker_factory_for(host),
            ledger=ledger,
            identity_mode="shared-identity",
        )
        assert reply is not None
        assert reply["error_code"] == "rejected"
        assert reply["details"] == {"issue": 41, "reason": "agent-pr"}
    finally:
        store.close()
        ledger.close()


# --- queue list (contract 1.3 §7.7) -------------------------------------------
#
# The running Worker answers ``queue list`` from the same enumeration the
# sweep claims from. These tests drive ``_handle_one`` with the fake
# tracker, so ``items`` order, ``count`` and ``complete`` stay pinned
# without a live Worker.


def _queue_request(limit: object = None) -> bytes:
    body: dict[str, Any] = {"op": "queue"}
    if limit is not None:
        body["limit"] = limit
    return (json.dumps(body) + "\n").encode("utf-8")


def _queue_handle(
    tmp_path: Path, tracker: FakeStepTracker, raw: bytes, **overrides: Any
) -> dict[str, Any] | None:
    from coding_agent.operator.live import LiveView

    ledger, store = _ledger_with_instance(tmp_path)
    try:
        live = LiveView(process_started_at=_started_at())
        live.set_ready()
        kwargs: dict[str, Any] = {
            "ledger_path": ledger.path,
            "live": live,
            "claim_config": _claim_config(),
            "tracker_factory": _tracker_factory_for(tracker),
            "ledger": ledger,
            "identity_mode": "dedicated",
        }
        kwargs.update(overrides)
        return operator_listener._handle_one(raw, **kwargs)
    finally:
        store.close()
        ledger.close()


def test_queue_list_returns_items_count_complete(tmp_path: Path) -> None:
    """``queue list`` answers every Eligible Input in Claim order."""
    tracker = _tracker_with_two_inputs()
    reply = _queue_handle(tmp_path, tracker, _queue_request())
    assert reply is not None
    assert "queue" in reply
    result = reply["queue"]
    assert [(item["number"], item["kind"], item["lane"]) for item in result["items"]] == [
        (40, "issue", "selection"),
        (41, "issue", "selection"),
    ]
    assert result["count"] == {
        "value": 2,
        "unit": "count",
        "basis": "measured",
    }
    assert result["complete"] is True
    assert isinstance(result["observed_at"], str) and result["observed_at"].endswith("Z")
    for item in result["items"]:
        assert item["repository"] == "example-owner/example-repo"


def test_queue_list_result_validates_upstream(tmp_path: Path) -> None:
    """The listener QueueList validates against the contract schema."""
    from coding_agent.conformance.schemas import validate_result

    tracker = _tracker_with_two_inputs()
    reply = _queue_handle(tmp_path, tracker, _queue_request())
    assert reply is not None and "queue" in reply
    assert validate_result("queue-list", reply["queue"]) == []
    try:
        from agent_operator_contract import documents as upstream

        assert upstream.validate_queue_list(reply["queue"]) == []
    except ImportError:
        pytest.skip("agent-operator-contract documents not installed")


def test_queue_list_limit_caps_items_not_count(tmp_path: Path) -> None:
    """``--limit 1`` caps ``items`` while ``count`` still counts every input."""
    tracker = _tracker_with_two_inputs()
    reply = _queue_handle(tmp_path, tracker, _queue_request(1))
    assert reply is not None and "queue" in reply
    assert len(reply["queue"]["items"]) == 1
    assert reply["queue"]["items"][0]["number"] == 40
    assert reply["queue"]["count"]["value"] == 2


def test_queue_list_rejects_bad_limit(tmp_path: Path) -> None:
    """Limits outside 1–100 answer ``invalid_argument``."""
    tracker = _tracker_with_two_inputs()
    for bad in (0, 101, "many", True):
        reply = _queue_handle(tmp_path, tracker, _queue_request(bad))
        assert reply is not None
        assert reply.get("error_code") == "invalid_argument"


def test_queue_list_capability_before_limit(tmp_path: Path) -> None:
    """Without a Queue Read source, capability beats an invalid limit."""
    tracker = _tracker_with_two_inputs()
    reply = _queue_handle(
        tmp_path, tracker, _queue_request(0), claim_config=None
    )
    assert reply is not None
    assert reply.get("error_code") == "unsupported"
    assert reply.get("details") == {"capability": "queue"}


def test_queue_list_unavailable_maps_tracker_reasons(tmp_path: Path) -> None:
    """Unreachable, credential and rate-limit trackers answer ``unavailable``."""
    from coding_agent.inputs.errors import CredentialFailure, RateLimitExhausted

    cases = [
        ("list_issue_candidates", RuntimeError("boom"), "tracker_unreachable"),
        (
            "list_issue_candidates",
            CredentialFailure("GET", "/user"),
            "credentials_missing",
        ),
        (
            "list_issue_candidates",
            RateLimitExhausted("GET", "/user", 429, attempts=3, waited_seconds=1.0),
            "rate_limited",
        ),
    ]
    for fail_on, fail_with, reason in cases:
        tracker = _tracker_with_two_inputs()
        tracker.fail_on = fail_on
        tracker.fail_with = fail_with
        reply = _queue_handle(tmp_path, tracker, _queue_request())
        assert reply is not None
        assert reply.get("error_code") == "unavailable"
        assert reply.get("reason") == reason


def test_queue_list_applies_skip_open_agent_pr_from_code_host_factory(
    tmp_path: Path,
) -> None:
    """#996: queue reads the open-MR scan through the separate code host."""
    import dataclasses

    tracker = _tracker_with_two_inputs()
    host = FakeStepTracker(agent_login=IDENTITY.login, agent_id=IDENTITY.account_id)
    host.open_pull_requests.append(
        TrackedInput(
            number=21,
            input_type="pull-request",
            title="Part of #40",
            body="<!-- coding-agent attempt=implement#40/1 -->",
            is_open=True,
            labels=(),
            assignees=(),
            created_at="2026-10-02T00:00:00Z",
            author_login=IDENTITY.login,
            author_id=IDENTITY.account_id,
        )
    )
    config = dataclasses.replace(_claim_config(), skip_open_agent_pr=True)
    reply = _queue_handle(
        tmp_path,
        tracker,
        _queue_request(),
        claim_config=config,
        code_host_factory=_tracker_factory_for(host),
    )
    assert reply is not None and "queue" in reply
    assert [item["number"] for item in reply["queue"]["items"]] == [41]
    assert reply["queue"]["count"]["value"] == 1


def test_queue_list_incomplete_on_truncated_pagination(tmp_path: Path) -> None:
    """A cut pagination answers ``complete: false`` with a lower-bound count."""
    tracker = _tracker_with_two_inputs()
    tracker.queue_pagination_truncated = True
    reply = _queue_handle(tmp_path, tracker, _queue_request())
    assert reply is not None and "queue" in reply
    assert reply["queue"]["complete"] is False
    assert reply["queue"]["count"]["value"] == 2
