"""Unit tests for ``scripts/backfill_releases.py``.

The planning layer is pure and the ``gh`` layer sits behind a small port, so
these tests drive the whole run against an in-memory fake: no ``gh`` process
and no network call is ever made.
"""

from __future__ import annotations

import io
import types
from dataclasses import replace
from typing import Any

import pytest
from support.scripts import load_script


@pytest.fixture(scope="module")
def backfill() -> types.ModuleType:
    return load_script("backfill_releases.py")


def _pr(backfill: types.ModuleType, number: int, body: str = "", branch: str = "feat/x", labels: tuple[str, ...] = ()) -> Any:
    return backfill.PullRequest(number=number, body=body, head_branch=branch, labels=labels)


def _notes(*numbers: int, extra: str = "") -> str:
    lines = ["## What's Changed"]
    lines += [f"* Change {n} by @dev in https://github.com/o/r/pull/{n}" for n in numbers]
    lines += ["", *([extra, ""] if extra else []), "**Full Changelog**: https://github.com/o/r/compare/a...b"]
    return "\n".join(lines) + "\n"


class FakeGitHub:
    """In-memory GitHub: reads return the stored state, writes change it."""

    def __init__(
        self,
        backfill: types.ModuleType,
        *,
        tags: list[str],
        releases: list[Any] | None = None,
        prs: list[Any] | None = None,
        issue_labels: dict[int, tuple[str, ...]] | None = None,
        notes: dict[str, str] | None = None,
    ) -> None:
        self.backfill = backfill
        self.tags = tags
        self.releases: list[Any] = list(releases or [])
        self.prs: dict[int, Any] = {pr.number: pr for pr in prs or []}
        self.issue_labels = issue_labels or {}
        self.notes = notes or {}
        self.writes: list[tuple[Any, ...]] = []
        self.notes_requests: list[tuple[str, str | None]] = []

    def list_tags(self) -> list[str]:
        return list(self.tags)

    def list_releases(self) -> list[Any]:
        return list(self.releases)

    def list_merged_prs(self) -> list[Any]:
        return list(self.prs.values())

    def list_issue_labels(self) -> dict[int, tuple[str, ...]]:
        return dict(self.issue_labels)

    def generate_notes(self, tag: str, previous_tag: str | None) -> str:
        self.notes_requests.append((tag, previous_tag))
        return self.notes.get(tag, "**Full Changelog**: https://github.com/o/r/commits/" + tag)

    def add_labels(self, number: int, labels: tuple[str, ...]) -> None:
        self.writes.append(("add_labels", number, labels))
        pr = self.prs[number]
        self.prs[number] = replace(pr, labels=tuple(sorted(set(pr.labels) | set(labels))))

    def create_release(self, tag: str, notes: str) -> None:
        self.writes.append(("create_release", tag, notes))
        self.releases.append(self.backfill.ReleaseInfo(tag=tag, is_latest=False))

    def mark_latest(self, tag: str) -> None:
        self.writes.append(("mark_latest", tag))
        self.releases = [replace(r, is_latest=r.tag == tag) for r in self.releases]


# --- planning layer -----------------------------------------------------


def test_releases_are_planned_in_semver_order(backfill: types.ModuleType) -> None:
    tags = ["v0.5.10", "v0.5.9", "v0.4.11", "v0.4.9", "v0.5.0"]

    plan = backfill.plan_backfill(tags, [], [], {})

    assert [op.tag for op in plan.release_ops] == ["v0.4.9", "v0.4.11", "v0.5.0", "v0.5.9", "v0.5.10"]


def test_previous_tag_name_chains_and_the_first_tag_has_none(backfill: types.ModuleType) -> None:
    plan = backfill.plan_backfill(["v0.2.0", "v0.1.0", "v0.10.0"], [], [], {})

    assert [(op.tag, op.previous_tag) for op in plan.release_ops] == [
        ("v0.1.0", None),
        ("v0.2.0", "v0.1.0"),
        ("v0.10.0", "v0.2.0"),
    ]


