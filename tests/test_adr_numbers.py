"""ADR filenames carry a unique four-digit number.

Parallel Workers can each pick the next free number and collide, leaving
two ADRs sharing one number (as 0050 did). This guard keeps the number a
unique prefix so citations stay unambiguous.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

ADR_DIR = Path(__file__).resolve().parent.parent / "docs" / "adr"
ADR_PREFIX = re.compile(r"^(\d{4})-.+\.md$")


def _adr_paths() -> list[Path]:
    return sorted(ADR_DIR.glob("*.md"))


def test_adr_filenames_have_four_digit_prefixes() -> None:
    prefixless = [path.name for path in _adr_paths() if ADR_PREFIX.match(path.name) is None]
    assert prefixless == []


def test_adr_numbers_are_unique() -> None:
    prefixes = [
        match.group(1)
        for path in _adr_paths()
        if (match := ADR_PREFIX.match(path.name)) is not None
    ]
    duplicates = sorted(number for number, count in Counter(prefixes).items() if count > 1)
    assert duplicates == []
