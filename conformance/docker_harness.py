"""The verb-protocol Conformance Harness over ``docker`` (issues #813, #816).

The pinned producer suite (``python -m agent_operator_contract.producer_suite
--harness conformance/harness``) drives the engine only through this harness:
``<harness> <verb> '<request-json>'``, one JSON reply and a newline on stdout,
harness protocol 1.4. It runs on the host and is not part of the image or the
installed package.

Verbs:

- ``setup`` creates a Managed Instance shaped like the reference deployment's
  ``worker`` service (``compose.yaml``): its Worker command (``--config`` and
  ``--bundle-dir`` point into the volume), the discovery labels, ``--read-only`` with a
  ``/tmp`` tmpfs, the operator socket tmpfs, ``--init``, the stop grace period,
  the ``agent`` exec user and a fresh state volume. The instance also gets a
  per-instance docker network and two sidecars on it: a fake GitHub API
  (``fake_github.py``) and a fake LiteLLM gateway (``fake_litellm.py``), run
  from bind-mounted host files so the base image needs no install. The volume
  receives a Workflow Configuration naming the requested ``repository``,
  pointing ``target.api-url`` at the fake tracker and the ``conformance``
  model at the fake gateway, plus the Skill Bundle prepared for that exact
  configuration; the Worker container joins the instance network
  with the fake ``GITHUB_TOKEN`` and model key in its environment, so Worker
  startup passes and the Probe (which inherits the container's networks and
  environment) can read the queue. The volume also receives a bare Git
  fixture (``git-fixture/<owner>/<repo>.git`` with one ``main`` commit);
  the Worker's Git transport is wired to it through git's
  ``url.<base>.insteadOf`` (``GIT_CONFIG_*``), so clone and fetch rewrite
  the canonical Code Host remote to the volume's file fixture without
  contacting public GitHub, and the fake tracker reports the fixture's real
  ``HEAD`` as its base-branch tip. No Run Ledger and no instance row are
  pre-created. ``started: false`` creates the containers without starting the
  Worker (an Unstarted Instance); the sidecars and the fixture still exist,
  so the Probe can read. Otherwise the Worker runs detached.
- ``teardown`` removes the Worker, both sidecars, the network, the volume and
  the host sidecar directory of the last ``setup``.
- ``start-container`` waits for any old Worker to exit, starts that Worker's
  container and waits for the fresh Worker to settle, so the next read sees
  ``starting`` rather than the old ``draining`` Worker (#869). It holds the
  startup gate first, so the Worker stays in ``starting`` until ``release``
  however fast it starts (#929).
- ``stop-container`` opens the startup gate, so a Worker still held in
  ``starting`` can act on the signal, and stops it (``docker stop``).
- ``terminate`` holds the model gate, sends the Worker ``SIGTERM``
  (``docker kill -s TERM``), opens the model gate and the startup gate so a
  blocked model or startup check returns promptly with the signal already
  observed, waits for the old Worker to exit and re-holds the model gate, so
  the next start observes a fresh Worker (#869).
- ``crash`` with ``point: now`` ``SIGKILL``s it; any other point is
  ``unsupported`` (``crash-point``): the engine has no one-shot crash hook.
- ``set-issue`` plants or drops an issue in the fake tracker's state file.
- ``set-tracker`` switches the fake tracker between whole (``ok``) and
  failing (``unavailable``) reads; ``partial`` is ``unsupported``
  (``tracker-state``): the engine cannot cut a queue read short.
- ``release`` answers ``released: true``, clears any ``during-export``
  hold so a paused export resumes and opens the startup gate, so a Worker
  held in ``starting`` finishes its startup (#929). With the gate open it
  restarts a stopped Worker once (``docker start`` plus the start settle, #863)
  so one scenario leaving the container stopped does not fail the next with
  the suite's JSON error, then waits for the Worker to leave ``starting``
  (polling ``status`` for ``instance.state``), even where Intake is already
  closed or nothing is eligible, so the suite's immediate read after
  ``release`` does not race startup; where the fake tracker holds an eligible
  issue and Intake is open it then waits for the Claim (polling ``status`` for
  ``current_attempt``), so the suite's immediate read after ``release`` does
  not race the Worker's poll loop either. The model gate stays held across
  ``release`` (#867), so an immediately responding model still leaves the
  active Attempt observable for the suite's read or control operation. A wait
  that never sees the Claim fails ``release`` with the Worker and sidecar
  logs, the last ``status`` read and the eligible issues (#861).
- ``grow-archive`` waits for the Attempt archive's ``transcript.jsonl`` to
  appear inside the Worker, then appends bytes; while a ``during-export``
  hold pauses the export the growth lands between its manifest snapshot and
  its file streaming, so the same export carries the torn read (1.4).
- ``hold`` at ``during-export`` pauses the next ``attempts export`` after its
  manifest is determined (signalled with ``export-manifest-ready`` on stderr)
  until ``release``; any other point is ``unsupported`` (``hold-point``).
- ``finish-attempt`` opens the model gate so the held Attempt finishes, waits
  for it to finish and re-arms the hold for the next Claim (#867); it reports
  the finished ``attempt_id`` with the requested ``native_outcome``, or the
  already-finished ``last_finished`` id where the Attempt finished between
  polls.
  ``hold-lock``,
  ``halt``, ``defer-publication`` and ``fail-finalization`` are
  ``unsupported`` (``verb``): the engine exposes no hook for them.

Whenever the harness starts the Worker it waits for the start to settle
(:meth:`Harness._settle`): ``identity`` answers over ``docker exec``, or the
container has exited. A ``release`` first restarts a stopped Worker once and
then waits for the Worker to leave ``starting``
(:meth:`Harness._wait_for_ready`), so the suite's readiness checks after a
restart do not race startup even where Intake is closed or nothing is
eligible; after ``start-container`` the startup gate keeps ``starting``
observable before ``release``, and ``recovering`` stays observable after it.
A start by ``setup`` or by ``release`` itself is not held.

Configuration comes from the environment, because the suite invokes the
harness with no extra arguments: ``CONFORMANCE_HARNESS_IMAGE`` (the image tag,
default ``coding-agent:deployment``), ``CONFORMANCE_HARNESS_DOCKER``
(default ``docker``) and ``CONFORMANCE_HARNESS_STATE`` (the file in which the
harness remembers the instance between invocations).
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from agent_operator_contract import documents

from coding_agent.agentctl import ADVERTISED_CAPABILITIES
from coding_agent.conformance.harness import EXEC_USER, discovery_labels_for

IMAGE_ENV = "CONFORMANCE_HARNESS_IMAGE"
DOCKER_ENV = "CONFORMANCE_HARNESS_DOCKER"
STATE_ENV = "CONFORMANCE_HARNESS_STATE"
DEFAULT_IMAGE = "coding-agent:deployment"

STATE_DIR = "/var/lib/coding-agent"
"""Where the image keeps the Worker's state; the instance's volume mounts here."""

EXPORT_HOLD_PATH = f"{STATE_DIR}/during-export.hold"
"""The state-volume flag an armed ``during-export`` hold creates (harness 1.4).

