"""The verb-protocol Conformance Harness over ``docker`` (issue #813).

The pinned producer suite (``python -m agent_operator_contract.producer_suite
--harness conformance/harness``) drives the engine only through this harness:
``<harness> <verb> '<request-json>'``, one JSON reply and a newline on stdout,
harness protocol 1.3. It runs on the host and is not part of the image or the
installed package.

Verbs:

- ``setup`` creates a Managed Instance shaped like the reference deployment's
  ``worker`` service (``compose.yaml``): its Worker command (only ``--config``
  points into the volume), the discovery labels, ``--read-only`` with a
  ``/tmp`` tmpfs, the operator socket tmpfs, ``--init``, the stop grace period,
  the ``agent`` exec user and a fresh state volume. The volume receives only a
  minimal Workflow Configuration naming the requested ``repository``; no Run
  Ledger and no instance row. ``started: false`` creates the container without
  starting it (an Unstarted Instance); otherwise it runs detached.
- ``teardown`` removes the container and volume of the last ``setup``.
- ``start-container`` starts that container.
- Every other verb answers ``unsupported`` (``what: verb``).

Whenever the harness starts the Worker it waits for the start to settle
(:meth:`Harness._settle`): ``identity`` answers over ``docker exec``, or the
container has exited. Until #816 supplies a fake tracker and model (and the
deployment artifacts the base image lacks) every start ends in a Startup
Refusal, so the started instance is reliably a stopped one rather than
whichever state a race leaves. ``start-container`` still answers
``running: true`` (the only value its reply allows) once ``docker start``
succeeded: the start happened, and what the engine made of it is for the
suite's own reads to judge.

Configuration comes from the environment, because the suite invokes the
harness with no extra arguments: ``CONFORMANCE_HARNESS_IMAGE`` (the image tag,
default ``coding-agent:base``), ``CONFORMANCE_HARNESS_DOCKER`` (default
``docker``) and ``CONFORMANCE_HARNESS_STATE`` (the file in which the harness
remembers the instance between invocations).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agent_operator_contract import documents

from coding_agent.agentctl import ADVERTISED_CAPABILITIES
from coding_agent.conformance.harness import EXEC_USER, discovery_labels_for

IMAGE_ENV = "CONFORMANCE_HARNESS_IMAGE"
DOCKER_ENV = "CONFORMANCE_HARNESS_DOCKER"
STATE_ENV = "CONFORMANCE_HARNESS_STATE"
DEFAULT_IMAGE = "coding-agent:base"

STATE_DIR = "/var/lib/coding-agent"
"""Where the image keeps the Worker's state; the instance's volume mounts here."""

CONFIG_PATH = f"{STATE_DIR}/workflows.yaml"
WORKFLOW = "implement"
WORKER_COMMAND: tuple[str, ...] = (
    "run",
    "--config",
    CONFIG_PATH,
    "--workflow",
    WORKFLOW,
    "--state-dir",
    STATE_DIR,
    "--toolchain-matrix",
    "/opt/coding-agent/toolchain-matrix.json",
    "--policy",
    "/etc/coding-agent/skill-policy.json",
    "--bundle-dir",
    "/opt/coding-agent/skill-bundle",
    "--skill-home",
    "/home/agent",
)
"""``agent`` arguments of the ``worker`` service, after the ``agent`` entrypoint.

Only ``--config`` differs from ``compose.yaml``: the Workflow Configuration
lives in the instance's volume so it can name the requested repository.
"""

AGENTCTL = "/usr/local/bin/agentctl"
SETTLE_TIMEOUT_S = 20.0
"""How long a start may take to settle: ``identity`` answers or the container exits.

Below the producer suite's default per-call ``--timeout`` (30 s), so a start
that never settles is reported by this harness, not cut off by the suite.
"""
SETTLE_POLL_S = 0.5

OPERATOR_TMPFS = f"{STATE_DIR}/operator:uid=1000,gid=1000,mode=0700"
STOP_TIMEOUT_S = 60
"""``compose.yaml``'s ``stop_grace_period`` for the ``worker`` service."""


@dataclass(frozen=True)
class DockerResult:
    """One ``docker`` invocation: exit code, stdout and stderr."""

    exit_code: int
    stdout: str
    stderr: str


Runner = Callable[..., DockerResult]
"""Runs one ``docker`` argv, with optional stdin text: ``run(argv, stdin)``."""


@dataclass(frozen=True)
class Instance:
    """The container and state volume one ``setup`` created."""

    container: str
    volume: str


ErrorCode = Literal["failed", "usage", "unsupported"]
"""The harness ``error.code`` values; each maps to its exit in ``HARNESS_EXIT_CODES``."""


