"""Fail unless a release tag is exactly ``v`` + ``project.version``.

Usage: check_tag_version.py TAG [PYPROJECT]

The tag-push GitHub Actions workflow runs this before publishing a Release,
so a tag that disagrees with ``pyproject.toml`` publishes nothing. PYPROJECT
defaults to the repository's own ``pyproject.toml``.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

DEFAULT_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def check_tag(tag: str, pyproject: Path) -> str | None:
    """Return an error message when ``tag`` does not match, else ``None``."""
    version = tomllib.loads(pyproject.read_text())["project"]["version"]
    if tag == f"v{version}":
        return None
    return (
        f"Tag {tag!r} does not match project.version {version!r} in {pyproject} "
        f"(expected 'v{version}'). Nothing was published."
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not 1 <= len(args) <= 2:
        print(__doc__, file=sys.stderr)
        return 2
    pyproject = Path(args[1]) if len(args) == 2 else DEFAULT_PYPROJECT
    error = check_tag(args[0], pyproject)
    if error is not None:
        print(error, file=sys.stderr)
        return 1
    print(f"Tag {args[0]} matches project.version in {pyproject}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