def test_tags_that_already_have_a_release_are_skipped(backfill: types.ModuleType) -> None:
    releases = [backfill.ReleaseInfo("v0.1.0"), backfill.ReleaseInfo("v0.3.0")]

    plan = backfill.plan_backfill(["v0.1.0", "v0.2.0", "v0.3.0", "v0.4.0"], releases, [], {})

    # The chain still runs through released tags.
    assert [(op.tag, op.previous_tag) for op in plan.release_ops] == [("v0.2.0", "v0.1.0"), ("v0.4.0", "v0.3.0")]


def test_non_semver_tags_get_no_release(backfill: types.ModuleType) -> None:
    plan = backfill.plan_backfill(["v0.1.0", "v0.2.0-rc1", "nightly"], [], [], {})

    assert [op.tag for op in plan.release_ops] == ["v0.1.0"]
    assert plan.mark_latest == "v0.1.0"


def test_labels_come_from_the_shared_rule(backfill: types.ModuleType) -> None:
    prs = [
        _pr(backfill, 1, "Closes #10"),
        _pr(backfill, 2, "Fixes #11 and closes #12"),
        _pr(backfill, 3, "", branch="docs/readme"),
        _pr(backfill, 4, "Closes #13"),
    ]
    issue_labels = {10: ("enhancement", "ready-for-agent"), 11: ("bug",), 12: ("enhancement",), 13: ("needs-triage",)}

    plan = backfill.plan_backfill([], [], prs, issue_labels)

    assert [(op.number, op.labels) for op in plan.label_ops] == [
        (1, ("enhancement",)),
        (2, ("bug", "enhancement")),
        (3, ("documentation",)),
    ]


def test_pr_labels_that_are_already_there_are_skipped(backfill: types.ModuleType) -> None:
    prs = [_pr(backfill, 1, "Closes #10", labels=("bug",)), _pr(backfill, 2, "Closes #10", labels=("bug", "enhancement"))]

    plan = backfill.plan_backfill([], [], prs, {10: ("bug", "enhancement")})

    assert [(op.number, op.labels) for op in plan.label_ops] == [(1, ("enhancement",))]


def test_latest_is_the_highest_semver_tag(backfill: types.ModuleType) -> None:
    plan = backfill.plan_backfill(["v0.5.9", "v0.5.10", "v0.4.11"], [], [], {})

    assert plan.mark_latest == "v0.5.10"


def test_latest_is_not_planned_when_already_set(backfill: types.ModuleType) -> None:
    releases = [backfill.ReleaseInfo("v0.5.9"), backfill.ReleaseInfo("v0.5.10", is_latest=True)]

    plan = backfill.plan_backfill(["v0.5.9", "v0.5.10"], releases, [], {})

    assert plan.mark_latest is None
    assert plan.is_empty


def test_latest_moves_off_a_lower_tag(backfill: types.ModuleType) -> None:
    releases = [backfill.ReleaseInfo("v0.5.9", is_latest=True), backfill.ReleaseInfo("v0.5.10")]

    assert backfill.plan_backfill(["v0.5.9", "v0.5.10"], releases, [], {}).mark_latest == "v0.5.10"


def test_no_tags_plans_nothing(backfill: types.ModuleType) -> None:
    assert backfill.plan_backfill([], [], [], {}).is_empty


@pytest.mark.parametrize(
    ("labels", "category"),
    [
        (("enhancement",), "Features"),
        (("bug",), "Fixes"),
        (("enhancement", "bug"), "Features"),
        ((), "Other changes"),
        (("ready-for-agent",), "Other changes"),
        (("documentation",), "hidden"),
        (("enhancement", "skip-changelog"), "hidden"),
    ],
)
def test_categorize_follows_release_yml(backfill: types.ModuleType, labels: tuple[str, ...], category: str) -> None:
    assert backfill.categorize(labels) == category