class HarnessError(Exception):
    """An ``ok:false`` reply: ``failed``, ``usage`` or ``unsupported``."""

    def __init__(self, code: ErrorCode, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def workflow_configuration(repository: str) -> str:
    """A minimal ``version: 4`` Workflow Configuration naming ``repository``."""
    return f"""\
# Written by the conformance harness (conformance/harness, #813).
version: 4

target:
  kind: github
  repository: {repository}
  base-branch: main
  token-env: GITHUB_TOKEN

models:
  conformance:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {{input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000

workflows:
  {WORKFLOW}:
    model: conformance
    input: {{type: issue, label: agent:implement}}
    limits: {{cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}}
    start: work
    defaults:
      max-executions: 1
      routes: {{error: {{end: failed}}, limit-exceeded: {{end: unfinished}}}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {{}}
        routes: {{done: {{end: completed}}}}
"""


def _volume_mount(volume: str) -> str:
    return f"type=volume,src={volume},dst={STATE_DIR}"


def volume_create_argv(docker: str, volume: str) -> list[str]:
    return [docker, "volume", "create", volume]


def write_configuration_argv(docker: str, image: str, volume: str) -> list[str]:
    """A throwaway container that writes stdin to the volume's Workflow Configuration.

    It runs as the image's own user, so the file belongs to ``agent`` like the
    rest of the volume Docker copied up from the image.
    """
    return [
        docker,
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--mount",
        _volume_mount(volume),
        "--entrypoint",
        "tee",
        image,
        CONFIG_PATH,
    ]


def instance_argv(docker: str, image: str, instance: Instance, *, started: bool) -> list[str]:
    """``docker run -d`` (or ``docker create``) for the ``worker``-shaped container."""
    subcommand = ["run", "-d"] if started else ["create"]
    argv = [docker, *subcommand, "--name", instance.container]
    for key, value in discovery_labels_for(instance.container).items():
        argv += ["--label", f"{key}={value}"]
    argv += [
        "--read-only",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        OPERATOR_TMPFS,
        "--init",
        "--stop-timeout",
        str(STOP_TIMEOUT_S),
        "--restart",
        "no",
        "--mount",
        _volume_mount(instance.volume),
        "--entrypoint",
        "agent",
        image,
        *WORKER_COMMAND,
    ]
    return argv


def image_id_argv(docker: str, container: str) -> list[str]:
    return [docker, "inspect", "--format", "{{.Image}}", container]


def start_argv(docker: str, container: str) -> list[str]:
    return [docker, "start", container]


def running_argv(docker: str, container: str) -> list[str]:
    return [docker, "inspect", "--format", "{{.State.Running}}", container]


def identity_argv(docker: str, container: str) -> list[str]:
    """The online ``identity`` read, as the producer suite sends it."""
    return [docker, "exec", "--user", EXEC_USER, container, AGENTCTL, "--contract", "1", "identity"]


def remove_argvs(docker: str, instance: Instance) -> list[list[str]]:
    """Remove the container, then its volume; both succeed when already gone."""
    return [
        [docker, "rm", "-f", instance.container],
        [docker, "volume", "rm", "-f", instance.volume],
    ]


def run_docker(argv: list[str], stdin: str | None = None) -> DockerResult:
    completed = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    return DockerResult(completed.returncode, completed.stdout, completed.stderr)


def _new_name() -> str:
    return f"coding-agent-conformance-{secrets.token_hex(4)}"


class Harness:
    """Dispatches one invocation and remembers the instance in ``state_file``."""

    def __init__(
        self,
        *,
        run: Runner,
        docker: str,
        image: str,
        state_file: Path,
        new_name: Callable[[], str] = _new_name,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        settle_timeout: float = SETTLE_TIMEOUT_S,
    ) -> None:
        self.run = run
        self.docker = docker
        self.image = image
        self.state_file = state_file
        self.new_name = new_name
        self.clock = clock
        self.sleep = sleep
        self.settle_timeout = settle_timeout

    # -- invocation ------------------------------------------------------

    def handle(self, argv: Sequence[str]) -> tuple[dict[str, Any], int]:
        """Answer one invocation: the reply document and the process exit code."""
        verb = argv[0] if argv else None
        try:
            verb, params = self._parse(argv)
            result = self._dispatch(verb, params)
        except HarnessError as exc:
            return self._error(verb, exc)
        except Exception as exc:  # one document, whatever broke
            return self._error(verb, HarnessError("failed", f"harness error: {exc}"))
        return {"harness": documents.HARNESS_VERSION, "verb": verb, "ok": True, "result": result}, 0

    def _parse(self, argv: Sequence[str]) -> tuple[str, dict[str, Any]]:
        if len(argv) != 2:
            raise HarnessError("usage", "usage: harness <verb> '<request-json>'")
        verb, raw = argv
        try:
            request = json.loads(raw)
        except ValueError as exc:
            raise HarnessError("usage", f"request is not JSON: {exc}") from exc
        if isinstance(request, dict) and request.get("verb") != verb:
            raise HarnessError(
                "usage", f"argv verb {verb!r} does not match request verb {request.get('verb')!r}"
            )
        problems = documents.validate_harness_request(request)
        if problems:
            raise HarnessError("usage", "; ".join(problems))
        params: dict[str, Any] = request["params"]
        return verb, params

    def _dispatch(self, verb: str, params: dict[str, Any]) -> dict[str, Any]:
        if verb == "setup":
            return self.setup(params)
        if verb == "teardown":
            return self.teardown()
        if verb == "start-container":
            return self.start_container()
        raise HarnessError(
            "unsupported",
            f"the conformance harness does not implement {verb!r} yet (#816)",
            {"what": "verb", "name": verb},
        )

    def _error(self, verb: str | None, exc: HarnessError) -> tuple[dict[str, Any], int]:
        error: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            error["details"] = exc.details
        reply: dict[str, Any] = {"harness": documents.HARNESS_VERSION}
        if verb is not None:
            reply["verb"] = verb
        reply.update(ok=False, error=error)
        return reply, documents.HARNESS_EXIT_CODES[exc.code]

    # -- verbs -----------------------------------------------------------

    def setup(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("config"):
            raise HarnessError(
                "unsupported",
                "coding-agent has no native setup knobs",
                {"what": "parameter", "name": "config"},
            )
        if self._load() is not None:
            raise HarnessError("failed", "an instance from an earlier setup still exists; teardown first")
        repository: str = params["repository"]
        started = params.get("started", True) is not False
        name = self.new_name()
        instance = Instance(container=name, volume=f"{name}-state")
        self._save(instance)
        try:
            self._docker(volume_create_argv(self.docker, instance.volume))
            self._docker(
                write_configuration_argv(self.docker, self.image, instance.volume),
                stdin=workflow_configuration(repository),
            )
            self._docker(instance_argv(self.docker, self.image, instance, started=started))
            image_id = self._docker(image_id_argv(self.docker, instance.container)).stdout.strip()
            if started:
                self._settle(instance.container)
        except HarnessError:
            # Best effort: the first failure is the one reported. Should the
            # removal fail too, the state file stays for a later teardown.
            with contextlib.suppress(HarnessError):
                self._remove(instance)
            raise
        return {
            "container": instance.container,
            "image": image_id,
            "volumes": [{"name": instance.volume, "path": STATE_DIR}],
            "exec_user": EXEC_USER,
            "repository": repository,
            "capabilities": sorted(ADVERTISED_CAPABILITIES),
        }

    def teardown(self) -> dict[str, Any]:
        instance = self._load()
        if instance is None:
            return {"removed": False}
        self._remove(instance)
        return {"removed": True}

    def start_container(self) -> dict[str, Any]:
        instance = self._load()
        if instance is None:
            raise HarnessError("failed", "there is no instance to start; run setup first")
        self._docker(start_argv(self.docker, instance.container))
        self._settle(instance.container)
        return {"running": True}

    # -- helpers ---------------------------------------------------------

    def _docker(self, argv: list[str], stdin: str | None = None) -> DockerResult:
        answered = self.run(argv, stdin)
        if answered.exit_code != 0:
            raise HarnessError(
                "failed",
                f"{' '.join(argv[:3])} exited {answered.exit_code}: {answered.stderr.strip()}",
            )
        return answered

    def _settle(self, container: str) -> None:
        """Wait until the started Worker serves ``identity`` or its container has exited."""
        deadline = self.clock() + self.settle_timeout
        while True:
            running = self._docker(running_argv(self.docker, container)).stdout.strip()
            if running != "true":
                return
            if self.run(identity_argv(self.docker, container), None).exit_code == 0:
                return
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed",
                    f"the Worker in {container} neither answered identity nor exited"
                    f" within {self.settle_timeout:g}s",
                )
            self.sleep(SETTLE_POLL_S)

    def _remove(self, instance: Instance) -> None:
        """Remove the instance; the state is forgotten only once both are gone."""
        for argv in remove_argvs(self.docker, instance):
            self._docker(argv)
        self.state_file.unlink(missing_ok=True)

    def _load(self) -> Instance | None:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return Instance(container=raw["container"], volume=raw["volume"])

    def _save(self, instance: Instance) -> None:
        self.state_file.write_text(
            json.dumps({"container": instance.container, "volume": instance.volume}),
            encoding="utf-8",
        )


def default_state_file() -> Path:
    return Path(tempfile.gettempdir()) / "coding-agent-conformance-harness.json"


def main(argv: Sequence[str] | None = None) -> int:
    env = os.environ
    state = env.get(STATE_ENV)
    harness = Harness(
        run=run_docker,
        docker=env.get(DOCKER_ENV, "docker"),
        image=env.get(IMAGE_ENV, DEFAULT_IMAGE),
        state_file=Path(state) if state else default_state_file(),
    )
    reply, code = harness.handle(list(sys.argv[1:] if argv is None else argv))
    sys.stdout.write(json.dumps(reply) + "\n")
    return code
