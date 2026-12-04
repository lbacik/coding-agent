"""Semver ordering of ``v*`` release tags.

The tag-push GitHub Actions workflow (``.github/workflows/release.yml``) uses
it to find the tag before the one being released, for
``--notes-start-tag``. ``scripts/backfill_releases.py`` uses it to order
historical Releases and chain their ``previous_tag_name``. Tags are compared
numerically, never lexically: ``v0.5.10`` comes after ``v0.5.9``.

Only plain ``vMAJOR.MINOR.PATCH`` tags take part; any other tag is ignored.

Command line (tag names on stdin, one per line)::

    git tag --list 'v*' | release_tags.py previous v0.5.8

prints the previous tag, or nothing when there is none.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable

_SEMVER_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def semver_key(tag: str) -> tuple[int, int, int] | None:
    """Return ``(major, minor, patch)``, or ``None`` for a non-semver tag."""
    match = _SEMVER_TAG_RE.match(tag)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def sort_tags_semver(tags: Iterable[str]) -> list[str]:
    """Return the semver tags among ``tags`` in ascending order."""
    return [tag for _, tag in _keyed(tags)]


def _keyed(tags: Iterable[str]) -> list[tuple[tuple[int, int, int], str]]:
    """Return ``(semver key, tag)`` pairs for the semver tags, ascending."""
    return sorted((key, tag) for tag in tags if (key := semver_key(tag)) is not None)


def previous_tag(tags: Iterable[str], tag: str) -> str | None:
    """Return the highest semver tag in ``tags`` below ``tag``, if any.

    ``tag`` itself need not be in ``tags``. Raise ``ValueError`` when ``tag``
    is not a plain semver tag.
    """
    key = semver_key(tag)
    if key is None:
        raise ValueError(f"{tag!r} is not a vMAJOR.MINOR.PATCH tag")
    earlier = [candidate for candidate_key, candidate in _keyed(tags) if candidate_key < key]
    return earlier[-1] if earlier else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Semver ordering of v* release tags.")
    commands = parser.add_subparsers(dest="command", required=True)
    previous = commands.add_parser("previous", help="Print the tag before TAG (tags on stdin).")
    previous.add_argument("tag")
    args = parser.parse_args(argv)

    tags = [line.strip() for line in sys.stdin if line.strip()]
    try:
        found = previous_tag(tags, args.tag)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if found is not None:
        print(found)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
