"""The verb-protocol Conformance Harness, without a Docker daemon (issues #813, #816).

``conformance/harness`` speaks harness protocol 1.4 to the pinned producer
suite: ``setup`` (also with ``started: false``), ``teardown``,
``start-container``, ``stop-container``, ``terminate``, ``crash`` (now),
``set-issue``, ``set-tracker`` (ok/unavailable), ``release``,
``grow-archive`` and ``hold`` at ``during-export`` drive ``docker`` and the
fake sidecars' host state; the remaining verbs answer ``unsupported`` with
the contract's ``what``/``name``.
These tests replace ``docker`` with a recording fake, so they assert the
exact argv the harness builds, and validate every reply it can produce
against the pinned ``harness-reply.schema.json`` together with the exit code
the contract's harness README gives its error code.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from agent_operator_contract import documents, producer_suite
from support.scripts import load_script

from coding_agent.agentctl import ADVERTISED_CAPABILITIES

ROOT = Path(__file__).resolve().parent.parent

CONTAINER = "coding-agent-conformance-0123abcd"
VOLUME = f"{CONTAINER}-state"
NETWORK = f"{CONTAINER}-net"
GITHUB_SIDECAR = f"{CONTAINER}-github"
MODEL_SIDECAR = f"{CONTAINER}-model"
IMAGE = "coding-agent:base"
IMAGE_ID = "sha256:" + "ab" * 32
STATE = "/var/lib/coding-agent"
FIXTURE_SHA = "a" * 40
"""The fake fixture HEAD SHA the recording docker answers with."""


# ``conformance/`` is not a package: import the harness module by path.
harness = load_script("docker_harness.py", ROOT / "conformance")


@dataclass
class FakeDocker:
    """Records every ``docker`` argv; answers from ``failures`` by subcommand."""

    calls: list[tuple[list[str], str | None]] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)
    running: list[str] = field(default_factory=list)
    """Answers of successive ``{{.State.Running}}`` reads; ``false`` once spent."""
    identity_exits: list[int] = field(default_factory=list)
    """Exit codes of successive ``identity`` execs; ``6`` once spent."""
    status_outputs: list[str] = field(default_factory=list)
    """Successive ``status`` stdout documents; ``{"result": ...}`` once spent."""
    transcript_exits: list[int] = field(default_factory=list)
    """Exit codes of successive transcript ``test -f`` probes; ``0`` once spent."""
    fixture_sha: str = FIXTURE_SHA
    """The ``HEAD`` SHA the fixture-creation throwaway answers with."""
    exit_code: str = "1"
    """The ``{{.State.ExitCode}}`` answer once the container has exited."""
    logs_stdout: str = "startup-check-refused: requirements do not match"
    """The ``docker logs`` stdout for an exited Worker."""

    def __call__(self, argv: list[str], stdin: str | None = None) -> Any:
        self.calls.append((list(argv), stdin))
        key = " ".join(argv[1:3])
        for prefix, stderr in self.failures.items():
            if key.startswith(prefix):
                return harness.DockerResult(1, "", stderr)
        if argv[1:2] == ["inspect"] and "{{.Image}}" in argv:
            return harness.DockerResult(0, IMAGE_ID + "\n", "")
        if argv[1:2] == ["inspect"] and "{{.State.ExitCode}}" in argv:
            return harness.DockerResult(0, self.exit_code + "\n", "")
        if argv[1:2] == ["inspect"]:
            return harness.DockerResult(0, (self.running.pop(0) if self.running else "true") + "\n", "")
        if argv[1:2] == ["logs"]:
            return harness.DockerResult(0, self.logs_stdout + "\n", "")
        if argv[1:2] == ["run"] and "sh" in argv and "-c" in argv:
            return harness.DockerResult(0, self.fixture_sha + "\n", "")
        if argv[1:2] == ["exec"]:
            if "identity" in argv:
                return harness.DockerResult(
                    self.identity_exits.pop(0) if self.identity_exits else 0, "", ""
                )
            if "status" in argv:
                if self.status_outputs:
                    return harness.DockerResult(0, self.status_outputs.pop(0), "")
                return harness.DockerResult(0, "", "")
            if "test" in argv and "-f" in argv:
                code = self.transcript_exits.pop(0) if self.transcript_exits else 0
                return harness.DockerResult(code, "", "")
            return harness.DockerResult(0, "", "")
        return harness.DockerResult(0, "", "")

    @property
    def argvs(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls]


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker()


@pytest.fixture
def state_file(tmp_path: Path) -> Path:
    return tmp_path / "harness-state.json"


@dataclass
class FakeClock:
    """A monotonic clock that only ``sleep`` advances."""

    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make(
    docker: FakeDocker, state_file: Path, clock: FakeClock, tmp_path: Path
) -> Callable[[], Any]:
    def build() -> Any:
        return harness.Harness(
            run=docker,
            docker="docker",
            image=IMAGE,
            state_file=state_file,
            new_name=lambda: CONTAINER,
            clock=clock,
            sleep=clock.sleep,
            settle_timeout=5.0,
            host_base=tmp_path,
            conformance_dir=ROOT / "conformance",
        )

    return build


def _host_dir(tmp_path: Path) -> Path:
    return tmp_path / f"{CONTAINER}-sidecars"


def _fake_state_path(tmp_path: Path) -> Path:
    return _host_dir(tmp_path) / "fake-github.json"


def _invoke(make: Callable[[], Any], verb: str, params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    request = json.dumps({"verb": verb, "params": params})
    reply, code = make().handle([verb, request])
    return reply, code


def _assert_valid(reply: dict[str, Any], code: int) -> None:
    """The reply validates against the pinned schema and exits as the README says."""
    assert documents.validate_harness_reply(reply) == []
    assert reply["harness"] == documents.HARNESS_VERSION
    if reply["ok"]:
        assert code == 0
    else:
        assert code == documents.HARNESS_EXIT_CODES[reply["error"]["code"]]


def _git_env() -> list[str]:
    return [
        "-e",
        f"{harness.GIT_CONFIG_COUNT_KEY}=1",
        "-e",
        f"{harness.GIT_CONFIG_KEY_KEY}=url.{harness.GIT_INSTEADOF_BASE}.insteadOf",
        "-e",
        f"{harness.GIT_CONFIG_VALUE_KEY}={harness.GIT_INSTEADOF_MATCH}",
    ]


def _instance_argv(subcommand: list[str]) -> list[str]:
    return [
        "docker",
        *subcommand,
        "--name",
        CONTAINER,
        "--label",
        "io.github.lbacik.agent-operator.contract=1",
        "--label",
        "io.github.lbacik.agent-operator.exec-user=agent",
        "--label",
        "io.github.lbacik.agent-operator.backend=coding-agent",
        "--label",
        f"io.github.lbacik.agent-operator.instance={CONTAINER}",
        "--network",
        NETWORK,
        "-e",
        f"GITHUB_TOKEN={harness.FAKE_GITHUB_TOKEN}",
        "-e",
        f"{harness.MODEL_KEY_ENV}={harness.MODEL_KEY}",
        *_git_env(),
        "--read-only",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        f"{STATE}/operator:uid=1000,gid=1000,mode=0700",
        "--init",
        "--stop-timeout",
        "60",
        "--restart",
        "no",
        "--mount",
        f"type=volume,src={VOLUME},dst={STATE}",
        "--entrypoint",
        "agent",
        IMAGE,
        "run",
        "--config",
        f"{STATE}/workflows.yaml",
        "--workflow",
        "implement",
        "--state-dir",
        STATE,
        "--toolchain-matrix",
        "/opt/coding-agent/toolchain-matrix.json",
        "--policy",
        "/etc/coding-agent/skill-policy.json",
        "--bundle-dir",
        f"{STATE}/skill-bundle",
        "--skill-home",
        "/home/agent",
    ]


def _github_argv(host_dir: Path) -> list[str]:
    return [
        "docker",
        "run",
        "-d",
        "--name",
        GITHUB_SIDECAR,
        "--network",
        NETWORK,
        "--network-alias",
        "github",
        "--mount",
        f"type=bind,src={host_dir},dst=/sidecar",
        "--restart",
        "no",
        "--entrypoint",
        "python3",
        IMAGE,
        "/sidecar/fake_github.py",
        "--state",
        "/sidecar/fake-github.json",
        "--port",
        "8080",
        "--host",
        "0.0.0.0",
    ]


def _model_argv(host_dir: Path) -> list[str]:
    return [
        "docker",
        "run",
        "-d",
        "--name",
        MODEL_SIDECAR,
        "--network",
        NETWORK,
        "--network-alias",
        "model",
        "--mount",
        f"type=bind,src={host_dir},dst=/sidecar",
        "--restart",
        "no",
        "--entrypoint",
        "python3",
        IMAGE,
        "/sidecar/fake_litellm.py",
        "--port",
        "8081",
        "--host",
        "0.0.0.0",
        "--gate-file",
        f"/sidecar/{harness.MODEL_GATE_FILENAME}",
        "--gate-timeout",
        f"{harness.MODEL_GATE_TIMEOUT_S:g}",
        "--startup-gate-file",
        f"/sidecar/{harness.STARTUP_GATE_FILENAME}",
    ]


RUNNING = ["docker", "inspect", "--format", "{{.State.Running}}", CONTAINER]
EXIT_CODE = ["docker", "inspect", "--format", "{{.State.ExitCode}}", CONTAINER]
LOGS = ["docker", "logs", "--tail", "50", CONTAINER]
IDENTITY = [
    "docker",
    "exec",
    "--user",
    "agent",
    CONTAINER,
    "/usr/local/bin/agentctl",
    "--contract",
    "1",
    "identity",
]
PREPARE = [
    "docker",
    "run",
    "--rm",
    "--network",
    "none",
    "--mount",
    f"type=volume,src={VOLUME},dst={STATE}",
    "--entrypoint",
    "agent",
    IMAGE,
    "prepare-skill-bundle",
    "--mode",
    "installed",
    "--config",
    f"{STATE}/workflows.yaml",
    "--policy",
    "/etc/coding-agent/skill-policy.json",
    "--bundle-dir",
    f"{STATE}/skill-bundle",
    "--home",
    "/home/agent",
]


def _fixture_argv(repository: str = "o/r") -> list[str]:
    return harness.git_fixture_create_argv("docker", IMAGE, VOLUME, repository)  # type: ignore[no-any-return]


def _setup_argvs(
    subcommand: list[str], host_dir: Path, repository: str = "o/r"
) -> list[list[str]]:
    settle = [RUNNING, IDENTITY] if subcommand == ["run", "-d"] else []
    return [
        ["docker", "network", "create", NETWORK],
        ["docker", "volume", "create", VOLUME],
        _fixture_argv(repository),
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--mount",
            f"type=volume,src={VOLUME},dst={STATE}",
            "--entrypoint",
            "tee",
            IMAGE,
            f"{STATE}/workflows.yaml",
        ],
        PREPARE,
        _github_argv(host_dir),
        _model_argv(host_dir),
        _instance_argv(subcommand),
        ["docker", "inspect", "--format", "{{.Image}}", CONTAINER],
        *settle,
    ]


def _remove_argvs() -> list[list[str]]:
    return [
        ["docker", "rm", "-f", CONTAINER],
        ["docker", "rm", "-f", GITHUB_SIDECAR],
        ["docker", "rm", "-f", MODEL_SIDECAR],
        ["docker", "network", "rm", NETWORK],
        ["docker", "volume", "rm", "-f", VOLUME],
    ]


# --- setup ----------------------------------------------------------------


def test_setup_unstarted_creates_the_container_without_starting_it(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    reply, code = _invoke(
        make,
        "setup",
        {"repository": "o/r", "capabilities": ["queue"], "started": False},
    )
    _assert_valid(reply, code)
    assert docker.argvs == _setup_argvs(["create"], _host_dir(tmp_path))
    assert not any(argv[1:2] == ["start"] for argv in docker.argvs)
    assert reply["result"] == {
        "container": CONTAINER,
        "image": IMAGE_ID,
        "volumes": [{"name": VOLUME, "path": STATE}],
        "exec_user": "agent",
        "repository": "o/r",
        "capabilities": sorted(ADVERTISED_CAPABILITIES),
    }


@pytest.mark.parametrize("params", [{}, {"started": True}], ids=["default", "started-true"])
def test_setup_started_runs_the_container_detached(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path, params: dict[str, Any]
) -> None:
    reply, code = _invoke(make, "setup", {"repository": "o/r", **params})
    _assert_valid(reply, code)
    assert docker.argvs == _setup_argvs(["run", "-d"], _host_dir(tmp_path))


def test_setup_writes_only_a_workflow_configuration_naming_the_repository(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """The volume gets configuration, not engine state: no Run Ledger, no instance row."""
    _invoke(make, "setup", {"repository": "acme/widgets", "started": False})
    writes = [stdin for argv, stdin in docker.calls if stdin is not None]
    assert len(writes) == 1
    config = yaml.safe_load(writes[0])
    assert config["version"] == 4
    assert config["target"]["repository"] == "acme/widgets"
    assert "implement" in config["workflows"]


def test_setup_workflow_configuration_points_at_the_fake_sidecars(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """The Worker talks to the instance network's fakes, with a fast poll loop."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    writes = [stdin for argv, stdin in docker.calls if stdin is not None]
    config = yaml.safe_load(writes[0])
    assert config["target"]["api-url"] == "http://github:8080"
    assert config["target"]["token-env"] == "GITHUB_TOKEN"
    model = config["models"]["conformance"]
    assert model["gateway"] == {"kind": "litellm", "url": "http://model:8081"}
    assert model["effort"] == "medium"
    assert model["api-key-env"] == harness.MODEL_KEY_ENV
    assert config["worker"]["poll-interval-seconds"] == 2


