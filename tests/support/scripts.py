"""Load repository scripts from ``scripts/`` by file path.

``scripts/`` is not a package: its files are repository tooling run directly
by GitHub Actions workflows and maintainers, so tests import them by path.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"


def load_script(filename: str, directory: Path = SCRIPTS_DIR) -> types.ModuleType:
    """Execute ``<directory>/<filename>`` (default ``scripts/``) as a fresh module."""
    path = directory / filename
    name = f"script_{path.stem.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered so dataclasses defined in the script can resolve their module.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
