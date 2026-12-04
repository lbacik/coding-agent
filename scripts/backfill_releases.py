"""Backfill GitHub Releases for the historical ``v*`` tags.

A maintainer script, run locally with an authenticated ``gh`` once
``.github/release.yml`` is on ``main``::

    python3 scripts/backfill_releases.py --dry-run
    python3 scripts/backfill_releases.py

It does, in this order:

1. Adds missing categorising labels to merged pull requests, using the shared
   rule in ``release_labels.py`` (imported, never copied). Labels are only
   ever added.
2. Creates a Release for every ``v*`` tag that has none, in ascending semver
   order: ``name == tag``, notes generated with an explicit
   ``previous_tag_name`` (the tag just before it in semver order), not marked
   latest, neither draft nor prerelease.
3. Marks the highest-semver Release as latest.

GitHub's categoriser reads ``.github/release.yml`` from the commit of the tag
being described, and the historical tags predate that file, so
``generate-notes`` returns a flat list for them. The script therefore takes
only the pull request list from ``generate-notes`` and groups it into
Features / Fixes / Other changes itself, with :func:`categorize` (the rule in
``.github/release.yml``). Tags pushed after the file landed are released by
the tag-push GitHub Actions workflow with GitHub's own categoriser.

All notes are fetched and rendered before the first change, so a failing
request aborts the run with nothing changed.
The run is idempotent: a second run finds nothing to do. ``--dry-run``
changes nothing; it prints the plan, the category counts and the rendered
notes (the ``generate-notes`` probe).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO

# ``scripts/`` is not a package: make the sibling modules importable when the
# file runs as ``python3 scripts/backfill_releases.py`` or is loaded by path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from release_labels import labels_to_add
from release_tags import sort_tags_semver

#: Release-note categories in ``.github/release.yml`` order: the first match
#: wins and an empty label set means the ``*`` catch-all.
CATEGORIES: tuple[tuple[str, frozenset[str]], ...] = (
    ("Features", frozenset({"enhancement"})),
    ("Fixes", frozenset({"bug"})),
    ("Other changes", frozenset()),
)

#: PR labels that keep a change out of the release notes entirely.
EXCLUDED_LABELS: frozenset[str] = frozenset({"documentation", "skip-changelog"})

HIDDEN = "hidden"

#: The ``*`` category: where a PR without a categorising label lands.
_CATCH_ALL = CATEGORIES[-1][0]

_WHATS_CHANGED = "## What's Changed"
_PR_ENTRY_RE = re.compile(r"^\* .* in https://github\.com/\S+/pull/(\d+)\s*$")


@dataclass(frozen=True)
class PullRequest:
    """A merged pull request as the planner needs it."""

    number: int
    body: str | None
    head_branch: str
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReleaseInfo:
    """A GitHub Release that already exists."""

    tag: str
    is_latest: bool = False


@dataclass(frozen=True)
class LabelOp:
    number: int
    labels: tuple[str, ...]


@dataclass(frozen=True)
class ReleaseOp:
    tag: str
    previous_tag: str | None


@dataclass(frozen=True)
class BackfillPlan:
    label_ops: tuple[LabelOp, ...] = ()
    release_ops: tuple[ReleaseOp, ...] = ()
    mark_latest: str | None = None

    @property
    def is_empty(self) -> bool:
        """True when there is nothing to change: a re-run after a full apply."""
        return not self.label_ops and not self.release_ops and self.mark_latest is None


# --- planning layer (pure) ----------------------------------------------


def plan_backfill(
    tags: Iterable[str],
    releases: Iterable[ReleaseInfo],
    prs: Iterable[PullRequest],
    issue_labels: Mapping[int, Iterable[str]],
) -> BackfillPlan:
    """Plan label, Release and latest changes. Pure: no I/O."""
    label_ops = tuple(
        LabelOp(pr.number, tuple(sorted(add)))
        for pr in prs
        if (add := labels_to_add(pr.body, pr.head_branch, issue_labels, pr.labels))
    )

    releases = list(releases)
    released = {release.tag for release in releases}
    ordered = sort_tags_semver(tags)
    release_ops = tuple(
        ReleaseOp(tag, ordered[index - 1] if index > 0 else None)
        for index, tag in enumerate(ordered)
        if tag not in released
    )

    mark_latest: str | None = None
    if ordered:
        current = next((release.tag for release in releases if release.is_latest), None)
        if current != ordered[-1]:
            mark_latest = ordered[-1]

    return BackfillPlan(label_ops=label_ops, release_ops=release_ops, mark_latest=mark_latest)


def categorize(labels: Iterable[str]) -> str:
    """Return the release-note category of a PR's labels, as release.yml does."""
    names = set(labels)
    if names & EXCLUDED_LABELS:
        return HIDDEN
    for title, wanted in CATEGORIES:
        if not wanted or names & wanted:
            return title
    raise AssertionError("CATEGORIES must end with a catch-all")