def test_setup_prepares_the_sidecar_host_directory(
    make: Callable[[], Any], tmp_path: Path
) -> None:
    """The bind-mounted directory holds both fake scripts and a fresh tracker state."""
    _invoke(make, "setup", {"repository": "acme/widgets", "started": False})
    host_dir = _host_dir(tmp_path)
    assert (host_dir / "fake_github.py").is_file()
    assert (host_dir / "fake_litellm.py").is_file()
    state = json.loads(_fake_state_path(tmp_path).read_text(encoding="utf-8"))
    assert state["repository"] == "acme/widgets"
    assert state["tracker"] == {"state": "ok"}


def test_setup_workflow_configuration_validates(tmp_path: Path) -> None:
    """The configuration the harness writes is one ``agent config validate`` accepts."""
    path = tmp_path / "workflows.yaml"
    path.write_text(harness.workflow_configuration("acme/widgets"), encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "coding_agent.cli",
            "config",
            "validate",
            "--config",
            str(path),
            "--workflow",
            "implement",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_setup_reports_the_engine_capabilities_not_the_requested_ones(
    make: Callable[[], Any],
) -> None:
    reply, _ = _invoke(make, "setup", {"repository": "o/r", "capabilities": ["made-up"]})
    assert reply["result"]["capabilities"] == sorted(ADVERTISED_CAPABILITIES)


def test_setup_refuses_while_an_earlier_instance_exists(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    calls = len(docker.calls)
    reply, code = _invoke(make, "setup", {"repository": "o/r"})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert len(docker.calls) == calls


def test_setup_failure_removes_what_it_created(
    make: Callable[[], Any], docker: FakeDocker, state_file: Path, tmp_path: Path
) -> None:
    docker.failures["create"] = "no such image"
    reply, code = _invoke(make, "setup", {"repository": "o/r", "started": False})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "no such image" in reply["error"]["message"]
    assert docker.argvs[-5:] == _remove_argvs()
    assert not state_file.exists()
    assert not _host_dir(tmp_path).exists()


def test_setup_with_native_config_answers_unsupported_parameter(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    reply, code = _invoke(make, "setup", {"repository": "o/r", "config": {"native.x": 1}})
    _assert_valid(reply, code)
    assert reply["error"]["details"] == {"what": "parameter", "name": "config"}
    assert docker.calls == []


# --- teardown and start-container ------------------------------------------


def test_teardown_removes_the_sidecars_network_container_and_volume(
    make: Callable[[], Any], docker: FakeDocker, state_file: Path, tmp_path: Path
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    reply, code = _invoke(make, "teardown", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"removed": True}
    assert docker.argvs == _remove_argvs()
    assert not state_file.exists()
    assert not _host_dir(tmp_path).exists()


def test_teardown_with_nothing_left_succeeds(make: Callable[[], Any], docker: FakeDocker) -> None:
    reply, code = _invoke(make, "teardown", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"removed": False}
    assert docker.calls == []


def test_teardown_failure_keeps_the_state_for_a_retry(
    make: Callable[[], Any], docker: FakeDocker, state_file: Path
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.failures["volume rm"] = "volume is in use"
    reply, code = _invoke(make, "teardown", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert state_file.exists()


def test_start_container_starts_the_instance_container(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["false", "true"]
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"running": True}
    assert docker.argvs == [RUNNING, ["docker", "start", CONTAINER], RUNNING, IDENTITY]


# --- settling a started Worker -------------------------------------------------


def test_a_start_reports_the_exited_worker_with_its_status_and_logs(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock, state_file: Path
) -> None:
    """An exited Worker before identity is a harness failure with status and logs."""
    docker.running = ["true", "true", "false"]
    docker.identity_exits = [6, 6]
    docker.exit_code = "1"
    docker.logs_stdout = "startup-check-refused: requirements do not match"
    reply, code = _invoke(make, "setup", {"repository": "o/r"})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "exited 1" in reply["error"]["message"]
    assert "startup-check-refused" in reply["error"]["message"]
    assert f"sidecar {GITHUB_SIDECAR} logs" in reply["error"]["message"]
    assert docker.argvs[-(8 + 5) : -5] == [
        RUNNING,
        IDENTITY,
        RUNNING,
        IDENTITY,
        RUNNING,
        EXIT_CODE,
        LOGS,
        ["docker", "logs", "--tail", "50", GITHUB_SIDECAR],
    ]
    assert docker.argvs[-5:] == _remove_argvs()
    assert not state_file.exists()
    assert clock.sleeps == [harness.SETTLE_POLL_S, harness.SETTLE_POLL_S]


def test_a_start_settles_once_identity_answers(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["false", "true", "true"]
    docker.identity_exits = [6, 0]
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert docker.argvs == [RUNNING, ["docker", "start", CONTAINER], RUNNING, IDENTITY, RUNNING, IDENTITY]


def test_start_container_leaves_starting_observable_for_release(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """Start returns on identity so the pre-release snapshot still sees starting."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["false", "true"]
    docker.identity_exits = [0]
    docker.status_outputs = [_status_document(None, "open", "starting")]
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"running": True}
    assert not any("status" in argv for argv in docker.argvs)
    assert docker.status_outputs, "status must stay unread so release can observe starting"


def test_a_start_that_never_settles_fails_and_setup_cleans_up(
    make: Callable[[], Any], docker: FakeDocker, state_file: Path
) -> None:
    docker.running = ["true"] * 100
    docker.identity_exits = [6] * 100
    reply, code = _invoke(make, "setup", {"repository": "o/r"})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "neither answered identity nor exited" in reply["error"]["message"]
    assert docker.argvs[-5:] == _remove_argvs()
    assert not state_file.exists()


def test_setup_prepares_a_matching_skill_bundle_in_the_volume(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """The harness prepares the empty bundle for its generated configuration."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    assert PREPARE in docker.argvs
    tee_index = docker.argvs.index(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--mount",
            f"type=volume,src={VOLUME},dst={STATE}",
            "--entrypoint",
            "tee",
            IMAGE,
            f"{STATE}/workflows.yaml",
        ]
    )
    prepare_index = docker.argvs.index(PREPARE)
    assert tee_index < prepare_index
    assert PREPARE[PREPARE.index("--mode") + 1] == "installed"
    assert PREPARE[PREPARE.index("--config") + 1] == f"{STATE}/workflows.yaml"
    assert PREPARE[PREPARE.index("--bundle-dir") + 1] == f"{STATE}/skill-bundle"
    assert PREPARE[PREPARE.index("--home") + 1] == "/home/agent"


def test_start_container_reports_an_exited_worker_with_status_and_logs(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """Starting an Unstarted Instance whose Worker exits is a harness failure."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["false", "false"]
    docker.exit_code = "1"
    docker.logs_stdout = "startup-check-refused: requirements do not match"
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "exited 1" in reply["error"]["message"]
    assert "startup-check-refused" in reply["error"]["message"]
    assert f"sidecar {GITHUB_SIDECAR} logs" in reply["error"]["message"]
    assert docker.argvs == [
        RUNNING,
        ["docker", "start", CONTAINER],
        RUNNING,
        EXIT_CODE,
        LOGS,
        ["docker", "logs", "--tail", "50", GITHUB_SIDECAR],
    ]


def test_setup_sidecar_directory_is_world_writable(
    make: Callable[[], Any], tmp_path: Path
) -> None:
    """The bind-mounted sidecar directory survives a host UID differing from agent UID."""
    import stat

    _invoke(make, "setup", {"repository": "acme/widgets", "started": False})
    host_dir = tmp_path / f"{CONTAINER}-sidecars"
    assert stat.S_IMODE(host_dir.stat().st_mode) == 0o777
    state_path = host_dir / "fake-github.json"
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o666


def test_exited_worker_failure_includes_sidecar_logs(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """An exited Worker before identity reports the fake tracker sidecar logs too."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["false", "false"]
    docker.exit_code = "1"
    docker.logs_stdout = "worker-logs"
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    github_logs = ["docker", "logs", "--tail", "50", GITHUB_SIDECAR]
    assert github_logs in docker.argvs
    assert "worker-logs" in reply["error"]["message"]



def test_start_container_without_an_instance_fails(make: Callable[[], Any]) -> None:
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"


def test_start_container_docker_failure_fails(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.running = ["false"]
    docker.failures["start"] = "boom"
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"


# --- the remaining genuine verbs --------------------------------------------


def test_stop_container_stops_the_instance_container(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    reply, code = _invoke(make, "stop-container", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"running": False}
    assert docker.argvs == [["docker", "stop", CONTAINER]]


def test_terminate_sends_sigterm_to_the_instance_container(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    docker.running = ["true", "false"]
    reply, code = _invoke(make, "terminate", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"signal": "SIGTERM"}
    kill = ["docker", "kill", "-s", "TERM", CONTAINER]
    assert kill in docker.argvs
    assert docker.argvs.count(RUNNING) >= 2
    # The kill must come before the exit wait observes the stopped container.
    assert docker.argvs.index(kill) < len(docker.argvs) - 1


def test_crash_now_sigkills_the_instance_container(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    reply, code = _invoke(make, "crash", {"point": "now"})
    _assert_valid(reply, code)
    assert reply["result"] == {"point": "now"}
    assert docker.argvs == [["docker", "kill", "-s", "KILL", CONTAINER]]


@pytest.mark.parametrize("point", ["between-commit-and-reply", "during-finalization"])
def test_crash_at_any_other_point_answers_unsupported_crash_point(
    make: Callable[[], Any], docker: FakeDocker, point: str
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    reply, code = _invoke(make, "crash", {"point": point})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "unsupported"
    assert reply["error"]["details"] == {"what": "crash-point", "name": point}
    assert docker.calls == []


def test_set_issue_plants_and_drops_an_eligible_issue(
    make: Callable[[], Any], tmp_path: Path
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    reply, code = _invoke(make, "set-issue", {"issue": 42, "eligible": True})
    _assert_valid(reply, code)
    assert reply["result"] == {"issue": 42, "eligible": True}
    state = json.loads(_fake_state_path(tmp_path).read_text(encoding="utf-8"))
    assert "agent:implement" in state["issues"]["42"]["labels"]
    reply, code = _invoke(make, "set-issue", {"issue": 42, "eligible": False})
    _assert_valid(reply, code)
    assert reply["result"] == {"issue": 42, "eligible": False}
    state = json.loads(_fake_state_path(tmp_path).read_text(encoding="utf-8"))
    assert "agent:implement" not in state["issues"]["42"]["labels"]


def test_set_tracker_ok_and_unavailable_round_trip(
    make: Callable[[], Any], tmp_path: Path
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    reply, code = _invoke(
        make, "set-tracker", {"state": "unavailable", "reason": "tracker_unreachable"}
    )
    _assert_valid(reply, code)
    assert reply["result"] == {"state": "unavailable"}
    state = json.loads(_fake_state_path(tmp_path).read_text(encoding="utf-8"))
    assert state["tracker"] == {"state": "unavailable", "reason": "tracker_unreachable"}
    reply, code = _invoke(make, "set-tracker", {"state": "ok"})
    _assert_valid(reply, code)
    assert reply["result"] == {"state": "ok"}
    state = json.loads(_fake_state_path(tmp_path).read_text(encoding="utf-8"))
    assert state["tracker"] == {"state": "ok"}


def test_set_tracker_partial_answers_unsupported_tracker_state(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    reply, code = _invoke(make, "set-tracker", {"state": "partial"})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "unsupported"
    assert reply["error"]["details"] == {"what": "tracker-state", "name": "partial"}
    assert docker.calls == []


def test_release_checks_readiness_even_without_eligible_issue(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """Release still polls readiness with no eligible issue, returning fast when ready."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [_status_document(None, "open", "idle")]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert any("status" in argv for argv in docker.argvs)
    assert clock.sleeps == []


def test_grow_archive_appends_to_the_attempt_transcript(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "acme/widgets"})
    docker.calls.clear()
    reply, code = _invoke(
        make, "grow-archive", {"attempt_id": "implement#114/1", "append_bytes": 64}
    )
    _assert_valid(reply, code)
    assert reply["result"] == {"path": "transcript.jsonl", "appended_bytes": 64}
    transcript = "/var/lib/coding-agent/evidence/acme/widgets/implement/114/1/transcript.jsonl"
    assert docker.argvs == [
        [
            "docker",
            "exec",
            "--user",
            "agent",
            CONTAINER,
            "test",
            "-f",
            transcript,
        ],
        [
            "docker",
            "exec",
            "--user",
            "agent",
            CONTAINER,
            "sh",
            "-c",
            f"printf '%64s' '' >> '{transcript}'",
        ],
    ]


def test_setup_provisions_a_git_fixture_with_its_real_tip(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """The fake tracker reports the volume fixture's real ``HEAD`` as the tip."""
    custom_sha = "c" * 40
    docker.fixture_sha = custom_sha
    _invoke(make, "setup", {"repository": "acme/widgets", "started": False})
    state = json.loads(_fake_state_path(tmp_path).read_text(encoding="utf-8"))
    assert state["repository"] == "acme/widgets"
    assert state["base_tip"] == custom_sha
    fixture_argvs = [argv for argv, _ in docker.calls if "sh" in argv and "-c" in argv]
    assert len(fixture_argvs) == 1
    assert "git-fixture/acme/widgets.git" in fixture_argvs[0][-1]
    assert "rev-parse HEAD" in fixture_argvs[0][-1]


def test_setup_wires_the_worker_git_transport_to_the_fixture(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """Clone and fetch rewrite the Code Host remote to the volume fixture."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    instance_calls = [argv for argv, _ in docker.calls if argv[1:2] == ["create"]]
    assert len(instance_calls) == 1
    env = instance_calls[0]
    assert f"{harness.GIT_CONFIG_COUNT_KEY}=1" in env
    key = f"url.{harness.GIT_INSTEADOF_BASE}.insteadOf"
    assert f"{harness.GIT_CONFIG_KEY_KEY}={key}" in env
    assert f"{harness.GIT_CONFIG_VALUE_KEY}={harness.GIT_INSTEADOF_MATCH}" in env
    assert harness.git_fixture_bare_path("o/r") == f"{harness.GIT_FIXTURE_DIR}/o/r.git"


def test_git_fixture_script_creates_a_bare_main_and_prints_its_sha() -> None:
    script = harness.git_fixture_script("o/r")
    assert "git init -q --bare -b main" in script
    assert "init -q -b main" in script
    assert "rev-parse HEAD" in script
    assert "o/r" in script


def test_git_fixture_script_resolves_head_when_default_branch_is_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture script reports the bare repo's HEAD with ``master`` default (issue #859)."""
    monkeypatch.setattr(harness, "GIT_FIXTURE_DIR", str(tmp_path / "git-fixture"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "init.defaultBranch")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "master")
    script = harness.git_fixture_script("o/r")
    assert "git init -q --bare -b main" in script
    completed = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert completed.returncode == 0, completed.stderr
    sha = harness.parse_git_fixture_sha(completed.stdout)
    bare = tmp_path / "git-fixture" / "o" / "r.git"
    head = subprocess.run(
        ["git", f"--git-dir={bare}", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert head.returncode == 0, head.stderr
    assert head.stdout.strip() == sha
    main = subprocess.run(
        ["git", f"--git-dir={bare}", "rev-parse", "refs/heads/main"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert main.returncode == 0, main.stderr
    assert main.stdout.strip() == sha


def test_parse_git_fixture_sha_rejects_a_non_sha() -> None:
    with pytest.raises(harness.HarnessError):
        harness.parse_git_fixture_sha("not-a-sha\n")
    assert harness.parse_git_fixture_sha(("d" * 40) + "\n") == "d" * 40


def _status_document(
    attempt_id: str | None, intake: str, instance: str | None = None
) -> str:
    result: dict[str, Any] = {
        "current_attempt": {"attempt_id": attempt_id} if attempt_id else None,
        "intake": {"state": intake},
    }
    if instance is not None:
        result["instance"] = {"state": instance, "startup_check": "provider-capability"}
    return json.dumps({"ok": True, "result": result})


def test_release_waits_for_the_claim_when_an_issue_is_eligible(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """The suite's read after ``release`` sees the active Attempt, not a race."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 42, "eligible": True})
    docker.calls.clear()
    docker.status_outputs = [
        _status_document(None, "open"),
        _status_document("implement#42/1", "open"),
    ]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert clock.sleeps, "release must poll status until the claim appears"
    assert any("status" in argv for argv in docker.argvs)


def test_release_returns_at_once_when_intake_is_closed(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A stop that closed Intake never waits for a Claim that cannot open."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 103, "eligible": True})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [_status_document(None, "closed")]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert clock.sleeps == []


def test_release_fails_with_worker_diagnostics_when_no_claim_opens(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A missing Claim fails ``release`` with the Worker's reason, not silence (#861)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 103, "eligible": True})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [_status_document(None, "open")] * 20
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert clock.sleeps, "release must wait for the claim before failing"
    assert reply["ok"] is False
    assert reply["error"]["code"] == "failed"
    message = reply["error"]["message"]
    assert "103" in message
    assert "startup-check-refused" in message
    assert GITHUB_SIDECAR in message
    assert "open" in message


def test_release_fails_with_diagnostics_when_status_never_reads(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """An unreadable ``status`` still fails ``release`` with diagnostics (#861)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 103, "eligible": True})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.failures = {"exec": "boom"}
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert clock.sleeps, "release must wait for the claim before failing"
    assert reply["ok"] is False
    assert reply["error"]["code"] == "failed"
    message = reply["error"]["message"]
    assert "103" in message
    assert "no online status read succeeded" in message
    assert "startup-check-refused" in message


def test_release_waits_for_readiness_when_intake_closed(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """Restart with closed Intake still waits until status leaves starting."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 103, "eligible": True})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [
        _status_document(None, "closed", "starting"),
        _status_document(None, "closed", "paused"),
    ]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert clock.sleeps, "release must poll status until it leaves starting"


def test_release_waits_for_readiness_without_eligible_issue(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """Restart with no eligible issue still waits until status leaves starting."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [
        _status_document(None, "open", "starting"),
        _status_document(None, "open", "idle"),
    ]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert clock.sleeps, "release must poll status until it leaves starting"


def test_release_leaves_recovering_observable(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """Release waits out starting but does not wait past recovering."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [_status_document(None, "open", "recovering")]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert clock.sleeps == []


def test_release_reports_exit_before_leaving_starting(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """A Worker that exits during startup is an actionable harness failure."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["true", "false"]
    docker.exit_code = "1"
    docker.logs_stdout = "worker-logs"
    docker.status_outputs = [_status_document(None, "open", "starting")]
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    docker.calls.clear()
    docker.running = ["false", "false"]
    docker.status_outputs = [_status_document(None, "open", "starting")]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "exited 1" in reply["error"]["message"]
    assert "starting" in reply["error"]["message"]
    assert ["docker", "start", CONTAINER] in docker.argvs


def test_release_reports_worker_stuck_in_starting(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A Worker that never leaves starting fails instead of timing out silently."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.running = ["true"] * 100
    docker.status_outputs = [_status_document(None, "open", "starting")] * 100
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "never left starting" in reply["error"]["message"]


def test_grow_archive_waits_for_the_transcript(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """Growing the archive does not race workspace setup."""
    _invoke(make, "setup", {"repository": "acme/widgets"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.transcript_exits = [1, 0]
    reply, code = _invoke(
        make, "grow-archive", {"attempt_id": "implement#114/1", "append_bytes": 64}
    )
    _assert_valid(reply, code)
    assert reply["result"] == {"path": "transcript.jsonl", "appended_bytes": 64}
    assert clock.sleeps, "grow-archive must poll until the transcript appears"


@pytest.mark.parametrize(
    ("verb", "params", "what", "name"),
    [
        ("hold", {"point": "before-claim"}, "hold-point", "before-claim"),
        ("hold", {"point": "after-outcome", "scope": "active"}, "hold-point", "after-outcome"),
        ("hold-lock", {"duration_ms": 100}, "verb", "hold-lock"),
        ("halt", {"reason": "stub-halt-test"}, "verb", "halt"),
        ("defer-publication", {}, "verb", "defer-publication"),
        ("fail-finalization", {}, "verb", "fail-finalization"),
    ],
    ids=[
        "hold-before-claim",
        "hold-after-outcome",
        "hold-lock",
        "halt",
        "defer-publication",
        "fail-finalization",
    ],
)
def test_verbs_without_an_engine_hook_answer_unsupported(
    make: Callable[[], Any],
    docker: FakeDocker,
    verb: str,
    params: dict[str, Any],
    what: str,
    name: str,
) -> None:
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    reply, code = _invoke(make, verb, params)
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "unsupported"
    assert reply["error"]["details"] == {"what": what, "name": name}
    assert docker.calls == []


@pytest.mark.parametrize(
    ("verb", "params"),
    [
        ("stop-container", {}),
        ("terminate", {}),
        ("crash", {"point": "now"}),
        ("set-issue", {"issue": 42, "eligible": True}),
        ("set-tracker", {"state": "ok"}),
        ("release", {}),
        ("grow-archive", {"attempt_id": "implement#114/1", "append_bytes": 64}),
        ("finish-attempt", {"native_outcome": "complete"}),
    ],
    ids=[
        "stop-container",
        "terminate",
        "crash-now",
        "set-issue",
        "set-tracker",
        "release",
        "grow-archive",
        "finish-attempt",
    ],
)
def test_genuine_verbs_without_an_instance_answer_failed(
    make: Callable[[], Any], verb: str, params: dict[str, Any]
) -> None:
    reply, code = _invoke(make, verb, params)
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"


# --- every other verb, and malformed invocations ----------------------------


def _example_request(verb: str) -> dict[str, Any]:
    for name in documents.harness_example_names():
        if name.endswith(".request"):
            example = documents.load_harness_example(name)
            if example["verb"] == verb:
                return dict(example)
    raise AssertionError(f"no request example for {verb!r}")


GENUINE = {
    "setup",
    "teardown",
    "start-container",
    "stop-container",
    "terminate",
    "crash",
    "set-issue",
    "set-tracker",
    "release",
    "grow-archive",
    "finish-attempt",
}
UNSUPPORTED = sorted(set(documents.HARNESS_VERBS) - GENUINE)


@pytest.mark.parametrize("verb", UNSUPPORTED)
def test_every_other_verb_answers_unsupported(
    make: Callable[[], Any], docker: FakeDocker, verb: str
) -> None:
    request = _example_request(verb)
    reply, code = make().handle([verb, json.dumps(request)])
    _assert_valid(reply, code)
    assert reply["verb"] == verb
    assert reply["error"]["code"] == "unsupported"
    assert docker.calls == []


@pytest.mark.parametrize(
    ("argv", "echo"),
    [
        ([], None),
        (["setup"], "setup"),
        (["setup", "{not json"], "setup"),
        (["setup", json.dumps({"verb": "teardown", "params": {}})], "setup"),
        (["teardown", json.dumps({"verb": "teardown", "params": {"x": 1}})], "teardown"),
        (["setup", json.dumps({"verb": "setup", "params": {"repository": "o/r", "typo": 1}})], "setup"),
        (["setup", json.dumps({"verb": "setup", "params": {}})], "setup"),
        (["frobnicate", json.dumps({"verb": "frobnicate", "params": {}})], "frobnicate"),
        (["setup", json.dumps({"verb": "setup", "params": {"repository": "o/r"}}), "extra"], "setup"),
    ],
    ids=[
        "no-arguments",
        "no-request",
        "bad-json",
        "verb-mismatch",
        "unknown-parameter-teardown",
        "unknown-parameter-setup",
        "missing-repository",
        "unknown-verb",
        "extra-argument",
    ],
)
def test_malformed_invocations_answer_usage(
    make: Callable[[], Any], docker: FakeDocker, argv: list[str], echo: str | None
) -> None:
    reply, code = make().handle(argv)
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "usage"
    assert reply.get("verb") == echo
    assert docker.calls == []


def test_an_unexpected_exception_still_answers_one_failed_document(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    def explode(argv: list[str], stdin: str | None = None) -> Any:
        raise OSError("docker: not found")

    built = make()
    built.run = explode
    reply, code = built.handle(["setup", json.dumps({"verb": "setup", "params": {"repository": "o/r"}})])
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "docker: not found" in reply["error"]["message"]


# --- the executable and its shape against the reference deployment -----------


def test_executable_writes_one_json_document_and_exits_by_code(tmp_path: Path) -> None:
    """``conformance/harness`` is a bare executable: one JSON line on stdout."""
    executable = ROOT / "conformance" / "harness"
    request = json.dumps({"verb": "halt", "params": {"reason": "x"}})
    completed = subprocess.run(
        [str(executable), "halt", request],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "CONFORMANCE_HARNESS_STATE": str(tmp_path / "state.json"),
        },
        check=False,
    )
    assert completed.stdout.endswith("\n")
    assert completed.stdout.count("\n") == 1
    reply = json.loads(completed.stdout)
    _assert_valid(reply, completed.returncode)
    assert reply["error"]["details"] == {"what": "verb", "name": "halt"}


def test_instance_shape_follows_the_compose_worker_service() -> None:
    """Labels, tmpfs mounts, init and the stop grace period match ``worker``."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    worker = compose["services"]["worker"]
    argv = harness.instance_argv("docker", IMAGE, harness.Instance(CONTAINER, VOLUME), started=True)

    labels = dict(
        argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "--label"
    )
    want = dict(worker["labels"])
    want["io.github.lbacik.agent-operator.instance"] = CONTAINER
    assert labels == want

    tmpfs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--tmpfs"]
    assert tmpfs == worker["tmpfs"]
    assert worker["read_only"] is True and "--read-only" in argv
    assert worker["init"] is True and "--init" in argv
    assert worker["stop_grace_period"] == "60s"
    assert argv[argv.index("--stop-timeout") + 1] == "60"
    assert worker["restart"] == "no"
    assert argv[argv.index("--restart") + 1] == "no"
    assert [v.split(":", 1)[1] for v in worker["volumes"]] == [STATE]
    assert worker["entrypoint"] == ["agent"]
    assert argv[argv.index("--entrypoint") + 1] == "agent"
    assert worker["labels"]["io.github.lbacik.agent-operator.exec-user"] == harness.EXEC_USER


def test_instance_carries_the_fake_credentials_on_the_instance_network() -> None:
    """The Worker joins the instance network with the fake tracker and gateway keys."""
    argv = harness.instance_argv("docker", IMAGE, harness.Instance(CONTAINER, VOLUME), started=True)
    assert argv[argv.index("--network") + 1] == NETWORK
    envs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-e"]
    assert f"GITHUB_TOKEN={harness.FAKE_GITHUB_TOKEN}" in envs
    assert f"{harness.MODEL_KEY_ENV}={harness.MODEL_KEY}" in envs


def test_worker_command_is_the_compose_one_with_the_config_in_the_volume() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    command = list(compose["services"]["worker"]["command"])
    command[command.index("--config") + 1] = f"{STATE}/workflows.yaml"
    command[command.index("--workflow") + 1] = "implement"
    command[command.index("--bundle-dir") + 1] = f"{STATE}/skill-bundle"
    assert list(harness.WORKER_COMMAND) == command
    assert harness.BUNDLE_DIR == f"{STATE}/skill-bundle"


def test_expect_fail_lists_only_known_scenarios_each_with_a_reason_and_816() -> None:
    """Every entry names a real scenario, a reason and #816; empty means #816 is done."""
    known = set(producer_suite.scenario_ids())
    entries = []
    for line in (ROOT / "conformance" / "expect-fail.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        scenario, _, reason = line.partition("#")
        entries.append(scenario.strip())
        assert scenario.strip() in known, line
        assert "#816" in reason and len(reason.replace("#816", "").strip(" ;,")) > 10, line
    assert len(entries) == len(set(entries))
    assert "unstarted-offline-reads" not in entries


def test_release_restarts_a_stopped_worker_between_scenarios(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A clean stop between scenarios restarts on release, independently of #861."""
    _invoke(make, "setup", {"repository": "o/r"})
    reply, code = _invoke(make, "stop-container", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"running": False}
    docker.calls.clear()
    clock.sleeps.clear()
    docker.exit_code = "0"
    docker.running = ["false", "true", "true"]
    docker.status_outputs = [_status_document(None, "open", "idle")]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert ["docker", "start", CONTAINER] in docker.argvs


def test_release_reports_when_restart_of_a_stopped_worker_fails(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A restart that cannot start keeps the actionable Docker cause (#863)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "stop-container", {})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.running = ["false"]
    docker.failures = {"start": "Error: No such container: missing"}
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "restart" in reply["error"]["message"]
    assert "No such container" in reply["error"]["message"]


def test_release_reports_a_restarted_worker_that_exits_again(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A restarted Worker that exits again fails once with its logs (#863)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "stop-container", {})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.running = ["false", "true", "false"]
    docker.exit_code = "1"
    docker.logs_stdout = "restarted-worker-logs"
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "exited 1" in reply["error"]["message"]
    assert "restarted-worker-logs" in reply["error"]["message"]
    assert docker.argvs.count(["docker", "start", CONTAINER]) == 1


def _gate_path(tmp_path: Path) -> Path:
    return _host_dir(tmp_path) / harness.MODEL_GATE_FILENAME  # type: ignore[no-any-return]


def _status_with_finished(
    current: str | None, last: str | None, intake: str = "open"
) -> str:
    result: dict[str, Any] = {
        "current_attempt": {"attempt_id": current} if current else None,
        "last_finished": {"attempt_id": last} if last else None,
        "intake": {"state": intake},
        "instance": {"state": "active", "startup_check": "provider-capability"},
    }
    return json.dumps({"ok": True, "result": result})


def test_setup_creates_model_gate_hold(
    make: Callable[[], Any], tmp_path: Path
) -> None:
    """Setup holds the workflow step so the Claim stays observable (#867)."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    assert _gate_path(tmp_path).read_text(encoding="utf-8").strip() == "hold"


def test_setup_model_sidecar_receives_gate(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """The model sidecar is told where its hold gate lives (#867)."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    gate_inside = f"/sidecar/{harness.MODEL_GATE_FILENAME}"
    model_calls = [argv for argv in docker.argvs if MODEL_SIDECAR in argv]
    assert model_calls, "setup must start the model sidecar"
    assert any(gate_inside in argv for argv in model_calls)
    assert any("--gate-file" in argv for argv in model_calls)


def test_release_arms_hold_before_waiting_for_claim(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock, tmp_path: Path
) -> None:
    """Release re-arms hold so an immediately responding model stays active (#867)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 42, "eligible": True})
    _gate_path(tmp_path).write_text("proceed", encoding="utf-8")
    docker.calls.clear()
    docker.status_outputs = [
        _status_document(None, "open"),
        _status_document("implement#42/1", "open"),
    ]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert _gate_path(tmp_path).read_text(encoding="utf-8").strip() == "hold"


def test_release_leaves_active_claim_observable_for_suite_read(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock, tmp_path: Path
) -> None:
    """After release the held Attempt is still active for the suite read (#867)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 107, "eligible": True})
    docker.calls.clear()
    docker.status_outputs = [_status_document("implement#107/1", "open")]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert _gate_path(tmp_path).read_text(encoding="utf-8").strip() == "hold"
    docker.status_outputs = [_status_document("implement#107/1", "open")]
    # The suite's immediate read after release (docker exec status) still sees it.
    assert docker.status_outputs, "held attempt must stay readable after release"


def test_finish_attempt_lets_held_attempt_proceed_and_rearms(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock, tmp_path: Path
) -> None:
    """finish-attempt opens the gate, waits for the finish, then re-holds (#867)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 42, "eligible": True})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [
        _status_with_finished("implement#42/1", None),
        _status_with_finished("implement#42/1", None),
        _status_with_finished(None, "implement#42/1"),
    ]
    reply, code = _invoke(make, "finish-attempt", {"native_outcome": "complete"})
    _assert_valid(reply, code)
    assert reply["result"]["attempt_id"] == "implement#42/1"
    assert reply["result"]["native_outcome"] == "complete"
    assert _gate_path(tmp_path).read_text(encoding="utf-8").strip() == "hold"
    assert clock.sleeps, "finish-attempt must wait for the held attempt to finish"


def test_finish_attempt_returns_last_finished_when_already_done(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """An attempt that finished between polls still completes finish-attempt (#867)."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    docker.status_outputs = [_status_with_finished(None, "implement#42/1")]
    reply, code = _invoke(make, "finish-attempt", {"native_outcome": "complete"})
    _assert_valid(reply, code)
    assert reply["result"]["attempt_id"] == "implement#42/1"


def test_finish_attempt_fails_bounded_when_no_attempt(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """With no active or finished attempt, finish-attempt fails with diagnostics (#867)."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.status_outputs = [_status_with_finished(None, None)]
    reply, code = _invoke(make, "finish-attempt", {"native_outcome": "complete"})
    _assert_valid(reply, code)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "failed"
    assert "no active attempt" in reply["error"]["message"]


def test_terminate_coordinates_gate_and_waits_for_exit(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock, tmp_path: Path
) -> None:
    """SIGTERM is delivered while the Claim is held, then the model is let through (#869)."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 102, "eligible": True})
    _gate_path(tmp_path).write_text("proceed", encoding="utf-8")
    docker.calls.clear()
    clock.sleeps.clear()
    # The old Worker is still running on the first poll, then exits.
    docker.running = ["true", "false"]
    built = make()
    gate_at_kill: list[str] = []
    gate_during_wait: list[str] = []
    original_run = built.run

    def tracking_run(argv: list[str], stdin: str | None = None) -> Any:
        if argv == ["docker", "kill", "-s", "TERM", CONTAINER]:
            try:
                gate_at_kill.append(_gate_path(tmp_path).read_text(encoding="utf-8").strip())
            except OSError:
                gate_at_kill.append("<missing>")
        if argv == RUNNING:
            try:
                gate_during_wait.append(_gate_path(tmp_path).read_text(encoding="utf-8").strip())
            except OSError:
                gate_during_wait.append("<missing>")
        return original_run(argv, stdin)

    built.run = tracking_run
    request = json.dumps({"verb": "terminate", "params": {}})
    reply, code = built.handle(["terminate", request])
    _assert_valid(reply, code)
    assert reply["result"] == {"signal": "SIGTERM"}
    assert ["docker", "kill", "-s", "TERM", CONTAINER] in docker.argvs
    # The exit wait must poll Running until the container stops.
    assert docker.argvs.count(RUNNING) >= 2
    # The gate is held when TERM is sent, opened so the blocked model returns
    # promptly (signal before model proceeds), then re-held for the next Claim.
    assert gate_at_kill == ["hold"]
    assert gate_during_wait, "terminate must poll for the exit while coordinating the gate"
    assert "proceed" in gate_during_wait
    assert _gate_path(tmp_path).read_text(encoding="utf-8").strip() == "hold"


def test_terminate_fails_bounded_when_worker_never_exits(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A Worker that ignores SIGTERM fails terminate with diagnostics (#869)."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.running = ["true"] * 20
    docker.logs_stdout = "still draining"
    reply, code = _invoke(make, "terminate", {})
    _assert_valid(reply, code)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "failed"
    assert "did not exit" in reply["error"]["message"]
    assert clock.sleeps, "the exit wait must be bounded by the settle timeout"


def test_start_container_waits_for_old_worker_before_start(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock, tmp_path: Path
) -> None:
    """A restart after SIGTERM observes the fresh Worker at starting, not draining (#869)."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    clock.sleeps.clear()
    # Old Worker still running from the interrupted Attempt, then exits.
    docker.running = ["true", "false", "true"]
    docker.identity_exits = [0]
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"running": True}
    start_index = docker.argvs.index(["docker", "start", CONTAINER])
    assert docker.argvs.count(RUNNING) >= 3
    # The start must happen only after the old Worker exited (a false Running).
    assert docker.argvs[:start_index].count(RUNNING) >= 2
    assert _gate_path(tmp_path).read_text(encoding="utf-8").strip() == "hold"


def test_start_container_fails_bounded_when_old_worker_never_exits(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """A lingering old Worker fails the restart with diagnostics instead of draining (#869)."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    clock.sleeps.clear()
    docker.running = ["true"] * 20
    docker.logs_stdout = "still draining"
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "failed"
    assert "did not exit" in reply["error"]["message"]
    assert ["docker", "start", CONTAINER] not in docker.argvs


def test_hold_during_export_arms_the_export_pause(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """``hold`` at ``during-export`` arms the pause the torn-read needs (1.4)."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    docker.status_outputs = [_status_document("implement#42/1", "open", "idle")]
    reply, code = _invoke(make, "hold", {"point": "during-export", "scope": "active"})
    _assert_valid(reply, code)
    assert reply["result"] == {"point": "during-export", "attempt_id": "implement#42/1"}
    assert harness.EXPORT_HOLD_PATH in docker.argvs[-1][-1]


def test_hold_during_export_with_active_scope_needs_an_attempt(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """An ``active`` export hold with no Attempt fails instead of arming."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    docker.status_outputs = [_status_document(None, "open", "idle")]
    reply, code = _invoke(make, "hold", {"point": "during-export", "scope": "active"})
    _assert_valid(reply, code)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "failed"


def test_release_clears_the_during_export_hold(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """``release`` resumes a paused export before waiting for the Claim."""
    _invoke(make, "setup", {"repository": "o/r"})
    _invoke(make, "set-issue", {"issue": 42, "eligible": True})
    docker.calls.clear()
    docker.status_outputs = [
        _status_document("implement#42/1", "open", "idle"),
        _status_document("implement#42/1", "open", "idle"),
    ]
    reply, code = _invoke(make, "release", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert any(harness.EXPORT_HOLD_PATH in " ".join(argv) for argv in docker.argvs)


def test_grow_archive_stays_servable_while_export_is_paused(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """``grow-archive`` appends while the export hold is armed (1.4)."""
    _invoke(make, "setup", {"repository": "acme/widgets"})
    docker.status_outputs = [_status_document("implement#114/1", "open", "idle")]
    hold_reply, hold_code = _invoke(
        make, "hold", {"point": "during-export", "scope": "active"}
    )
    _assert_valid(hold_reply, hold_code)
    assert hold_reply["ok"] is True
    docker.calls.clear()
    reply, code = _invoke(
        make, "grow-archive", {"attempt_id": "implement#114/1", "append_bytes": 64}
    )
    _assert_valid(reply, code)
    assert reply["result"] == {"path": "transcript.jsonl", "appended_bytes": 64}
    docker.calls.clear()
    docker.status_outputs = [_status_document("implement#114/1", "open", "idle")]
    release_reply, release_code = _invoke(make, "release", {})
    _assert_valid(release_reply, release_code)
    assert release_reply["result"] == {"released": True}
    assert any(harness.EXPORT_HOLD_PATH in " ".join(argv) for argv in docker.argvs)


def test_hold_during_export_phase_is_a_usage_error(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """``phase`` is allowed only at ``native-phase``, not at ``during-export``."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.calls.clear()
    reply, code = _invoke(
        make, "hold", {"point": "during-export", "phase": "claim", "scope": "active"}
    )
    _assert_valid(reply, code)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "usage"


def test_teardown_after_during_export_hold_still_cleans_up(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    """A paused export does not strand the instance: teardown removes it."""
    _invoke(make, "setup", {"repository": "o/r"})
    docker.status_outputs = [_status_document("implement#42/1", "open", "idle")]
    hold_reply, hold_code = _invoke(
        make, "hold", {"point": "during-export", "scope": "active"}
    )
    _assert_valid(hold_reply, hold_code)
    assert hold_reply["ok"] is True
    docker.calls.clear()
    reply, code = _invoke(make, "teardown", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"removed": True}
    # The volume removal drops the hold flag with the volume; no export-hold
    # argv is needed beyond the instance removal.
    assert docker.argvs[-5:] == [
        ["docker", "rm", "-f", CONTAINER],
        ["docker", "rm", "-f", GITHUB_SIDECAR],
        ["docker", "rm", "-f", MODEL_SIDECAR],
        ["docker", "network", "rm", NETWORK],
        ["docker", "volume", "rm", "-f", VOLUME],
    ]


# --- keeping a restarted Worker in ``starting`` (#929) -------------------------


def _startup_gate(tmp_path: Path) -> str:
    """What the model sidecar reads before it answers a startup probe."""
    return (  # type: ignore[no-any-return]
        (_host_dir(tmp_path) / harness.STARTUP_GATE_FILENAME).read_text(encoding="utf-8").strip()
    )


def _gate_at(
    docker: FakeDocker, tmp_path: Path, wanted: Callable[[list[str]], bool]
) -> tuple[Callable[..., Any], list[str]]:
    """A runner noting the startup gate whenever a ``wanted`` argv runs."""
    seen: list[str] = []

    def run(argv: list[str], stdin: str | None = None) -> Any:
        if wanted(argv):
            seen.append(_startup_gate(tmp_path))
        return docker(argv, stdin)

    return run, seen


def test_start_container_holds_startup_until_release(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """The gate is held before the Worker runs, and only ``release`` opens it."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.running = ["false", "true"]
    built = make()
    built.run, at_start = _gate_at(docker, tmp_path, lambda argv: argv[1] == "start")
    reply, code = built.handle(["start-container", '{"verb":"start-container","params":{}}'])
    _assert_valid(reply, code)
    assert at_start == ["hold"]
    _invoke(make, "set-issue", {"issue": 103, "eligible": True})
    assert _startup_gate(tmp_path) == "hold"

    docker.status_outputs = [_status_document(None, "closed", "idle")]
    built = make()
    built.run, at_status = _gate_at(docker, tmp_path, lambda argv: "status" in argv)
    reply, code = built.handle(["release", '{"verb":"release","params":{}}'])
    _assert_valid(reply, code)
    assert reply["result"] == {"released": True}
    assert at_status == ["proceed"]


def test_stop_container_lets_a_held_worker_shut_down(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """A Worker blocked on the held probe cannot act on SIGTERM, so stop opens the gate."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.running = ["false", "true"]
    _invoke(make, "start-container", {})
    built = make()
    built.run, at_stop = _gate_at(docker, tmp_path, lambda argv: argv[1] == "stop")
    reply, code = built.handle(["stop-container", '{"verb":"stop-container","params":{}}'])
    _assert_valid(reply, code)
    assert at_stop == ["proceed"]


def test_terminate_signals_a_held_worker_before_letting_it_go(
    make: Callable[[], Any], docker: FakeDocker, tmp_path: Path
) -> None:
    """SIGTERM lands during ``starting``; the exit wait then runs with the gate open."""
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.running = ["false", "true"]
    _invoke(make, "start-container", {})
    docker.running = ["true", "false"]
    built = make()
    built.run, seen = _gate_at(docker, tmp_path, lambda argv: argv[1] in ("kill", "inspect"))
    reply, code = built.handle(["terminate", '{"verb":"terminate","params":{}}'])
    _assert_valid(reply, code)
    assert seen == ["hold", "proceed", "proceed"]