``attempts export`` in the Worker checks this flag: with it present the
export determines its manifest, emits ``export-manifest-ready`` to stderr
and waits before reading archive files until ``release`` removes the flag.
Offline exports (read-only volume) never honour it.
"""

CONFIG_PATH = f"{STATE_DIR}/workflows.yaml"
BUNDLE_DIR = f"{STATE_DIR}/skill-bundle"
"""Where the harness prepares the Skill Bundle matching its generated Workflow Configuration."""

POLICY_PATH = "/etc/coding-agent/skill-policy.json"
"""The reviewed skill policy the harness reuses; its unused reviews stay permitted."""

SKILL_HOME = "/home/agent"
"""The runtime user's home whose managed store the deployment is verified against."""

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
    POLICY_PATH,
    "--bundle-dir",
    BUNDLE_DIR,
    "--skill-home",
    SKILL_HOME,
)
"""``agent`` arguments of the ``worker`` service, after the ``agent`` entrypoint.

``--config`` and ``--bundle-dir`` differ from ``compose.yaml``: the Workflow
Configuration lives in the instance's volume so it can name the requested
repository and point at the instance's fake sidecars, and the Skill Bundle
is prepared in that same volume for the generated configuration, so the
Worker's startup verification sees matching requirements.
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

GITHUB_ALIAS = "github"
GITHUB_PORT = 8080
MODEL_ALIAS = "model"
MODEL_PORT = 8081
SIDECAR_DIR = "/sidecar"
FAKE_GITHUB_SCRIPT = "fake_github.py"
FAKE_LITELLM_SCRIPT = "fake_litellm.py"
FAKE_GITHUB_STATE_FILENAME = "fake-github.json"
"""The fake sidecars' DNS names, ports and bind-mount point inside the sidecars."""

MODEL_GATE_FILENAME = "model-gate"
GATE_HOLD = "hold"
GATE_PROCEED = "proceed"
MODEL_GATE_TIMEOUT_S = 25.0
"""The workflow-step hold keeping the Claim observable, and its bound (#867).

The model sidecar blocks its ``report_step_result`` answer while the gate
file says ``hold`` and proceeds when it says ``proceed`` (or after the
timeout, so a missing gate never hangs the Worker). ``setup`` creates the
gate held; ``release`` re-arms the hold before waiting for the Claim so an
immediately responding model still leaves the active Attempt observable for
the suite's read or control operation; ``finish-attempt`` opens the gate to
let the held Attempt finish and re-arms it afterwards.
"""

STARTUP_GATE_FILENAME = "startup-gate"
"""The gate keeping a restarted Worker in ``starting`` until ``release`` (#929).

The model sidecar holds back its answer to the Worker's ``provider-capability``
probe while this file says ``hold``. ``start-container`` holds it before the
Worker runs and ``release`` opens it. ``setup`` creates it open: only a start
through ``start-container`` is held.
"""

FAKE_GITHUB_TOKEN = "github_pat_conformance_fake_000000000000000000000001"
"""The fake tracker credential the Worker container carries (a ``github_pat_`` value)."""

MODEL_KEY_ENV = "CONFORMANCE_MODEL_KEY"
MODEL_KEY = "conformance-test-gateway-key"
"""The fake gateway credential name and value the Worker container carries."""

GIT_FIXTURE_DIR = f"{STATE_DIR}/git-fixture"
"""The state-volume directory holding the per-instance bare Git fixture."""

GIT_INSTEADOF_BASE = f"file://{GIT_FIXTURE_DIR}/"
"""The ``url.<base>`` the Worker rewrites Code Host remotes to (file fixture)."""

GIT_INSTEADOF_MATCH = "https://github.com/"
"""The Code Host prefix the fixture replaces (the canonical remote root)."""

GIT_CONFIG_COUNT_KEY = "GIT_CONFIG_COUNT"
GIT_CONFIG_KEY_KEY = "GIT_CONFIG_KEY_0"
GIT_CONFIG_VALUE_KEY = "GIT_CONFIG_VALUE_0"
"""The ``git config --global url.<base>.insteadOf`` trio carried on the Worker."""

AGENT_LOGIN = "conformance-agent"
AGENT_ID = 4242
SELECTION_LABEL = "agent:implement"
"""The fake tracker's Agent Identity and the Workflow's Selection Label."""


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
    """A ``version: 4`` Workflow Configuration naming ``repository`` (#816).

    ``target.api-url`` points at the instance's fake tracker and the
    ``conformance`` model is a LiteLLM gateway pin at the fake gateway, so
    the containerised Worker starts without real credentials. The idle sweep
    sleeps two seconds so the suite's reads settle quickly; the Workflow is
    the same single ``workspace-read`` step the #813 harness ran.
    """
    return f"""\
# Written by the conformance harness (conformance/harness, #813, #816).
version: 4

target:
  kind: github
  repository: {repository}
  base-branch: main
  token-env: GITHUB_TOKEN
  api-url: http://{GITHUB_ALIAS}:{GITHUB_PORT}

models:
  conformance:
    gateway: {{kind: litellm, url: http://{MODEL_ALIAS}:{MODEL_PORT}}}
    model: conformance
    endpoint: responses
    effort: medium
    api-key-env: {MODEL_KEY_ENV}
    prices-usd-per-mtok: {{input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000

worker:
  poll-interval-seconds: 2

workflows:
  {WORKFLOW}:
    model: conformance
    input: {{type: issue, label: {SELECTION_LABEL}}}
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


def network_name(container: str) -> str:
    """The per-instance docker network for ``container``."""
    return f"{container}-net"


def github_container(container: str) -> str:
    """The fake-tracker sidecar's container name for ``container``."""
    return f"{container}-github"


def model_container(container: str) -> str:
    """The fake-gateway sidecar's container name for ``container``."""
    return f"{container}-model"


def host_dir_for(container: str, base: Path) -> Path:
    """The host directory bind-mounted into the sidecars for ``container``."""
    return base / f"{container}-sidecars"


def _volume_mount(volume: str) -> str:
    return f"type=volume,src={volume},dst={STATE_DIR}"


def _bind_mount(host_dir: Path) -> str:
    return f"type=bind,src={host_dir},dst={SIDECAR_DIR}"


def volume_create_argv(docker: str, volume: str) -> list[str]:
    return [docker, "volume", "create", volume]


def network_create_argv(docker: str, network: str) -> list[str]:
    return [docker, "network", "create", network]


