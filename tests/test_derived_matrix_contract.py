"""A derived image generates its Matrix with the shipped generator.

Contract: the base image ships the Supported Toolchain Matrix generator at
``/opt/coding-agent/generate-toolchain-matrix.py`` and carries no Matrix. A
derived image provisions only its Target Project's toolchains, then runs the
shipped generator with an explicit ``--runtime`` selection. This pins the
Python-only half of that contract without Docker: a ``--runtime python``
selection records only Python (even when every other toolchain is on PATH),
and ``agent config validate`` accepts a matching Project Profile against
that Matrix — with the Matrix provably loaded, not skipped — while a
mismatching profile is rejected.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import types
from pathlib import Path

import pytest

from coding_agent.cli import run_config_validate_command
from coding_agent.profile.toolchain import TOOLCHAIN_MATRIX_ENV

PYTHON_PROFILE = """schema: 2
language: python
working_directory: .
toolchain:
  python: "3.13"
  package_manager: uv
commands:
  bootstrap: "uv sync --frozen"
  test_all: "uv run pytest -q --junit-xml={evidence_dir}/test_all.xml"
  test_targeted: "uv run pytest -q --junit-xml={evidence_dir}/test_targeted.xml {path}"
evidence:
  format: junit-xml
  test_all: "{evidence_dir}/test_all.xml"
  test_targeted: "{evidence_dir}/test_targeted.xml"
checks: none
services: []
"""

PHP_PROFILE = """schema: 2
language: php
working_directory: .
toolchain:
  php: "8.4"
  package_manager: composer
commands:
  bootstrap: "composer install --no-interaction --no-progress"
  test_all: "vendor/bin/phpunit --log-junit {evidence_dir}/test_all.xml"
  test_targeted: "vendor/bin/phpunit --log-junit {evidence_dir}/test_targeted.xml {path}"
evidence:
  format: junit-xml
  test_all: "{evidence_dir}/test_all.xml"
  test_targeted: "{evidence_dir}/test_targeted.xml"
checks: none
services: []
"""

MIN_CONFIG = """version: 4
target:
  kind: github
  repository: o/r
  base-branch: main
  token-env: GITHUB_TOKEN
  profile: PROFILE_NAME
models:
  m:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: low
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 1.0, output: 1.0, cache-read: 1.0, cache-write: 1.0}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000
workflows:
  w:
    model: m
    input: {type: issue, label: impl}
    limits: {cost-usd: 1.0, effective-tokens: 1500000, tool-calls: 10.0, wall-clock-minutes: 10.0}
    start: s
    steps:
      s:
        operation: check-readiness
        routes:
          ready: {end: completed}
          not-ready: {end: blocked}
          error: {end: failed}
          limit-exceeded: {end: failed}
"""


def load_generator() -> types.ModuleType:
    path = Path(__file__).resolve().parent.parent / "scripts" / "generate-toolchain-matrix.py"
    spec = importlib.util.spec_from_file_location("generate_toolchain_matrix", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_environment(
    monkeypatch: pytest.MonkeyPatch,
    generator: types.ModuleType,
    *,
    present: dict[str, str],
) -> None:
    """Fake ``shutil.which``/``subprocess.run`` so `present` maps a binary
    name to its ``--version`` stdout; anything absent is treated as missing."""

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}" if name in present else None

    def fake_run(
        command: list[str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert capture_output and text and check
        return subprocess.CompletedProcess(command, 0, present[command[0]], "")

    monkeypatch.setattr(generator.shutil, "which", fake_which)
    monkeypatch.setattr(generator.subprocess, "run", fake_run)


PYTHON_ONLY_ENVIRONMENT = {
    "python3": "Python 3.13.9",
    "uv": "uv 0.5.29",
}

FULL_ENVIRONMENT = {
    "python3": "Python 3.13.9",
    "uv": "uv 0.5.29",
    "php": "8.4.27",
    "composer": "Composer version 2.8.9",
    "node": "v22.23.2",
    "pnpm": "9.15.4",
    "npm": "10.9.4",
}


def _write_python_only_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, present: dict[str, str]
) -> Path:
    """Run the shipped generator the way a Python-only derived image does."""
    generator = load_generator()
    _fake_environment(monkeypatch, generator, present=dict(present))
    matrix = generator.build_matrix(["python"])
    assert set(matrix["toolchains"]) == {"python"}
    path = tmp_path / "toolchain-matrix.json"
    path.write_text(json.dumps(matrix, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_profile_config(tmp_path: Path, profile_text: str) -> Path:
    (tmp_path / "project-profile.yml").write_text(profile_text, encoding="utf-8")
    path = tmp_path / "workflow.yml"
    path.write_text(
        MIN_CONFIG.replace("PROFILE_NAME", "project-profile.yml"), encoding="utf-8"
    )
    return path


def test_python_only_selection_records_only_python(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Python-only derived image's Matrix contains only Python."""
    _write_python_only_matrix(monkeypatch, tmp_path, present=dict(PYTHON_ONLY_ENVIRONMENT))


def test_python_only_selection_omits_other_runtimes_on_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit selection never leaks the base image's other runtimes: even
    with every toolchain on PATH, ``--runtime python`` records only Python."""
    _write_python_only_matrix(monkeypatch, tmp_path, present=dict(FULL_ENVIRONMENT))


def test_config_validate_accepts_matching_profile_against_generated_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A matching Project Profile validates against the generated Matrix.

    The absence of the missing-Matrix notice proves the Matrix was actually
    loaded: without one, validation would still pass while skipping the
    toolchain check.
    """
    matrix = _write_python_only_matrix(
        monkeypatch, tmp_path, present=dict(PYTHON_ONLY_ENVIRONMENT)
    )
    monkeypatch.setenv(TOOLCHAIN_MATRIX_ENV, str(matrix))
    config = _write_profile_config(tmp_path, PYTHON_PROFILE)

    assert run_config_validate_command(config) == 0
    captured = capsys.readouterr()
    assert "config validate: OK" in captured.out
    assert "no Supported Toolchain Matrix" not in captured.out
    assert "FAILED" not in captured.err


def test_config_validate_rejects_mismatching_profile_against_generated_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A PHP profile is rejected against a Python-only generated Matrix."""
    matrix = _write_python_only_matrix(
        monkeypatch, tmp_path, present=dict(PYTHON_ONLY_ENVIRONMENT)
    )
    monkeypatch.setenv(TOOLCHAIN_MATRIX_ENV, str(matrix))
    config = _write_profile_config(tmp_path, PHP_PROFILE)

    assert run_config_validate_command(config) == 1
    assert "config validate: FAILED" in capsys.readouterr().err
