"""The verb-protocol Conformance Harness, without a Docker daemon (issue #813).

``conformance/harness`` speaks harness protocol 1.3 to the pinned producer
suite: ``setup`` (also with ``started: false``), ``teardown`` and
``start-container`` drive ``docker``; every other verb answers
``unsupported``. These tests replace ``docker`` with a recording fake, so they
assert the exact argv the harness builds, and validate every reply it can
produce against the pinned ``harness-reply.schema.json`` together with the
exit code the contract's harness README gives its error code.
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
IMAGE = "coding-agent:base"
IMAGE_ID = "sha256:" + "ab" * 32
STATE = "/var/lib/coding-agent"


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

    def __call__(self, argv: list[str], stdin: str | None = None) -> Any:
        self.calls.append((list(argv), stdin))
        key = " ".join(argv[1:3])
        for prefix, stderr in self.failures.items():
            if key.startswith(prefix):
                return harness.DockerResult(1, "", stderr)
        if argv[1:2] == ["inspect"] and "{{.Image}}" in argv:
            return harness.DockerResult(0, IMAGE_ID + "\n", "")
        if argv[1:2] == ["inspect"]:
            return harness.DockerResult(0, (self.running.pop(0) if self.running else "false") + "\n", "")
        if argv[1:2] == ["exec"]:
            return harness.DockerResult(self.identity_exits.pop(0) if self.identity_exits else 6, "", "")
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
def make(docker: FakeDocker, state_file: Path, clock: FakeClock) -> Callable[[], Any]:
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
        )

    return build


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
        "/opt/coding-agent/skill-bundle",
        "--skill-home",
        "/home/agent",
    ]


RUNNING = ["docker", "inspect", "--format", "{{.State.Running}}", CONTAINER]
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


def _setup_argvs(subcommand: list[str]) -> list[list[str]]:
    settle = [RUNNING] if subcommand == ["run", "-d"] else []
    return [
        ["docker", "volume", "create", VOLUME],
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
        _instance_argv(subcommand),
        ["docker", "inspect", "--format", "{{.Image}}", CONTAINER],
        *settle,
    ]


# --- setup ----------------------------------------------------------------


def test_setup_unstarted_creates_the_container_without_starting_it(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    reply, code = _invoke(
        make,
        "setup",
        {"repository": "o/r", "capabilities": ["queue"], "started": False},
    )
    _assert_valid(reply, code)
    assert docker.argvs == _setup_argvs(["create"])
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
    make: Callable[[], Any], docker: FakeDocker, params: dict[str, Any]
) -> None:
    reply, code = _invoke(make, "setup", {"repository": "o/r", **params})
    _assert_valid(reply, code)
    assert docker.argvs == _setup_argvs(["run", "-d"])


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
    make: Callable[[], Any], docker: FakeDocker, state_file: Path
) -> None:
    docker.failures["create"] = "no such image"
    reply, code = _invoke(make, "setup", {"repository": "o/r", "started": False})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "no such image" in reply["error"]["message"]
    assert docker.argvs[-2:] == [
        ["docker", "rm", "-f", CONTAINER],
        ["docker", "volume", "rm", "-f", VOLUME],
    ]
    assert not state_file.exists()


def test_setup_with_native_config_answers_unsupported_parameter(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    reply, code = _invoke(make, "setup", {"repository": "o/r", "config": {"native.x": 1}})
    _assert_valid(reply, code)
    assert reply["error"]["details"] == {"what": "parameter", "name": "config"}
    assert docker.calls == []


# --- teardown and start-container ------------------------------------------


def test_teardown_removes_the_container_and_volume_of_the_last_setup(
    make: Callable[[], Any], docker: FakeDocker, state_file: Path
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    reply, code = _invoke(make, "teardown", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"removed": True}
    assert docker.argvs == [
        ["docker", "rm", "-f", CONTAINER],
        ["docker", "volume", "rm", "-f", VOLUME],
    ]
    assert not state_file.exists()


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
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["result"] == {"running": True}
    assert docker.argvs == [["docker", "start", CONTAINER], RUNNING]


# --- settling a started Worker -------------------------------------------------


def test_a_start_waits_until_the_refused_worker_has_exited(
    make: Callable[[], Any], docker: FakeDocker, clock: FakeClock
) -> None:
    """Running and unreachable, then exited: the reply comes once the container stopped."""
    docker.running = ["true", "true", "false"]
    reply, code = _invoke(make, "setup", {"repository": "o/r"})
    _assert_valid(reply, code)
    assert docker.argvs[-5:] == [RUNNING, IDENTITY, RUNNING, IDENTITY, RUNNING]
    assert clock.sleeps == [harness.SETTLE_POLL_S, harness.SETTLE_POLL_S]


def test_a_start_settles_once_identity_answers(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.calls.clear()
    docker.running = ["true", "true"]
    docker.identity_exits = [6, 0]
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert docker.argvs == [["docker", "start", CONTAINER], RUNNING, IDENTITY, RUNNING, IDENTITY]


def test_a_start_that_never_settles_fails_and_setup_cleans_up(
    make: Callable[[], Any], docker: FakeDocker, state_file: Path
) -> None:
    docker.running = ["true"] * 100
    reply, code = _invoke(make, "setup", {"repository": "o/r"})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"
    assert "neither answered identity nor exited" in reply["error"]["message"]
    assert docker.argvs[-2:] == [
        ["docker", "rm", "-f", CONTAINER],
        ["docker", "volume", "rm", "-f", VOLUME],
    ]
    assert not state_file.exists()


def test_start_container_without_an_instance_fails(make: Callable[[], Any]) -> None:
    reply, code = _invoke(make, "start-container", {})
    _assert_valid(reply, code)
    assert reply["error"]["code"] == "failed"


def test_start_container_docker_failure_fails(
    make: Callable[[], Any], docker: FakeDocker
) -> None:
    _invoke(make, "setup", {"repository": "o/r", "started": False})
    docker.failures["start"] = "boom"
    reply, code = _invoke(make, "start-container", {})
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


UNSUPPORTED = sorted(set(documents.HARNESS_VERBS) - {"setup", "teardown", "start-container"})


@pytest.mark.parametrize("verb", UNSUPPORTED)
def test_every_other_verb_answers_unsupported(
    make: Callable[[], Any], docker: FakeDocker, verb: str
) -> None:
    request = _example_request(verb)
    reply, code = make().handle([verb, json.dumps(request)])
    _assert_valid(reply, code)
    assert reply["verb"] == verb
    assert reply["error"]["code"] == "unsupported"
    assert reply["error"]["details"] == {"what": "verb", "name": verb}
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


def test_worker_command_is_the_compose_one_with_the_config_in_the_volume() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    command = list(compose["services"]["worker"]["command"])
    command[command.index("--config") + 1] = f"{STATE}/workflows.yaml"
    command[command.index("--workflow") + 1] = "implement"
    assert list(harness.WORKER_COMMAND) == command


def test_expect_fail_lists_known_scenarios_each_with_a_reason_and_816() -> None:
    """Every entry names a real scenario, a reason and #816; the Unstarted Offline Read is not one."""
    known = set(producer_suite.scenario_ids())
    entries = []
    for line in (ROOT / "conformance" / "expect-fail.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        scenario, _, reason = line.partition("#")
        entries.append(scenario.strip())
        assert scenario.strip() in known, line
        assert "#816" in reason and len(reason.replace("#816", "").strip(" ;,")) > 10, line
    assert entries
    assert len(entries) == len(set(entries))
    assert "unstarted-offline-reads" not in entries