def network_rm_argv(docker: str, network: str) -> list[str]:
    return [docker, "network", "rm", network]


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


def prepare_bundle_argv(docker: str, image: str, volume: str) -> list[str]:
    """A throwaway container that prepares the harness Skill Bundle in the volume.

    The harness Workflow declares no skills, so the offline ``--mode installed``
    path generates the matching empty bundle without touching the network.
    """
    return [
        docker,
        "run",
        "--rm",
        "--network",
        "none",
        "--mount",
        _volume_mount(volume),
        "--entrypoint",
        "agent",
        image,
        "prepare-skill-bundle",
        "--mode",
        "installed",
        "--config",
        CONFIG_PATH,
        "--policy",
        POLICY_PATH,
        "--bundle-dir",
        BUNDLE_DIR,
        "--home",
        SKILL_HOME,
    ]


def sidecar_github_argv(docker: str, image: str, container: str, host_dir: Path) -> list[str]:
    """``docker run -d`` for the fake-tracker sidecar of ``container``."""
    return [
        docker,
        "run",
        "-d",
        "--name",
        github_container(container),
        "--network",
        network_name(container),
        "--network-alias",
        GITHUB_ALIAS,
        "--mount",
        _bind_mount(host_dir),
        "--restart",
        "no",
        "--entrypoint",
        "python3",
        image,
        f"{SIDECAR_DIR}/{FAKE_GITHUB_SCRIPT}",
        "--state",
        f"{SIDECAR_DIR}/{FAKE_GITHUB_STATE_FILENAME}",
        "--port",
        str(GITHUB_PORT),
        "--host",
        "0.0.0.0",
    ]


def sidecar_model_argv(docker: str, image: str, container: str, host_dir: Path) -> list[str]:
    """``docker run -d`` for the fake-gateway sidecar of ``container``."""
    return [
        docker,
        "run",
        "-d",
        "--name",
        model_container(container),
        "--network",
        network_name(container),
        "--network-alias",
        MODEL_ALIAS,
        "--mount",
        _bind_mount(host_dir),
        "--restart",
        "no",
        "--entrypoint",
        "python3",
        image,
        f"{SIDECAR_DIR}/{FAKE_LITELLM_SCRIPT}",
        "--port",
        str(MODEL_PORT),
        "--host",
        "0.0.0.0",
        "--gate-file",
        f"{SIDECAR_DIR}/{MODEL_GATE_FILENAME}",
        "--gate-timeout",
        f"{MODEL_GATE_TIMEOUT_S:g}",
        "--startup-gate-file",
        f"{SIDECAR_DIR}/{STARTUP_GATE_FILENAME}",
    ]


def git_fixture_bare_path(repository: str) -> str:
    """The container path of the bare fixture repo for ``repository`` (``o/r``)."""
    return f"{GIT_FIXTURE_DIR}/{repository}.git"


def git_fixture_script(repository: str) -> str:
    """A ``sh -c`` script that creates the bare fixture and prints its ``HEAD``.

    The fixture lives in the state volume, so it is isolated per instance
    and removed with the volume on teardown. One commit on ``main`` is
    enough: the Worker only clones and checks out the base branch, and the
    Workflow needs no Validation Contract (``workspace-read`` only), so no
    profile file is required. The script prints the new ``HEAD`` SHA, which
    the harness stores as the fake tracker's ``base_tip`` so the REST and
    Git fixtures agree.
    """
    quoted_repo = shlex.quote(repository)
    quoted_fixture = shlex.quote(git_fixture_bare_path(repository))
    return (
        "set -eu\n"
        f"repo={quoted_repo}\n"
        f"fixture={quoted_fixture}\n"
        'mkdir -p "$(dirname "$fixture")"\n'
        'work="$(mktemp -d)"\n'
        'git init -q --bare -b main "$fixture"\n'
        'git -C "$work" init -q -b main\n'
        'git -C "$work" config user.email "conformance@example.com"\n'
        'git -C "$work" config user.name "conformance"\n'
        'printf \'# conformance fixture for %s\\n\' "$repo" > "$work/README.md"\n'
        'git -C "$work" add README.md\n'
        'git -C "$work" commit -qm "conformance fixture"\n'
        'git -C "$work" remote add origin "$fixture"\n'
        'git -C "$work" push -q origin main\n'
        'git --git-dir="$fixture" rev-parse HEAD\n'
        'rm -rf "$work"\n'
    )


def git_fixture_create_argv(docker: str, image: str, volume: str, repository: str) -> list[str]:
    """A throwaway container that creates the Git fixture in the volume."""
    return [
        docker,
        "run",
        "--rm",
        "--mount",
        _volume_mount(volume),
        "--entrypoint",
        "sh",
        image,
        "-c",
        git_fixture_script(repository),
    ]


def parse_git_fixture_sha(output: str) -> str:
    """Validate the fixture's printed ``HEAD`` SHA (40 hex chars)."""
    sha = output.strip().splitlines()[-1].strip() if output.strip() else ""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise HarnessError("failed", f"the git fixture reported no commit SHA: {output.strip()!r}")
    return sha


def _parse_last_finished(raw_status: str | None) -> str | None:
    """The ``last_finished`` attempt id in a ``status`` read, if any (#867)."""
    if raw_status is None:
        return None
    try:
        document = json.loads(raw_status)
    except ValueError:
        return None
    result = document.get("result") if isinstance(document, dict) else None
    if not isinstance(result, dict):
        return None
    finished = result.get("last_finished")
    if not isinstance(finished, dict):
        return None
    raw_attempt = finished.get("attempt_id")
    if isinstance(raw_attempt, str) and raw_attempt:
        return raw_attempt
    return None


def git_config_env_args() -> list[str]:
    """The ``-e`` argv wiring the Worker's Git transport to the fixture.

    Production Git still derives its remote from the Code Host
    (``https://github.com/<owner>/<repo>.git``); git's
    ``url.<base>.insteadOf`` transparently rewrites that prefix to the
    volume's file fixture, so clone and fetch never contact public GitHub
    and need no real credentials. The redirect is harness wiring, not a
    Worker seam: the image reads only production inputs.
    """
    key = f"url.{GIT_INSTEADOF_BASE}.insteadOf"
    return [
        "-e",
        f"{GIT_CONFIG_COUNT_KEY}=1",
        "-e",
        f"{GIT_CONFIG_KEY_KEY}={key}",
        "-e",
        f"{GIT_CONFIG_VALUE_KEY}={GIT_INSTEADOF_MATCH}",
    ]