def final_labels(prs: Iterable[PullRequest], plan: BackfillPlan) -> dict[int, tuple[str, ...]]:
    """Return each PR's labels as they will be after the planned additions."""
    added = {op.number: op.labels for op in plan.label_ops}
    return {pr.number: tuple(sorted({*pr.labels, *added.get(pr.number, ())})) for pr in prs}


def count_categories(prs: Iterable[PullRequest], plan: BackfillPlan) -> dict[str, int]:
    """Count merged PRs per release-note category after the planned labels."""
    counts = {title: 0 for title, _ in CATEGORIES} | {HIDDEN: 0}
    for labels in final_labels(prs, plan).values():
        counts[categorize(labels)] += 1
    return counts


def render_notes(flat_body: str, labels_by_pr: Mapping[int, Iterable[str]]) -> str:
    """Group the PR entries of generated notes into the release.yml categories.

    Only the entries under ``## What's Changed`` are regrouped; any other
    section (``## New Contributors``) and the ``**Full Changelog**`` line are
    kept as they are. A line there that is neither an entry nor a heading is
    kept under the catch-all category. Notes without entries come back
    unchanged.
    """
    lines = flat_body.splitlines()
    try:
        start = lines.index(_WHATS_CHANGED)
    except ValueError:
        return flat_body
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ") or lines[i].startswith("**Full Changelog**")),
        len(lines),
    )
    if not any(_PR_ENTRY_RE.match(line) for line in lines[start + 1 : end]):
        return flat_body

    sections: dict[str, list[str]] = {title: [] for title, _ in CATEGORIES}
    for line in lines[start + 1 : end]:
        match = _PR_ENTRY_RE.match(line)
        if match is not None:
            category = categorize(labels_by_pr.get(int(match.group(1)), ()))
            if category != HIDDEN:
                sections[category].append(line)
        elif line.strip() and not line.startswith("### "):
            sections[_CATCH_ALL].append(line)

    parts = lines[:start]
    if any(sections.values()):
        parts.append(_WHATS_CHANGED)
        for title, section in sections.items():
            if section:
                parts += [f"### {title}", *section, ""]
    parts += lines[end:]
    return "\n".join(parts).strip() + "\n"


def categorised_sections(notes: Iterable[str]) -> list[str]:
    """Return the label-matched section titles (not the catch-all) in ``notes``."""
    lines = "\n".join(notes).splitlines()
    return [title for title, labels in CATEGORIES if labels and f"### {title}" in lines]


# --- gh I/O layer -------------------------------------------------------


class GhError(RuntimeError):
    """A ``gh`` command failed."""


class GitHubPort(Protocol):
    """What the run needs from GitHub. :class:`GhCli` is the real one."""

    def list_tags(self) -> list[str]: ...

    def list_releases(self) -> list[ReleaseInfo]: ...

    def list_merged_prs(self) -> list[PullRequest]: ...

    def list_issue_labels(self) -> dict[int, tuple[str, ...]]: ...

    def generate_notes(self, tag: str, previous_tag: str | None) -> str: ...

    def add_labels(self, number: int, labels: tuple[str, ...]) -> None: ...

    def create_release(self, tag: str, notes: str) -> None: ...

    def mark_latest(self, tag: str) -> None: ...


#: Upper bound for list commands; far above this repository's history.
_LIST_LIMIT = 10000


