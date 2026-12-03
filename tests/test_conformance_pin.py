"""Producer conformance: every operator-contract pin names the same tag.

The pinned ``agent-operator-contract`` tag is recorded in four places: the
two ``contract-pin.txt`` files, the dependency in ``pyproject.toml`` /
``uv.lock`` and ``CONTRACT_PIN``. They drifted apart once (the pin files
stayed at ``v1.0.4`` after the dependency moved to ``v1.2.0``); this test
keeps them in step.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coding_agent.conformance import CONTRACT_PIN

ROOT = Path(__file__).resolve().parent.parent
PIN_FILES = (ROOT / "contract-pin.txt", ROOT / "conformance" / "contract-pin.txt")


def _read_pin_file(path: Path) -> tuple[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    commit = next(
        line.removeprefix("commit: ") for line in lines if line.startswith("commit: ")
    )
    return lines[0].strip(), commit.strip()


def _locked_source() -> tuple[str, str]:
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    match = re.search(r"agent-operator-contract\?rev=([^#\"]+)#([0-9a-f]{40})", lock)
    assert match is not None, "uv.lock has no agent-operator-contract git source"
    return match.group(1), match.group(2)


@pytest.mark.parametrize("path", PIN_FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_pin_file_matches_locked_dependency(path: Path) -> None:
    tag, commit = _read_pin_file(path)
    locked_tag, locked_commit = _locked_source()
    assert tag == CONTRACT_PIN
    assert (tag, commit) == (locked_tag, locked_commit)


def test_pyproject_pins_the_same_tag() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f"agent-operator-contract@{CONTRACT_PIN}" in pyproject