def instance_argv(docker: str, image: str, instance: Instance, *, started: bool) -> list[str]:
    """``docker run -d`` (or ``docker create``) for the ``worker``-shaped container."""
    subcommand = ["run", "-d"] if started else ["create"]
    argv = [docker, *subcommand, "--name", instance.container]
    for key, value in discovery_labels_for(instance.container).items():
        argv += ["--label", f"{key}={value}"]
    argv += [
        "--network",
        network_name(instance.container),
        "-e",
        f"GITHUB_TOKEN={FAKE_GITHUB_TOKEN}",
        "-e",
        f"{MODEL_KEY_ENV}={MODEL_KEY}",
    ]
    argv += git_config_env_args()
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


def stop_argv(docker: str, container: str) -> list[str]:
    return [docker, "stop", container]


def kill_argv(docker: str, container: str, signal: str) -> list[str]:
    return [docker, "kill", "-s", signal, container]


def grow_archive_argv(docker: str, container: str, transcript_path: str, append_bytes: int) -> list[str]:
    """Append ``append_bytes`` of padding to ``transcript_path`` inside ``container``."""
    return [
        docker,
        "exec",
        "--user",
        EXEC_USER,
        container,
        "sh",
        "-c",
        f"printf '%{append_bytes}s' '' >> '{transcript_path}'",
    ]


def export_hold_argv(docker: str, container: str) -> list[str]:
    """Arm the ``during-export`` pause inside ``container`` (harness 1.4)."""
    return [
        docker,
        "exec",
        "--user",
        EXEC_USER,
        container,
        "touch",
        EXPORT_HOLD_PATH,
    ]


def export_release_argv(docker: str, container: str) -> list[str]:
    """Clear the ``during-export`` pause inside ``container`` (harness 1.4)."""
    return [
        docker,
        "exec",
        "--user",
        EXEC_USER,
        container,
        "rm",
        "-f",
        EXPORT_HOLD_PATH,
    ]


def status_argv(docker: str, container: str) -> list[str]:
    """The online ``status`` read, as the producer suite sends it."""
    return [docker, "exec", "--user", EXEC_USER, container, AGENTCTL, "--contract", "1", "status"]


def transcript_exists_argv(docker: str, container: str, transcript_path: str) -> list[str]:
    """Probe whether the Attempt archive's ``transcript.jsonl`` exists yet."""
    return [
        docker,
        "exec",
        "--user",
        EXEC_USER,
        container,
        "test",
        "-f",
        transcript_path,
    ]


def running_argv(docker: str, container: str) -> list[str]:
    return [docker, "inspect", "--format", "{{.State.Running}}", container]


def exit_code_argv(docker: str, container: str) -> list[str]:
    return [docker, "inspect", "--format", "{{.State.ExitCode}}", container]


def logs_argv(docker: str, container: str) -> list[str]:
    return [docker, "logs", "--tail", "50", container]


def identity_argv(docker: str, container: str) -> list[str]:
    """The online ``identity`` read, as the producer suite sends it."""
    return [docker, "exec", "--user", EXEC_USER, container, AGENTCTL, "--contract", "1", "identity"]


def remove_argvs(docker: str, instance: Instance) -> list[list[str]]:
    """Remove the Worker, both sidecars, the network, then its volume."""
    container = instance.container
    return [
        [docker, "rm", "-f", container],
        [docker, "rm", "-f", github_container(container)],
        [docker, "rm", "-f", model_container(container)],
        [docker, "network", "rm", network_name(container)],
        [docker, "volume", "rm", "-f", instance.volume],
    ]


def run_docker(argv: list[str], stdin: str | None = None) -> DockerResult:
    completed = subprocess.run(argv, input=stdin, capture_output=True, text=True, check=False)
    return DockerResult(completed.returncode, completed.stdout, completed.stderr)


def _new_name() -> str:
    return f"coding-agent-conformance-{secrets.token_hex(4)}"


