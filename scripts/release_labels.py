"""Release-note labels for pull requests.

GitHub's generated release notes categorise changes by **pull request**
labels, while this repository triages work with **issue** labels. This module
holds the single rule that decides which labels a pull request gains: it
copies the categorising labels of every issue the PR body closes
(``Closes #N`` / ``Fixes #N``), and marks ``docs/*`` branches as
documentation.

It lives in ``scripts/``, outside ``src/coding_agent/``, because it is
repository policy, not product runtime. The ``release-labels`` GitHub Actions
workflow and ``scripts/backfill_releases.py`` both import this one function,
so the rule exists exactly once.

The rule only ever adds labels; it never asks to remove one.

Command line (used by the GitHub Actions workflow; the PR body is read from
stdin because it is untrusted text)::

    release_labels.py linked-issues < body
    release_labels.py labels-to-add --head-branch BRANCH \\
        [--issue-labels '{"12": ["bug"]}'] [--pr-labels '["bug"]'] < body
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable, Mapping

#: Issue labels copied onto the PR that closes the issue. They feed the
#: categories in ``.github/release.yml``; every other issue label is ignored.
COPIED_LABELS: frozenset[str] = frozenset({"bug", "enhancement", "documentation"})

#: PR head branches with this prefix are documentation changes and gain
#: this label.
DOCS_BRANCH_PREFIX = "docs/"
DOCS_LABEL = "documentation"

#: ``Closes #N`` / ``Fixes #N`` in any letter case, optionally with a colon.
#: Cross-repository references (``owner/repo#N``) never match.
_CLOSING_REFERENCE_RE = re.compile(r"\b(?:closes|fixes)\b:?\s*#(\d+)\b", re.IGNORECASE)


def linked_issue_numbers(pr_body: str | None) -> tuple[int, ...]:
    """Return the issues the body closes, once each, in body order."""
    numbers = (int(match.group(1)) for match in _CLOSING_REFERENCE_RE.finditer(pr_body or ""))
    return tuple(dict.fromkeys(numbers))


def labels_to_add(
    pr_body: str | None,
    head_branch: str | None,
    issue_labels: Mapping[int, Iterable[str]],
    pr_labels: Iterable[str] = (),
) -> set[str]:
    """Return the labels to add to a pull request; never a removal.

    ``issue_labels`` maps an issue number to that issue's labels. Only the
    issues ``pr_body`` closes count, and only their ``bug``, ``enhancement``
    and ``documentation`` labels are copied. A head branch starting with
    ``docs/`` adds ``documentation``. Labels already in ``pr_labels`` are
    left out of the result.
    """
    wanted: set[str] = set()
    for number in linked_issue_numbers(pr_body):
        wanted.update(label for label in issue_labels.get(number, ()) if label in COPIED_LABELS)
    if (head_branch or "").startswith(DOCS_BRANCH_PREFIX):
        wanted.add(DOCS_LABEL)
    return wanted - set(pr_labels)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release-note labels for a pull request.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("linked-issues", help="Print the issues the PR body (stdin) closes.")
    add = commands.add_parser("labels-to-add", help="Print the labels to add, comma-separated.")
    add.add_argument("--head-branch", default="")
    add.add_argument("--issue-labels", default="{}", help='JSON object: {"<issue>": [labels]}.')
    add.add_argument("--pr-labels", default="[]", help="JSON array of the PR's current labels.")
    args = parser.parse_args(argv)

    body = sys.stdin.read()
    if args.command == "linked-issues":
        for number in linked_issue_numbers(body):
            print(number)
        return 0

    issue_labels = {int(number): labels for number, labels in json.loads(args.issue_labels).items()}
    labels = labels_to_add(body, args.head_branch, issue_labels, json.loads(args.pr_labels))
    print(",".join(sorted(labels)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
