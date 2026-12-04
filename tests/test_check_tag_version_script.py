"""Unit tests for ``scripts/check_tag_version.py``.

The tag-push GitHub Actions workflow runs it before publishing a Release: a
``v*`` tag must equal ``v`` + ``project.version`` from ``pyproject.toml``.
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest
from support.scripts import load_script


@pytest.fixture(scope="module")
def check_tag_version() -> types.ModuleType:
    return load_script("check_tag_version.py")


@pytest.fixture()
def pyproject(tmp_path: Path) -> Path:
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nname = "x"\nversion = "0.5.8"\n')
    return path


def test_matching_tag_passes(
    check_tag_version: types.ModuleType, pyproject: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_tag_version.check_tag("v0.5.8", pyproject) is None
    assert check_tag_version.main(["v0.5.8", str(pyproject)]) == 0
    assert capsys.readouterr().err == ""


def test_mismatching_tag_fails_with_a_clear_message(
    check_tag_version: types.ModuleType, pyproject: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_tag_version.main(["v0.5.9", str(pyproject)]) == 1

    err = capsys.readouterr().err
    assert "'v0.5.9'" in err
    assert "'0.5.8'" in err
    assert "expected 'v0.5.8'" in err


def test_tag_without_v_prefix_fails(
    check_tag_version: types.ModuleType, pyproject: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_tag_version.check_tag("0.5.8", pyproject) is not None
    assert check_tag_version.main(["0.5.8", str(pyproject)]) == 1
    assert "expected 'v0.5.8'" in capsys.readouterr().err


def test_defaults_to_the_repository_pyproject(check_tag_version: types.ModuleType) -> None:
    import tomllib

    repo_pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    version = tomllib.loads(repo_pyproject.read_text())["project"]["version"]

    assert check_tag_version.check_tag(f"v{version}", check_tag_version.DEFAULT_PYPROJECT) is None


def test_wrong_argument_count_is_a_usage_error(
    check_tag_version: types.ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check_tag_version.main([]) == 2
    assert "Usage" in capsys.readouterr().err