def _load_fake_github(conformance_dir: Path) -> ModuleType:
    """Import ``fake_github.py`` from the harness directory without installing it."""
    path = conformance_dir / FAKE_GITHUB_SCRIPT
    spec = importlib.util.spec_from_file_location("conformance_fake_github", path)
    if spec is None or spec.loader is None:
        raise HarnessError("failed", f"the fake tracker script is missing: {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except OSError as exc:
        raise HarnessError("failed", f"cannot load the fake tracker script: {exc}") from exc
    return module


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
        host_base: Path | None = None,
        conformance_dir: Path | None = None,
    ) -> None:
        self.run = run
        self.docker = docker
        self.image = image
        self.state_file = state_file
        self.new_name = new_name
        self.clock = clock
        self.sleep = sleep
        self.settle_timeout = settle_timeout
        self.host_base = host_base if host_base is not None else Path(tempfile.gettempdir())
        self.conformance_dir = (
            conformance_dir if conformance_dir is not None else Path(__file__).resolve().parent
        )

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
        if verb == "stop-container":
            return self.stop_container()
        if verb == "terminate":
            return self.terminate()
        if verb == "crash":
            return self.crash(params)
        if verb == "set-issue":
            return self.set_issue(params)
        if verb == "set-tracker":
            return self.set_tracker(params)
        if verb == "release":
            return self.release()
        if verb == "grow-archive":
            return self.grow_archive(params)
        if verb == "hold":
            point = params.get("point")
            if point == "during-export":
                return self.hold_during_export(params)
            raise HarnessError(
                "unsupported",
                f"this engine cannot pause at hold point {point!r}",
                {"what": "hold-point", "name": point},
            )
        if verb == "finish-attempt":
            return self.finish_attempt(params)
        if verb == "hold-lock":
            raise HarnessError(
                "unsupported",
                "this engine cannot lend its lock to the harness",
                {"what": "verb", "name": "hold-lock"},
            )
        if verb == "halt":
            raise HarnessError(
                "unsupported",
                "this engine cannot halt by decision",
                {"what": "verb", "name": "halt"},
            )
        if verb == "defer-publication":
            raise HarnessError(
                "unsupported",
                "this engine publishes synchronously, so there is nothing to defer",
                {"what": "verb", "name": "defer-publication"},
            )
        if verb == "fail-finalization":
            raise HarnessError(
                "unsupported",
                "this engine cannot fail finalization on demand",
                {"what": "verb", "name": "fail-finalization"},
            )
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
        host_dir = self._host_dir(name)
        try:
            self._docker(network_create_argv(self.docker, network_name(name)))
            self._docker(volume_create_argv(self.docker, instance.volume))
            fixture_sha = self._create_git_fixture(instance.volume, repository)
            self._prepare_host_dir(host_dir, repository, base_tip=fixture_sha)
            self._docker(
                write_configuration_argv(self.docker, self.image, instance.volume),
                stdin=workflow_configuration(repository),
            )
            self._docker(prepare_bundle_argv(self.docker, self.image, instance.volume))
            self._docker(sidecar_github_argv(self.docker, self.image, name, host_dir))
            self._docker(sidecar_model_argv(self.docker, self.image, name, host_dir))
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
        instance = self._require_instance("there is no instance to start; run setup first")
        container = instance.container
        # The previous shutdown (SIGTERM or stop) may still be exiting: wait for
        # the old Worker to leave before starting, so the settle below observes
        # the fresh Worker at ``starting`` instead of the old ``draining`` one.
        self._wait_for_exit(container, context="before restart")
        # Hold the gate across the restart so the next Claim after ``release``
        # stays observable for the suite's read or control operation (#867).
        self._ensure_gate_hold(container)
        # Hold startup too: the suite reads ``starting`` some time after this
        # verb returns, and only ``release`` may let the Worker past it (#929).
        self._set_startup_gate(container, GATE_HOLD)
        self._docker(start_argv(self.docker, container))
        self._settle(container)
        return {"running": True}

    def stop_container(self) -> dict[str, Any]:
        instance = self._require_instance("there is no instance to stop; run setup first")
        # A Worker blocked on the held startup probe cannot act on SIGTERM and
        # would sit out the whole stop grace period (#929). ``docker stop`` blocks
        # until the exit, and a separate signal before it would make its own
        # SIGTERM the second one, so the gate opens just before the stop.
        self._set_startup_gate(instance.container, GATE_PROCEED)
        self._docker(stop_argv(self.docker, instance.container))
        return {"running": False}

    def terminate(self) -> dict[str, Any]:
        instance = self._require_instance("there is no instance to terminate; run setup first")
        container = instance.container
        # Keep the Claim active until the signal lands: hold the gate so the
        # in-flight model cannot finish as done before shutdown is observed.
        self._ensure_gate_hold(container)
        self._docker(kill_argv(self.docker, container, "TERM"))
        # The signal is now sent, so let the blocked model return promptly: the
        # Worker observes shutdown at the next stop point and finalises the live
        # Attempt as interrupted instead of waiting out the gate timeout. The
        # same goes for a Worker still held in ``starting`` (#929).
        self._open_gate(container)
        self._set_startup_gate(container, GATE_PROCEED)
        self._wait_for_exit(container, context="after SIGTERM")
        # Re-arm the hold so the next Claim after the restart stays observable.
        self._ensure_gate_hold(container)
        return {"signal": "SIGTERM"}

    def crash(self, params: dict[str, Any]) -> dict[str, Any]:
        point = params.get("point")
        if point != "now":
            raise HarnessError(
                "unsupported",
                f"this engine cannot arm a crash at {point!r}",
                {"what": "crash-point", "name": point},
            )
        instance = self._require_instance("there is no instance to crash; run setup first")
        self._docker(kill_argv(self.docker, instance.container, "KILL"))
        return {"point": "now"}

    def set_issue(self, params: dict[str, Any]) -> dict[str, Any]:
        instance = self._require_instance("there is no instance to set an issue on; run setup first")
        issue = params["issue"]
        eligible = params["eligible"]
        title = params.get("title")
        fake_github = _load_fake_github(self.conformance_dir)
        try:
            fake_github.apply_set_issue(
                self._fake_state_path(instance.container),
                issue,
                eligible,
                SELECTION_LABEL,
                title=title,
            )
            # ``save_state`` already leaves the file world-writable; keep it so
            # the sidecar can replace it next across the UID boundary.
            os.chmod(self._fake_state_path(instance.container), 0o666)
        except (OSError, ValueError) as exc:
            raise HarnessError("failed", f"cannot set issue {issue}: {exc}") from exc
        return {"issue": issue, "eligible": eligible}

    def set_tracker(self, params: dict[str, Any]) -> dict[str, Any]:
        state = params.get("state")
        if state == "partial":
            raise HarnessError(
                "unsupported",
                "this engine cannot cut a tracker read short",
                {"what": "tracker-state", "name": "partial"},
            )
        instance = self._require_instance("there is no instance to set the tracker on; run setup first")
        fake_github = _load_fake_github(self.conformance_dir)
        try:
            fake_github.apply_set_tracker(
                self._fake_state_path(instance.container),
                state,
                reason=params.get("reason"),
            )
            # Keep the state world-writable across the UID boundary (see above).
            os.chmod(self._fake_state_path(instance.container), 0o666)
        except (OSError, ValueError) as exc:
            raise HarnessError("failed", f"cannot set tracker state {state}: {exc}") from exc
        return {"state": state}

    def release(self) -> dict[str, Any]:
        instance = self._require_instance("there is no instance to release; run setup first")
        # Resume a paused export first (best effort): the ``during-export``
        # hold file lives on the volume, so a stopped container leaves it
        # behind for the restart below to clear again.
        with contextlib.suppress(HarnessError):
            self._docker(export_release_argv(self.docker, instance.container))
        self._ensure_gate_hold(instance.container)
        self._set_startup_gate(instance.container, GATE_PROCEED)
        self._wait_for_claim(instance.container)
        with contextlib.suppress(HarnessError):
            self._docker(export_release_argv(self.docker, instance.container))
        return {"released": True}

    def hold_during_export(self, params: dict[str, Any]) -> dict[str, Any]:
        """Arm the ``during-export`` pause the torn-read needs (harness 1.4)."""
        if "phase" in params:
            raise HarnessError(
                "usage", "harness 'hold' phase is allowed only at native-phase"
            )
        scope = params.get("scope")
        if scope is not None and scope not in ("next", "active"):
            raise HarnessError(
                "usage", "harness 'hold' scope must be 'next' or 'active'"
            )
        instance = self._require_instance("there is no instance to hold; run setup first")
        container = instance.container
        snapshot, _ = self._status_snapshot(container)
        active_id: str | None = snapshot[0] if snapshot is not None else None
        effective = scope if scope is not None else ("active" if active_id else "next")
        if effective == "active" and not active_id:
            raise HarnessError("failed", "no active attempt to hold")
        self._docker(export_hold_argv(self.docker, container))
        return {"point": "during-export", "attempt_id": active_id}

    def finish_attempt(self, params: dict[str, Any]) -> dict[str, Any]:
        """Let a held Attempt finish and report it, so the suite stays green (#867).

        The model gate keeps the Claim active for the suite's read or control
        operation; once the scenario is ready (its ``finish-attempt`` call),
        the fixture opens the gate and waits for the Attempt to finish, then
        re-arms the hold for the next Claim. An Attempt that already finished
        between polls reports its ``last_finished`` id; with neither an active
        nor a finished Attempt the verb fails bounded with diagnostics.
        """
        instance = self._require_instance("there is no attempt to finish; run setup first")
        native_outcome = params.get("native_outcome")
        if not isinstance(native_outcome, str) or not native_outcome:
            raise HarnessError("failed", "finish-attempt needs a native_outcome")
        container = instance.container
        snapshot, raw_status = self._status_snapshot(container)
        current_id: str | None = None
        if snapshot is not None:
            current_id = snapshot[0]
        last_id = _parse_last_finished(raw_status)
        if current_id is None:
            if last_id is not None:
                self._ensure_gate_hold(container)
                return {"attempt_id": last_id, "native_outcome": native_outcome}
            raise HarnessError(
                "failed",
                self._finish_missing_message(container, raw_status),
            )
        attempt_id = current_id
        self._open_gate(container)
        deadline = self.clock() + self.settle_timeout
        last_status: str | None = raw_status
        while True:
            snapshot, raw_status = self._status_snapshot(container)
            if snapshot is not None:
                current_now = snapshot[0]
                if current_now is None or current_now != attempt_id:
                    self._ensure_gate_hold(container)
                    return {"attempt_id": attempt_id, "native_outcome": native_outcome}
                if raw_status is not None:
                    last_status = raw_status
            elif raw_status is not None:
                last_status = raw_status
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed",
                    self._finish_timeout_message(container, attempt_id, last_status),
                )
            self.sleep(SETTLE_POLL_S)

    def grow_archive(self, params: dict[str, Any]) -> dict[str, Any]:
        from coding_agent.operator.archive import archive_dir_for

        instance = self._require_instance("there is no archive to grow; run setup first")
        attempt_id = params.get("attempt_id")
        append_bytes = params["append_bytes"]
        if not isinstance(attempt_id, str) or not attempt_id:
            raise HarnessError("failed", "grow-archive needs the archive's attempt_id")
        try:
            fake_state = json.loads(self._fake_state_path(instance.container).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HarnessError("failed", f"cannot read the fake tracker state: {exc}") from exc
        repository = fake_state.get("repository")
        if not isinstance(repository, str) or not repository:
            raise HarnessError("failed", "the fake tracker state names no repository")
        try:
            transcript = str(archive_dir_for(Path(STATE_DIR), repository, attempt_id) / "transcript.jsonl")
        except ValueError as exc:
            raise HarnessError("failed", f"malformed attempt id {attempt_id!r}: {exc}") from exc
        self._wait_for_transcript(instance.container, transcript)
        self._docker(grow_archive_argv(self.docker, instance.container, transcript, append_bytes))
        return {"path": "transcript.jsonl", "appended_bytes": append_bytes}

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
                exit_code = self._docker(exit_code_argv(self.docker, container)).stdout.strip()
                logs = self._docker(logs_argv(self.docker, container))
                diagnostic = (logs.stdout + "\n" + logs.stderr).strip()
                if not diagnostic:
                    diagnostic = "(no logs)"
                # A failed Claim write surfaces in the sidecar: the fake tracker
                # logs its ``PermissionError`` traceback to stderr, which CI
                # never captured. Include its logs so a fixture write is visible.
                sidecar = github_container(container)
                sidecar_logs = self.run(logs_argv(self.docker, sidecar), None)
                sidecar_diagnostic = (
                    sidecar_logs.stdout + "\n" + sidecar_logs.stderr
                ).strip()
                if sidecar_diagnostic:
                    diagnostic = (
                        f"{diagnostic}\nsidecar {sidecar} logs:\n{sidecar_diagnostic}"
                    )
                raise HarnessError(
                    "failed",
                    f"the Worker in {container} exited {exit_code} before serving identity: "
                    f"{diagnostic}",
                )
            if self.run(identity_argv(self.docker, container), None).exit_code == 0:
                return
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed",
                    f"the Worker in {container} neither answered identity nor exited"
                    f" within {self.settle_timeout:g}s",
                )
            self.sleep(SETTLE_POLL_S)

    def _wait_for_exit(self, container: str, *, context: str) -> None:
        """Wait until the old Worker process has exited (``Running`` is false).

        ``context`` names the shutdown this exit belongs to (``"after SIGTERM"``
        or ``"before restart"``) for the bounded failure. A container that is
        already stopped returns at once; a Worker that never exits fails with
        the Worker and sidecar logs plus the last ``status`` read, so the CI
        failure names the shutdown that kept the old ``draining`` Worker alive
        instead of letting the next start observe it (#869).
        """
        deadline = self.clock() + self.settle_timeout
        last_status: str | None = None
        while True:
            running = self._docker(running_argv(self.docker, container)).stdout.strip()
            if running != "true":
                return
            _, raw_status = self._status_snapshot(container)
            if raw_status is not None:
                last_status = raw_status
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed",
                    self._exit_timeout_message(container, context, last_status),
                )
            self.sleep(SETTLE_POLL_S)

    def _exit_timeout_message(
        self, container: str, context: str, last_status: str | None
    ) -> str:
        """The bounded exit-wait failure for a shutdown that never finished (#869)."""
        worker_logs = self._container_logs(container)
        sidecar = github_container(container)
        sidecar_logs = self._container_logs(sidecar)
        if last_status is None:
            status_part = "no online status read succeeded"
        else:
            status_part = f"last status: {last_status.strip()}"
        return (
            f"the old Worker in {container} did not exit within "
            f"{self.settle_timeout:g}s {context}; {status_part}; "
            f"worker {container} logs:\n{worker_logs}\n"
            f"sidecar {sidecar} logs:\n{sidecar_logs}"
        )

    def _wait_for_ready(
        self, container: str, deadline: float
    ) -> tuple[str | None, str | None, str | None, str | None] | None:
        """Wait until the Worker leaves ``starting`` before answering ``release``.

        Polls online ``status`` for ``instance.state``, even where Intake is
        already closed or the tracker holds no eligible issue, so the suite's
        readiness checks after a restart do not all land during
        ``provider-capability``. A state other than ``starting`` — including
        ``recovering``, ``paused`` and ``idle`` — is ready enough to return:
        ``starting`` stays observable in the snapshot before ``release`` and
        ``recovering`` stays observable in the snapshot after it. A read that
        itself fails returns ``None`` at once, so an unreachable engine keeps
        the suite's restart path; a container that exited raises an
        actionable failure, as does a Worker stuck in ``starting`` past the
        deadline. A stopped container is restarted once before that failure,
        so one scenario leaving the Worker stopped does not fail the next
        with the suite's JSON error (#863).
        """
        restarted = False
        while True:
            running = self._docker(running_argv(self.docker, container)).stdout.strip()
            if running != "true":
                if not restarted:
                    restarted = True
                    try:
                        self._docker(start_argv(self.docker, container))
                    except HarnessError as exc:
                        raise HarnessError(
                            "failed",
                            f"could not restart the stopped Worker in {container}: "
                            f"{exc.message}",
                        ) from exc
                    try:
                        self._settle(container)
                    except HarnessError as exc:
                        raise HarnessError(
                            "failed",
                            f"the restarted Worker in {container} failed before "
                            f"leaving starting: {exc.message}",
                        ) from exc
                    continue
                exit_code = self._docker(exit_code_argv(self.docker, container)).stdout.strip()
                logs = self._docker(logs_argv(self.docker, container))
                diagnostic = (logs.stdout + "\n" + logs.stderr).strip()
                if not diagnostic:
                    diagnostic = "(no logs)"
                sidecar = github_container(container)
                sidecar_logs = self.run(logs_argv(self.docker, sidecar), None)
                sidecar_diagnostic = (
                    sidecar_logs.stdout + "\n" + sidecar_logs.stderr
                ).strip()
                if sidecar_diagnostic:
                    diagnostic = (
                        f"{diagnostic}\nsidecar {sidecar} logs:\n{sidecar_diagnostic}"
                    )
                raise HarnessError(
                    "failed",
                    f"the Worker in {container} exited {exit_code} before leaving starting: "
                    f"{diagnostic}",
                )
            snapshot, _ = self._status_snapshot(container)
            if snapshot is None:
                return None
            _, _, instance_state, startup_check = snapshot
            if instance_state != "starting":
                return snapshot
            if self.clock() >= deadline:
                check = f" (startup_check={startup_check!r})" if startup_check else ""
                raise HarnessError(
                    "failed",
                    f"the Worker in {container} never left starting{check}"
                    f" within {self.settle_timeout:g}s",
                )
            self.sleep(SETTLE_POLL_S)

    def _wait_for_claim(self, container: str) -> None:
        """Observe readiness and the Claim boundary before answering ``release``.

        First waits for the Worker to leave ``starting`` (see
        :meth:`Harness._wait_for_ready`), even where Intake is already closed
        or nothing is eligible. Where the fake tracker holds no eligible
        issue there is then nothing more to wait for (the suite's settle
        passes and stop-during-starting keeps its closed Intake). Where
        Intake is already closed there is no Claim to wait for either.
        Otherwise poll ``status`` until a ``current_attempt`` appears, so the
        suite's immediate read after ``release`` does not race the Worker's
        poll loop. A wait that never sees the Claim fails ``release`` with
        the Worker and sidecar logs, the last ``status`` read and the
        eligible issues, so the CI failure names the guard that kept the
        Claim from opening (#861).
        """
        deadline = self.clock() + self.settle_timeout
        ready = self._wait_for_ready(container, deadline)
        eligible = self._eligible_issues(container)
        if not eligible:
            return
        last_status: str | None = None
        if ready is not None:
            current_attempt_id, intake_state, _, _ = ready
            if current_attempt_id is not None:
                return
            if intake_state == "closed":
                return
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed", self._claim_timeout_message(container, eligible, last_status)
                )
            self.sleep(SETTLE_POLL_S)
        while True:
            snapshot, raw_status = self._status_snapshot(container)
            if snapshot is None:
                if raw_status is not None:
                    last_status = raw_status
                if self.clock() >= deadline:
                    raise HarnessError(
                        "failed", self._claim_timeout_message(container, eligible, last_status)
                    )
                self.sleep(SETTLE_POLL_S)
                continue
            current_attempt_id, intake_state, _, _ = snapshot
            if current_attempt_id is not None:
                return
            if intake_state == "closed":
                return
            if raw_status is not None:
                last_status = raw_status
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed", self._claim_timeout_message(container, eligible, last_status)
                )
            self.sleep(SETTLE_POLL_S)

    def _eligible_issues(self, container: str) -> list[int]:
        """The open eligible issue numbers in the fake tracker state."""
        try:
            state = json.loads(self._fake_state_path(container).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        issues = state.get("issues")
        if not isinstance(issues, dict):
            return []
        eligible: list[int] = []
        for stored in issues.values():
            if not isinstance(stored, dict):
                continue
            if stored.get("state") != "open":
                continue
            labels = stored.get("labels")
            if not (isinstance(labels, list) and SELECTION_LABEL in labels):
                continue
            number = stored.get("number")
            if isinstance(number, int):
                eligible.append(number)
        return sorted(eligible)

    def _has_eligible_issue(self, container: str) -> bool:
        """Whether the fake tracker currently holds an eligible open issue."""
        return bool(self._eligible_issues(container))

    def _container_logs(self, container: str) -> str:
        """The last ``docker logs`` lines of ``container``, never blank."""
        answered = self.run(logs_argv(self.docker, container), None)
        return (answered.stdout + "\n" + answered.stderr).strip() or "(no logs)"

    def _claim_timeout_message(
        self, container: str, eligible: list[int], last_status: str | None
    ) -> str:
        """The ``release`` failure naming why no Claim opened (#861)."""
        worker_logs = self._container_logs(container)
        sidecar = github_container(container)
        sidecar_logs = self._container_logs(sidecar)
        if last_status is None:
            status_part = "no online status read succeeded"
        else:
            status_part = f"last status: {last_status.strip()}"
        issues = ", ".join(str(number) for number in eligible)
        return (
            f"no Claim opened for the eligible issue(s) [{issues}] in {container} "
            f"within {self.settle_timeout:g}s (Intake never closed); {status_part}; "
            f"worker {container} logs:\n{worker_logs}\n"
            f"sidecar {sidecar} logs:\n{sidecar_logs}"
        )

    def _finish_missing_message(self, container: str, last_status: str | None) -> str:
        """The ``finish-attempt`` failure when there is no Attempt to finish (#867)."""
        worker_logs = self._container_logs(container)
        sidecar = github_container(container)
        sidecar_logs = self._container_logs(sidecar)
        if last_status is None:
            status_part = "no online status read succeeded"
        else:
            status_part = f"last status: {last_status.strip()}"
        return (
            f"no active attempt to finish in {container} "
            f"within {self.settle_timeout:g}s; {status_part}; "
            f"worker {container} logs:\n{worker_logs}\n"
            f"sidecar {sidecar} logs:\n{sidecar_logs}"
        )

    def _finish_timeout_message(
        self, container: str, attempt_id: str, last_status: str | None
    ) -> str:
        """The ``finish-attempt`` failure when a held Attempt never finishes (#867)."""
        worker_logs = self._container_logs(container)
        sidecar = github_container(container)
        sidecar_logs = self._container_logs(sidecar)
        if last_status is None:
            status_part = "no online status read succeeded"
        else:
            status_part = f"last status: {last_status.strip()}"
        return (
            f"attempt {attempt_id} in {container} never finished "
            f"within {self.settle_timeout:g}s after opening the gate; {status_part}; "
            f"worker {container} logs:\n{worker_logs}\n"
            f"sidecar {sidecar} logs:\n{sidecar_logs}"
        )

    def _status_snapshot(
        self, container: str
    ) -> tuple[tuple[str | None, str | None, str | None, str | None] | None, str | None]:
        """Read ``current_attempt``, ``intake.state`` and ``instance.state``.

        Returns the ``(attempt_id, intake_state, instance_state,
        startup_check)`` snapshot together with the raw ``status`` stdout for
        the Claim-timeout diagnostic: the snapshot is ``None`` where the
        ``status`` exec itself failed or the read cannot be parsed, and the
        raw read is ``None`` where the exec itself failed.
        """

        answered = self.run(status_argv(self.docker, container), None)
        if answered.exit_code != 0:
            return None, None
        try:
            document = json.loads(answered.stdout)
        except ValueError:
            return None, answered.stdout
        result = document.get("result") if isinstance(document, dict) else None
        if not isinstance(result, dict):
            return None, answered.stdout
        current = result.get("current_attempt")
        attempt_id: str | None = None
        if isinstance(current, dict):
            raw_attempt = current.get("attempt_id")
            if isinstance(raw_attempt, str) and raw_attempt:
                attempt_id = raw_attempt
        intake_state: str | None = None
        intake = result.get("intake")
        if isinstance(intake, dict):
            raw_state = intake.get("state")
            if isinstance(raw_state, str):
                intake_state = raw_state
        instance_state: str | None = None
        startup_check: str | None = None
        instance = result.get("instance")
        if isinstance(instance, dict):
            raw_instance = instance.get("state")
            if isinstance(raw_instance, str):
                instance_state = raw_instance
            raw_check = instance.get("startup_check")
            if isinstance(raw_check, str):
                startup_check = raw_check
        return (attempt_id, intake_state, instance_state, startup_check), answered.stdout

    def _wait_for_transcript(self, container: str, transcript_path: str) -> None:
        """Wait until the Attempt archive's transcript exists before growing it."""
        deadline = self.clock() + self.settle_timeout
        while True:
            if self.run(transcript_exists_argv(self.docker, container, transcript_path), None).exit_code == 0:
                return
            if self.clock() >= deadline:
                raise HarnessError(
                    "failed",
                    f"the archive for the attempt never appeared: {transcript_path}",
                )
            self.sleep(SETTLE_POLL_S)

    def _host_dir(self, container: str) -> Path:
        return host_dir_for(container, self.host_base)

    def _fake_state_path(self, container: str) -> Path:
        return self._host_dir(container) / FAKE_GITHUB_STATE_FILENAME

    def _gate_path(self, container: str) -> Path:
        """The host path of the model gate bind-mounted into the model sidecar."""
        return self._host_dir(container) / MODEL_GATE_FILENAME

    def _write_gate(self, container: str, value: str) -> None:
        """Hold or proceed the workflow step; best effort, never fails a verb."""
        try:
            path = self._gate_path(container)
            path.write_text(value + "\n", encoding="utf-8")
            os.chmod(path, 0o666)
        except OSError:
            pass

    def _ensure_gate_hold(self, container: str) -> None:
        """Re-arm the hold so the next Attempt stays observable after ``release``."""
        self._write_gate(container, GATE_HOLD)

    def _open_gate(self, container: str) -> None:
        """Let a held Attempt proceed once its scenario is ready."""
        self._write_gate(container, GATE_PROCEED)

    def _set_startup_gate(self, container: str, value: str) -> None:
        """Hold or open the startup gate; unlike the model gate a failure is reported.

        A start that silently went unheld would race the suite's read of
        ``starting`` again, and a gate that silently stayed held would look
        like a Worker stuck in ``starting`` (#929).
        """
        path = self._host_dir(container) / STARTUP_GATE_FILENAME
        try:
            path.write_text(value + "\n", encoding="utf-8")
        except OSError as exc:
            raise HarnessError("failed", f"cannot set the startup gate to {value}: {exc}") from exc

    def _prepare_host_dir(self, host_dir: Path, repository: str, *, base_tip: str) -> None:
        """Bind-mount sources and a fresh fake-tracker state for ``repository``."""
        try:
            host_dir.mkdir(parents=True, exist_ok=True)
            # The host user and the sidecar agent user (UID 1000) share this
            # bind-mounted directory across a UID boundary: the atomic
            # replacement in ``fake_github.save_state`` creates a sibling
            # ``.tmp`` file, which needs directory write permission from either
            # UID. Leave the directory world-writable.
            os.chmod(host_dir, 0o777)
            for script in (FAKE_GITHUB_SCRIPT, FAKE_LITELLM_SCRIPT):
                shutil.copy(self.conformance_dir / script, host_dir / script)
        except OSError as exc:
            raise HarnessError("failed", f"cannot prepare the sidecar directory: {exc}") from exc
        fake_github = _load_fake_github(self.conformance_dir)
        try:
            fake_github.init_state_file(
                repository,
                selection_label=SELECTION_LABEL,
                agent_login=AGENT_LOGIN,
                agent_id=AGENT_ID,
                path=host_dir / FAKE_GITHUB_STATE_FILENAME,
                base_tip=base_tip,
            )
            # The state file itself must stay world-writable so the sidecar
            # (a different UID) can replace it; the directory above already is.
            os.chmod(host_dir / FAKE_GITHUB_STATE_FILENAME, 0o666)
            # The workflow-step gate starts held so the first Claim stays
            # active for the suite's read or control operation (#867). The
            # model sidecar only reads it, but leave it world-writable like
            # the tracker state for the same UID-boundary reason.
            (host_dir / MODEL_GATE_FILENAME).write_text(GATE_HOLD + "\n", encoding="utf-8")
            os.chmod(host_dir / MODEL_GATE_FILENAME, 0o666)
            (host_dir / STARTUP_GATE_FILENAME).write_text(GATE_PROCEED + "\n", encoding="utf-8")
            # Only the harness writes this gate; the sidecar just reads it.
            os.chmod(host_dir / STARTUP_GATE_FILENAME, 0o644)
        except (OSError, ValueError) as exc:
            raise HarnessError("failed", f"cannot write the fake tracker state: {exc}") from exc

    def _create_git_fixture(self, volume: str, repository: str) -> str:
        """Create the bare Git fixture in ``volume`` and return its ``HEAD`` SHA."""
        answered = self._docker(
            git_fixture_create_argv(self.docker, self.image, volume, repository)
        )
        return parse_git_fixture_sha(answered.stdout)

    def _require_instance(self, message: str) -> Instance:
        instance = self._load()
        if instance is None:
            raise HarnessError("failed", message)
        return instance

    def _remove(self, instance: Instance) -> None:
        """Remove the instance; the state is forgotten only once everything is gone."""
        for argv in remove_argvs(self.docker, instance):
            self._docker(argv)
        shutil.rmtree(self._host_dir(instance.container), ignore_errors=True)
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
