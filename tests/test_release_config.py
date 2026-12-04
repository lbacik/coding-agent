"""Structural checks on the release configuration under ``.github/``.

``.github/release.yml`` sets the categories of GitHub's generated release
notes; ``release-labels.yml`` copies issue labels onto pull requests;
``release.yml`` (a GitHub Actions workflow) publishes a Release per ``v*``
tag. These tests pin the parts the release notes depend on.
"""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.scripts import load_script

GITHUB_DIR = Path(__file__).resolve().parent.parent / ".github"


def _load(path: Path) -> dict[Any, Any]:
    data = yaml.safe_load(path.read_text())
    assert isinstance(data, dict)
    return data


def _triggers(actions_workflow: dict[Any, Any]) -> Any:
    # YAML 1.1 reads a bare `on:` key as the boolean True.
    return actions_workflow.get("on", actions_workflow.get(True))


@pytest.fixture(scope="module")
def backfill() -> types.ModuleType:
    return load_script("backfill_releases.py")


def test_release_notes_categories_and_exclusions() -> None:
    changelog = _load(GITHUB_DIR / "release.yml")["changelog"]

    assert [(c["title"], c["labels"]) for c in changelog["categories"]] == [
        ("Features", ["enhancement"]),
        ("Fixes", ["bug"]),
        ("Other changes", ["*"]),
    ]
    assert sorted(changelog["exclude"]["labels"]) == ["documentation", "skip-changelog"]


def test_backfill_categorize_mirrors_release_yml(backfill: types.ModuleType) -> None:
    changelog = _load(GITHUB_DIR / "release.yml")["changelog"]
    from_yaml = [(c["title"], frozenset(c["labels"]) - {"*"}) for c in changelog["categories"]]

    assert list(backfill.CATEGORIES) == from_yaml
    assert frozenset(changelog["exclude"]["labels"]) == backfill.EXCLUDED_LABELS


def test_release_labels_actions_workflow_triggers_and_permissions() -> None:
    actions_workflow = _load(GITHUB_DIR / "workflows" / "release-labels.yml")

    assert _triggers(actions_workflow) == {"pull_request": {"types": ["opened", "edited", "reopened"]}}
    assert actions_workflow["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "write"}
    for job in actions_workflow["jobs"].values():
        assert "permissions" not in job


def test_release_actions_workflow_runs_only_on_v_tags_apart_from_ci() -> None:
    actions_workflow = _load(GITHUB_DIR / "workflows" / "release.yml")

    assert _triggers(actions_workflow) == {"push": {"tags": ["v*"]}}
    assert actions_workflow["permissions"] == {"contents": "read"}
    assert "tags" not in str(_triggers(_load(GITHUB_DIR / "workflows" / "ci.yml")))


def test_only_the_publishing_job_can_write_and_it_waits_for_the_version_check() -> None:
    jobs = _load(GITHUB_DIR / "workflows" / "release.yml")["jobs"]

    writers = [name for name, job in jobs.items() if job.get("permissions", {}).get("contents") == "write"]
    assert writers == ["publish"]
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    assert jobs["publish"]["needs"] == "tag-version"
    assert "check_tag_version.py" in str(jobs["tag-version"]["steps"])


def test_publishing_job_uses_full_history_and_generated_notes() -> None:
    publish = _load(GITHUB_DIR / "workflows" / "release.yml")["jobs"]["publish"]
    steps = str(publish["steps"])

    checkout = next(step for step in publish["steps"] if str(step.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["fetch-depth"] == 0
    for fragment in ("--generate-notes", "--notes-start-tag", "release_tags.py previous", "gh release view"):
        assert fragment in steps
    for forbidden in ("--draft", "--prerelease"):
        assert forbidden not in steps