class GhCli:
    """The ``gh`` command line. Only I/O lives here."""

    def __init__(self, repo: str | None = None) -> None:
        self.env = dict(os.environ)
        if repo:
            # GH_REPO also resolves the {owner}/{repo} placeholders of `gh api`.
            self.env["GH_REPO"] = repo

    def _gh(self, *args: str, input_text: str | None = None) -> str:
        command = ["gh", *args]
        result = subprocess.run(command, capture_output=True, text=True, input=input_text, env=self.env, check=False)
        if result.returncode != 0:
            raise GhError(f"{' '.join(command[:4])} ... failed: {result.stderr.strip()}")
        return result.stdout

    def list_tags(self) -> list[str]:
        out = self._gh("api", "repos/{owner}/{repo}/tags", "--paginate", "--jq", ".[].name")
        return [line for line in out.splitlines() if line]

    def list_releases(self) -> list[ReleaseInfo]:
        out = self._gh("release", "list", "--limit", str(_LIST_LIMIT), "--json", "tagName,isLatest")
        return [ReleaseInfo(item["tagName"], bool(item.get("isLatest"))) for item in json.loads(out or "[]")]

    def list_merged_prs(self) -> list[PullRequest]:
        out = self._gh(
            "pr", "list", "--state", "merged", "--limit", str(_LIST_LIMIT), "--json", "number,body,headRefName,labels"
        )
        return [
            PullRequest(
                number=item["number"],
                body=item.get("body"),
                head_branch=item.get("headRefName") or "",
                labels=tuple(label["name"] for label in item.get("labels") or ()),
            )
            for item in json.loads(out or "[]")
        ]

    def list_issue_labels(self) -> dict[int, tuple[str, ...]]:
        out = self._gh("issue", "list", "--state", "all", "--limit", str(_LIST_LIMIT), "--json", "number,labels")
        return {
            item["number"]: tuple(label["name"] for label in item.get("labels") or ())
            for item in json.loads(out or "[]")
        }

    def generate_notes(self, tag: str, previous_tag: str | None) -> str:
        # A read: POST .../generate-notes only renders notes, it stores nothing.
        args = ["api", "-X", "POST", "repos/{owner}/{repo}/releases/generate-notes", "-f", f"tag_name={tag}"]
        if previous_tag is not None:
            args += ["-f", f"previous_tag_name={previous_tag}"]
        return self._gh(*args, "--jq", ".body")

    def add_labels(self, number: int, labels: tuple[str, ...]) -> None:
        # POST .../labels adds to the existing labels; it never removes one.
        fields = [arg for label in labels for arg in ("-f", f"labels[]={label}")]
        self._gh("api", "-X", "POST", f"repos/{{owner}}/{{repo}}/issues/{number}/labels", *fields)

    def create_release(self, tag: str, notes: str) -> None:
        # Neither --draft nor --prerelease: a stable Release.
        self._gh(
            "release", "create", tag, "--verify-tag", "--title", tag, "--notes-file", "-", "--latest=false",
            input_text=notes,
        )

    def mark_latest(self, tag: str) -> None:
        self._gh("release", "edit", tag, "--latest")


# --- the run ------------------------------------------------------------


def _print_plan(plan: BackfillPlan, counts: Mapping[str, int], out: TextIO) -> None:
    print("Label additions:", file=out)
    for op in plan.label_ops:
        print(f"  #{op.number}: +{', +'.join(op.labels)}", file=out)
    if not plan.label_ops:
        print("  (none)", file=out)
    print("Releases to create:", file=out)
    for op in plan.release_ops:
        print(f"  {op.tag} (previous_tag_name: {op.previous_tag or 'none'})", file=out)
    if not plan.release_ops:
        print("  (none)", file=out)
    print(f"Mark latest: {plan.mark_latest or '(unchanged)'}", file=out)
    print("Merged PRs per category: " + ", ".join(f"{name} {count}" for name, count in counts.items()), file=out)


def run(github: GitHubPort, *, dry_run: bool, out: TextIO) -> int:
    """Plan the backfill, then print it (``dry_run``) or apply it."""
    prs = github.list_merged_prs()
    plan = plan_backfill(github.list_tags(), github.list_releases(), prs, github.list_issue_labels())
    _print_plan(plan, count_categories(prs, plan), out)
    if plan.is_empty:
        print("Nothing to do.", file=out)
        return 0

    labels_by_pr = final_labels(prs, plan)
    notes = {
        op.tag: render_notes(github.generate_notes(op.tag, op.previous_tag), labels_by_pr) for op in plan.release_ops
    }
    if notes:
        found = categorised_sections(notes.values())
        print(f"generate-notes probe: sections found: {', '.join(found) or 'none'}", file=out)
        if not found:
            # Not fatal: a later re-run may only have Releases of uncategorised
            # changes left. The first --dry-run is where this is checked.
            print("Warning: the rendered notes have no Features or Fixes section.", file=out)

    if dry_run:
        for tag, body in notes.items():
            print(f"\n--- notes for {tag} ---\n{body}", file=out)
        return 0

    for label_op in plan.label_ops:
        print(f"Adding {', '.join(label_op.labels)} to #{label_op.number}.", file=out)
        github.add_labels(label_op.number, label_op.labels)
    for release_op in plan.release_ops:
        print(f"Creating Release {release_op.tag}.", file=out)
        github.create_release(release_op.tag, notes[release_op.tag])
    if plan.mark_latest is not None:
        print(f"Marking {plan.mark_latest} as latest.", file=out)
        github.mark_latest(plan.mark_latest)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill GitHub Releases for historical v* tags.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and notes; change nothing.")
    parser.add_argument("--repo", help="OWNER/REPO (default: the repository of the current directory).")
    args = parser.parse_args(argv)
    try:
        return run(GhCli(args.repo), dry_run=args.dry_run, out=sys.stdout)
    except GhError as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