def test_category_counts_include_planned_labels(backfill: types.ModuleType) -> None:
    prs = [
        _pr(backfill, 1, "Closes #10"),
        _pr(backfill, 2, "Closes #11"),
        _pr(backfill, 3, "", labels=("enhancement",)),
        _pr(backfill, 4, "", branch="docs/x"),
        _pr(backfill, 5, ""),
    ]
    plan = backfill.plan_backfill([], [], prs, {10: ("enhancement",), 11: ("bug",)})

    assert backfill.count_categories(prs, plan) == {"Features": 2, "Fixes": 1, "Other changes": 1, "hidden": 1}


# --- note rendering -----------------------------------------------------


def test_render_notes_groups_entries_by_category_in_release_yml_order(backfill: types.ModuleType) -> None:
    flat = _notes(1, 2, 3, 4, 5)
    labels = {1: ("bug",), 2: ("enhancement",), 3: (), 4: ("documentation",), 5: ("enhancement",)}

    rendered = backfill.render_notes(flat, labels)

    assert rendered == (
        "## What's Changed\n"
        "### Features\n"
        "* Change 2 by @dev in https://github.com/o/r/pull/2\n"
        "* Change 5 by @dev in https://github.com/o/r/pull/5\n"
        "\n"
        "### Fixes\n"
        "* Change 1 by @dev in https://github.com/o/r/pull/1\n"
        "\n"
        "### Other changes\n"
        "* Change 3 by @dev in https://github.com/o/r/pull/3\n"
        "\n"
        "**Full Changelog**: https://github.com/o/r/compare/a...b\n"
    )


def test_render_notes_keeps_new_contributors_out_of_the_categories(backfill: types.ModuleType) -> None:
    contributors = "## New Contributors\n* @newbie made their first contribution in https://github.com/o/r/pull/2"
    flat = _notes(1, 2, extra=contributors)

    rendered = backfill.render_notes(flat, {1: ("bug",), 2: ("enhancement",)})

    assert rendered.count("pull/2") == 2
    assert "### Features\n* Change 2 by @dev in https://github.com/o/r/pull/2\n" in rendered
    assert rendered.index("## New Contributors") > rendered.index("### Fixes")
    assert "### Other changes" not in rendered


def test_render_notes_regroups_notes_that_are_already_categorised(backfill: types.ModuleType) -> None:
    flat = (
        "## What's Changed\n### Other Changes\n"
        "* Change 1 by @dev in https://github.com/o/r/pull/1\n\n"
        "**Full Changelog**: https://github.com/o/r/compare/a...b\n"
    )

    rendered = backfill.render_notes(flat, {1: ("bug",)})

    assert "### Other Changes" not in rendered
    assert "### Fixes\n* Change 1" in rendered


def test_render_notes_keeps_unrecognised_lines_under_other_changes(backfill: types.ModuleType) -> None:
    flat = (
        "## What's Changed\n"
        "* Change 1 by @dev in https://github.com/o/r/pull/1\n"
        "* Direct commit abc123 by @dev\n\n"
        "**Full Changelog**: https://github.com/o/r/compare/a...b\n"
    )

    rendered = backfill.render_notes(flat, {1: ("bug",)})

    assert "### Other changes\n* Direct commit abc123 by @dev\n" in rendered
    assert "### Fixes\n* Change 1" in rendered


def test_render_notes_without_entries_is_unchanged(backfill: types.ModuleType) -> None:
    flat = "**Full Changelog**: https://github.com/o/r/commits/v0.1.0"

    assert backfill.render_notes(flat, {}) == flat


def test_render_notes_with_only_hidden_entries_drops_whats_changed(backfill: types.ModuleType) -> None:
    rendered = backfill.render_notes(_notes(1), {1: ("documentation",)})

    assert rendered == "**Full Changelog**: https://github.com/o/r/compare/a...b\n"


# --- the whole run, against the fake ------------------------------------


