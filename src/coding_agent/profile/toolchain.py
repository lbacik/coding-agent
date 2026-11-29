"""The Supported Toolchain Matrix: what the image provides, and where it is read from.

Contract: ``docs/contract/mvp-runtime-contract.md`` §7 (a toolchain
version outside the matrix is ``failed`` / ``unsupported-environment``) and
[ADR 0001](../../docs/adr/0001-pinned-toolchain-matrix.md).

MVP row ids: L2-12.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coding_agent.profile.schema import Toolchain


class MalformedToolchainMatrix(Exception):
    """`/opt/coding-agent/toolchain-matrix.json` (published by S1a) does not
    have the shape this module expects."""


@dataclass(frozen=True)
class SupportedToolchain:
    version: str
    package_managers: Mapping[str, str]
    """The package managers the image carries for this runtime, name to version."""


@dataclass(frozen=True)
class SupportedToolchainMatrix:
    """The image's own declaration of what it actually provides (ADR 0001),
    published at `/opt/coding-agent/toolchain-matrix.json` by S1a. Keyed by
    the same runtime names a `Toolchain` uses: "python", "php", "node"."""

    schema: int
    toolchains: Mapping[str, SupportedToolchain]


_ALLOWED_PACKAGE_MANAGERS: Mapping[str, frozenset[str]] = {
    "python": frozenset({"uv"}),
    "php": frozenset({"composer"}),
    "node": frozenset({"pnpm", "npm"}),
}
_VERSION_PATTERN = re.compile(r"\d+(?:\.\d+)+$")


def load_toolchain_matrix(data: Mapping[str, Any]) -> SupportedToolchainMatrix:
    try:
        schema = data["schema"]
        if isinstance(schema, bool) or not isinstance(schema, int) or schema != 2:
            if schema == 1:
                raise ValueError(
                    "schema 1 is no longer supported: regenerate the Matrix "
                    "with scripts/generate-toolchain-matrix.py"
                )
            raise ValueError("schema must be 2")
        raw_toolchains = data["toolchains"]
        if not isinstance(raw_toolchains, Mapping):
            raise TypeError("toolchains must be an object")
        toolchains = {
            runtime: _parse_supported_toolchain(runtime, entry)
            for runtime, entry in raw_toolchains.items()
        }
        if not toolchains:
            raise ValueError("toolchains must not be empty")
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise MalformedToolchainMatrix(f"toolchain matrix is invalid: {exc}") from exc
    return SupportedToolchainMatrix(schema=schema, toolchains=toolchains)


def _parse_supported_toolchain(runtime: object, entry: object) -> SupportedToolchain:
    if not isinstance(runtime, str):
        raise TypeError("runtime names must be strings")
    allowed_managers = _ALLOWED_PACKAGE_MANAGERS.get(runtime)
    if allowed_managers is None:
        raise ValueError(f"unsupported runtime {runtime!r}")
    if not isinstance(entry, Mapping):
        raise TypeError(f"toolchain entry for {runtime!r} must be an object")
    version = entry["version"]
    package_managers = entry["package_managers"]
    if not isinstance(version, str) or not version.strip():
        raise TypeError(f"toolchain version for {runtime!r} must be a string")
    if _VERSION_PATTERN.fullmatch(version) is None:
        raise ValueError(f"toolchain version for {runtime!r} is not numeric")
    if not isinstance(package_managers, Mapping):
        raise TypeError(f"package_managers for {runtime!r} must be an object")
    if not package_managers:
        raise ValueError(f"package_managers for {runtime!r} must not be empty")
    versions: dict[str, str] = {}
    for manager_name, manager_entry in package_managers.items():
        if not isinstance(manager_name, str) or manager_name not in allowed_managers:
            raise ValueError(
                f"package manager {manager_name!r} for {runtime!r} is not supported "
                f"(allowed: {', '.join(sorted(allowed_managers))})"
            )
        if not isinstance(manager_entry, Mapping):
            raise TypeError(f"package_manager entry for {manager_name!r} must be an object")
        manager_version = manager_entry["version"]
        if not isinstance(manager_version, str) or not manager_version.strip():
            raise TypeError(f"package_manager version for {manager_name!r} must be a string")
        if _VERSION_PATTERN.fullmatch(manager_version) is None:
            raise ValueError(f"package_manager version for {manager_name!r} is not numeric")
        versions[manager_name] = manager_version
    return SupportedToolchain(version=version, package_managers=versions)


@dataclass(frozen=True)
class ToolchainMismatch:
    reason: str


def _version_satisfies(declared: str, available: str) -> bool:
    """Prefix match on dotted segments: a declared "MAJOR.MINOR" is satisfied
    by an available "MAJOR.MINOR.PATCH", but a declared "MAJOR.X" prefix is
    not satisfied by "MAJOR.XY.Z" — a naive string `.startswith` would
    wrongly accept the latter against the former."""
    declared_parts = declared.split(".")
    available_parts = available.split(".")
    return available_parts[: len(declared_parts)] == declared_parts


def assert_toolchain(toolchain: Toolchain, matrix: SupportedToolchainMatrix) -> ToolchainMismatch | None:
    """`None` means the declared toolchain is satisfiable by this image.

    A mismatch is always Unsupported Environment (contract §7, L2-12): the
    Project Profile is correct, the deployment is what falls short, and no
    Question Set can fix a toolchain version the image does not carry.
    """
    available = matrix.toolchains.get(toolchain.runtime)
    if available is None:
        return ToolchainMismatch(
            f"the image carries no {toolchain.runtime} toolchain at all "
            f"(profile declares {toolchain.runtime} {toolchain.version})"
        )
    if not _version_satisfies(toolchain.version, available.version):
        return ToolchainMismatch(
            f"profile declares {toolchain.runtime} {toolchain.version}, "
            f"image's Supported Toolchain Matrix carries {available.version}"
        )
    if toolchain.package_manager not in available.package_managers:
        carried = ", ".join(repr(name) for name in sorted(available.package_managers))
        return ToolchainMismatch(
            f"profile declares package manager {toolchain.package_manager!r}, "
            f"image's Supported Toolchain Matrix carries {carried} "
            f"for {toolchain.runtime}"
        )
    return None


DEFAULT_TOOLCHAIN_MATRIX_PATH = Path("/opt/coding-agent/toolchain-matrix.json")
LOCAL_TOOLCHAIN_MATRIX_PATH = Path("tmp/toolchain-matrix.json")
TOOLCHAIN_MATRIX_ENV = "CODING_AGENT_TOOLCHAIN_MATRIX"


def load_supported_toolchain_matrix(path: Path) -> SupportedToolchainMatrix:
    """Load the image-produced matrix before the pre-model readiness gate."""
    return load_toolchain_matrix(json.loads(path.read_text(encoding="utf-8")))


def resolve_toolchain_matrix_path(path: Path | None = None) -> Path:
    """Resolve the matrix source for the container and local workflows.

    The image keeps its immutable build output at ``/opt``. A host checkout
    uses the generated file under ``tmp`` instead, unless the operator passes
    a path explicitly or sets ``CODING_AGENT_TOOLCHAIN_MATRIX``.
    """
    if path is not None:
        return path.expanduser().absolute()
    configured = os.environ.get(TOOLCHAIN_MATRIX_ENV)
    if configured:
        return Path(configured).expanduser().absolute()
    if DEFAULT_TOOLCHAIN_MATRIX_PATH.is_file():
        return DEFAULT_TOOLCHAIN_MATRIX_PATH
    return (Path.cwd() / LOCAL_TOOLCHAIN_MATRIX_PATH).absolute()
