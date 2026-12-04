"""Unit tests for ``scripts/release_tags.py``: semver ordering of ``v*`` tags.

The tag-push GitHub Actions workflow uses it to find the previous tag for
``--notes-start-tag``; ``scripts/backfill_releases.py`` uses it to order
historical Releases. Lexical order would put ``v0.5.10`` before ``v0.5.9``.
"""

from __future__ import annotations

import io
import types

import pytest
from support.scripts import load_script


@pytest.fixture(scope="module")
def release_tags() -> types.ModuleType:
    return load_script("release_tags.py")


def test_sorts_numerically_not_lexically(release_tags: types.ModuleType) -> None:
    tags = ["v0.5.10", "v0.5.9", "v0.10.0", "v0.4.11", "v1.0.0", "v0.5.0"]

    assert release_tags.sort_tags_semver(tags) == ["v0.4.11", "v0.5.0", "v0.5.9", "v0.5.10", "v0.10.0", "v1.0.0"]


def test_drops_tags_that_are_not_plain_semver(release_tags: types.ModuleType) -> None:
    tags = ["v0.5.9", "v1.0.0-rc1", "0.5.8", "vnext", "release-1", "v0.5"]

    assert release_tags.sort_tags_semver(tags) == ["v0.5.9"]


def test_semver_key_is_none_for_a_non_semver_tag(release_tags: types.ModuleType) -> None:
    assert release_tags.semver_key("v0.5.10") == (0, 5, 10)
    assert release_tags.semver_key("0.5.10") is None


def test_previous_tag_is_the_highest_lower_semver_tag(release_tags: types.ModuleType) -> None:
    tags = ["v0.5.10", "v0.5.9", "v0.4.11", "v0.5.11"]

    assert release_tags.previous_tag(tags, "v0.5.10") == "v0.5.9"
    assert release_tags.previous_tag(tags, "v0.5.9") == "v0.4.11"


def test_previous_tag_of_the_first_tag_is_none(release_tags: types.ModuleType) -> None:
    assert release_tags.previous_tag(["v0.2.0", "v0.1.0"], "v0.1.0") is None


def test_previous_tag_does_not_need_the_tag_in_the_list(release_tags: types.ModuleType) -> None:
    assert release_tags.previous_tag(["v0.5.7", "v0.4.0"], "v0.5.8") == "v0.5.7"


def test_previous_tag_rejects_a_non_semver_tag(release_tags: types.ModuleType) -> None:
    with pytest.raises(ValueError, match="v1.0.0-rc1"):
        release_tags.previous_tag(["v0.9.0"], "v1.0.0-rc1")


def test_cli_previous_prints_the_previous_tag(
    release_tags: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("v0.5.9\nv0.5.10\nv0.5.8\n"))

    assert release_tags.main(["previous", "v0.5.10"]) == 0
    assert capsys.readouterr().out == "v0.5.9\n"


def test_cli_previous_prints_nothing_without_an_earlier_tag(
    release_tags: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("v0.1.0\n"))

    assert release_tags.main(["previous", "v0.1.0"]) == 0
    assert capsys.readouterr().out == ""


def test_cli_previous_fails_for_a_non_semver_tag(
    release_tags: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("v0.1.0\n"))

    assert release_tags.main(["previous", "v0.2"]) != 0
    assert "v0.2" in capsys.readouterr().err