def _history(backfill: types.ModuleType) -> FakeGitHub:
    return FakeGitHub(
        backfill,
        tags=["v0.1.0", "v0.1.10", "v0.1.9"],
        releases=[backfill.ReleaseInfo("v0.1.0", is_latest=True)],
        prs=[
            _pr(backfill, 1, "Closes #20"),
            _pr(backfill, 2, "Fixes #21", labels=("bug",)),
            _pr(backfill, 3, "", branch="docs/guide"),
        ],
        issue_labels={20: ("enhancement", "ready-for-agent"), 21: ("bug",)},
        notes={"v0.1.9": _notes(1, 3), "v0.1.10": _notes(2)},
    )


def _run(backfill: types.ModuleType, github: FakeGitHub, *, dry_run: bool) -> tuple[int, str]:
    out = io.StringIO()
    status = backfill.run(github, dry_run=dry_run, out=out)
    return status, out.getvalue()


def test_dry_run_changes_nothing_and_prints_the_plan(backfill: types.ModuleType) -> None:
    github = _history(backfill)

    status, output = _run(backfill, github, dry_run=True)

    assert status == 0
    assert github.writes == []
    assert "#1: +enhancement" in output
    assert "#3: +documentation" in output
    assert "#2:" not in output
    assert "v0.1.9 (previous_tag_name: v0.1.0)" in output
    assert "v0.1.10 (previous_tag_name: v0.1.9)" in output
    assert "Mark latest: v0.1.10" in output
    assert "Features 1, Fixes 1, Other changes 0, hidden 1" in output
    assert "generate-notes probe" in output
    assert "### Features" in output
    assert "### Fixes" in output
    assert github.notes_requests == [("v0.1.9", "v0.1.0"), ("v0.1.10", "v0.1.9")]


def test_run_applies_labels_then_releases_then_latest(backfill: types.ModuleType) -> None:
    github = _history(backfill)

    status, _ = _run(backfill, github, dry_run=False)

    assert status == 0
    assert [write[:2] for write in github.writes] == [
        ("add_labels", 1),
        ("add_labels", 3),
        ("create_release", "v0.1.9"),
        ("create_release", "v0.1.10"),
        ("mark_latest", "v0.1.10"),
    ]
    notes = {write[1]: write[2] for write in github.writes if write[0] == "create_release"}
    assert "### Features\n* Change 1" in notes["v0.1.9"]
    assert "pull/3" not in notes["v0.1.9"]
    assert "### Fixes\n* Change 2" in notes["v0.1.10"]


def test_second_run_creates_nothing(backfill: types.ModuleType) -> None:
    github = _history(backfill)
    _run(backfill, github, dry_run=False)
    writes = len(github.writes)

    status, output = _run(backfill, github, dry_run=False)

    assert status == 0
    assert len(github.writes) == writes
    assert "Nothing to do." in output


def test_notes_without_categories_warn_but_do_not_block_the_run(backfill: types.ModuleType) -> None:
    # A re-run may only have a Release of uncategorised changes left to create.
    github = FakeGitHub(
        backfill,
        tags=["v0.1.0", "v0.2.0"],
        releases=[backfill.ReleaseInfo("v0.1.0", is_latest=True)],
        prs=[_pr(backfill, 1, "")],
        notes={"v0.2.0": _notes(1)},
    )

    status, output = _run(backfill, github, dry_run=False)

    assert status == 0
    assert "sections found: none" in output
    assert "Warning" in output
    assert [write[:2] for write in github.writes] == [("create_release", "v0.2.0"), ("mark_latest", "v0.2.0")]


def test_a_failing_notes_request_aborts_before_any_write(backfill: types.ModuleType) -> None:
    github = _history(backfill)

    def broken(tag: str, previous_tag: str | None) -> str:
        raise backfill.GhError("gh api failed: HTTP 502")

    github.generate_notes = broken  # type: ignore[method-assign]

    with pytest.raises(backfill.GhError):
        _run(backfill, github, dry_run=False)
    assert github.writes == []
