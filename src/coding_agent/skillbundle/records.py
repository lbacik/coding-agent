"""Generated Skill Bundle records: requirements, manifest, validation.

Contract: the installation resolution (issue #373, ``requirements.json`` and
``manifest.json``) and the phased-validation resolution (issue #375,
``validation.json``). All three use canonical JSON at ``schemaVersion: 1`` and
are published as one completed generation only after every check passes.

This module builds the records for an empty Skill Bundle and strictly
validates stored records (duplicate keys, unknown fields, nulls, malformed
digests, unknown versions and inconsistent cross-references are refused).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coding_agent.skillbundle.canonical import (
    contains_null,
    dumps_canonical,
    is_hex40,
    is_hex64,
    loads_strict,
    sha256_bytes,
)

REQUIREMENTS_KIND = "coding-agent.skill-requirements"
MANIFEST_KIND = "coding-agent.skill-bundle-manifest"
VALIDATION_KIND = "coding-agent.prepared-validation"
SCHEMA_VERSION = 1
WORKFLOW_CONFIG_VERSION = 3

REQUIREMENTS_FIELDS = frozenset({"schemaVersion", "kind", "workflowConfigVersion", "sources"})
SOURCE_FIELDS = frozenset({"sourceIdentity", "include", "ref"})
MANIFEST_FIELDS = frozenset(
    {"schemaVersion", "kind", "requirementsSha256", "producer", "resolutions", "artifacts"}
)
PRODUCER_FIELDS = frozenset({"codingAgentVersion", "installerVersion", "installerReportSchemaVersion"})
RESOLUTION_FIELDS = frozenset({"sourceIdentity", "ref", "resolvedCommit"})
ARTIFACT_FIELDS = frozenset(
    {
        "id",
        "name",
        "sourceIdentity",
        "resolvedCommit",
        "relativeSourcePath",
        "storeRelativePath",
        "verification",
        "installerContent",
        "overlays",
        "files",
        "treeSha256",
    }
)
INSTALLER_CONTENT_FIELDS = frozenset({"algorithm", "sourceHash", "installedHash"})
OVERLAY_FIELDS = frozenset({"id", "version", "paths"})
FILE_FIELDS = frozenset({"path", "sha256", "executable"})
VALIDATION_FIELDS = frozenset(
    {"schemaVersion", "kind", "workflowSha256", "requirementsSha256", "manifestSha256", "policySha256", "prompts"}
)
PROMPT_FIELDS = frozenset({"reference", "sha256"})

_VALID_VERIFICATIONS = frozenset({"source", "recorded-installation"})


@dataclass(frozen=True)
class RecordError:
    """One strict record refusal naming the JSON path of the fault."""

    path: str
    detail: str

    def __str__(self) -> str:
        if self.path:
            return f"{self.path}: {self.detail}"
        return self.detail


def _is_source_identity(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("git+https://"):
        return False
    https_part = value[len("git+") :]
    if "#" in https_part or "?" in https_part:
        return False
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(https_part)
    except ValueError:
        return False
    if "@" in parts.netloc:
        return False
    host = parts.hostname or ""
    if not host:
        return False
    return parts.path not in ("", "/")


def _is_rel_path(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value.startswith(("/", "\\")):
        return False
    if ".." in value.split("/"):
        return False
    return "\x00" not in value


# ---------------------------------------------------------------------------
# Declarative record shapes (issue #743).
#
# The tables below are the single source of truth for the structural shape of
# ``requirements.json``, ``manifest.json`` and ``validation.json``: allowed
# keys, required keys and one per-field scalar rule.  All structural checks
# run from these tables through ``_report_unknown_fields``,
# ``_report_missing_fields`` and ``_run_field_checks``.  Rules that span
# several fields or several entries keep a name: ``duplicate_*``,
# ``artifact_id_binds_name``, ``file_order_*``, ``tree_digest_matches_files``
# and ``prompt_order_*``.
# ---------------------------------------------------------------------------

RecordCheck = Callable[[Any], "str | None"]


def _report_unknown_fields(
    obj: dict[str, Any],
    allowed: frozenset[str],
    prefix: str,
    errors: list[RecordError],
) -> None:
    """Record one fault per unexpected key under ``prefix``."""
    for key in sorted(obj.keys()):
        if key not in allowed:
            path = f"{prefix}.{key}" if prefix else key
            errors.append(RecordError(path=path, detail=f"unknown field {key!r}"))


def _report_missing_fields(
    obj: dict[str, Any],
    required: tuple[str, ...],
    prefix: str,
    errors: list[RecordError],
) -> None:
    """Record one fault per absent required key under ``prefix``."""
    for key in required:
        if key not in obj:
            path = f"{prefix}.{key}" if prefix else key
            errors.append(RecordError(path=path, detail=f"missing required field {key!r}"))


def _run_field_checks(
    obj: dict[str, Any],
    checks: dict[str, RecordCheck],
    prefix: str,
    errors: list[RecordError],
) -> None:
    """Run the declarative per-field scalar rules for ``obj``.

    Required fields run unconditionally (``obj.get``) so a missing key still
    records its shape fault exactly as the hand-written validators did;
    optional fields stay out of ``checks`` and are handled by the caller.
    """
    for field, check in checks.items():
        detail = check(obj.get(field))
        if detail is not None:
            path = f"{prefix}.{field}" if prefix else field
            errors.append(RecordError(path=path, detail=detail))


def _check_schema_version_1(value: object) -> str | None:
    if type(value) is not int or value != 1:
        return f"unsupported version {value!r}: must be 1"
    return None


def _make_kind_check(expected: str) -> RecordCheck:
    def _check(value: object) -> str | None:
        if value != expected:
            return f"unsupported kind {value!r}"
        return None

    return _check


def _check_workflow_config_version(value: object) -> str | None:
    if type(value) is not int or value != 3:
        return f"unsupported version {value!r}: must be 3"
    return None


def _check_installer_report_schema_version(value: object) -> str | None:
    if type(value) is not int or value not in (1, 3):
        return "unsupported version: must be 1 or 3"
    return None


def _check_requirements_sha256(value: object) -> str | None:
    if not is_hex64(value):
        return "'requirementsSha256' must be a lowercase 64-hex SHA-256"
    return None


def _check_resolved_commit(value: object) -> str | None:
    if not is_hex40(value):
        return "'resolvedCommit' must be a lowercase 40-hex SHA"
    return None


def _check_requirements_source_identity(value: object) -> str | None:
    if not isinstance(value, str) or not _is_source_identity(value):
        return "'sourceIdentity' must be a normalized 'git+https://' identity"
    return None


def _check_manifest_source_identity(value: object) -> str | None:
    if not isinstance(value, str) or not _is_source_identity(value):
        return "must be a normalized 'git+https://' identity"
    return None


def _check_non_empty_string(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "must be a non-empty string"
    return None


def _check_artifact_name(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "'name' must be a non-empty string"
    return None


def _check_installer_hash(value: object) -> str | None:
    if not is_hex64(value):
        return "must be a lowercase 64-hex SHA-256"
    return None


def _check_quoted_sha256(value: object) -> str | None:
    if not is_hex64(value):
        return "'sha256' must be a lowercase 64-hex SHA-256"
    return None


def _check_tree_sha256(value: object) -> str | None:
    if not is_hex64(value):
        return "'treeSha256' must be a lowercase 64-hex SHA-256"
    return None


def _check_requirements_ref(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "'ref' must be a non-empty string when present"
    return None


def _check_manifest_ref(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "'ref' must be a non-empty string"
    return None


def _check_skill_name(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "skill name must be a non-empty string"
    return None


def _check_verification(value: object) -> str | None:
    if value not in _VALID_VERIFICATIONS:
        return "'verification' must be 'source' or 'recorded-installation'"
    return None


def _check_reference_shape(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "'reference' must be a non-empty string"
    return None


def _check_executable(value: object) -> str | None:
    if type(value) is not bool:
        return "'executable' must be a boolean"
    return None


def _check_rel_path_field(field: str) -> RecordCheck:
    def _check(value: object) -> str | None:
        if not _is_rel_path(value):
            return f"'{field}' must be a relative path without '..'"
        return None

    return _check


def _check_validation_digest(field: str) -> RecordCheck:
    def _check(value: object) -> str | None:
        if not is_hex64(value):
            return f"'{field}' must be a lowercase 64-hex SHA-256"
        return None

    return _check


def _duplicate_source_identity(
    source: object, seen: set[str], where: str, errors: list[RecordError]
) -> None:
    """Name the ``duplicate source identity`` cross-entry rule."""
    if isinstance(source, str) and source in seen:
        errors.append(RecordError(path=f"{where}.sourceIdentity", detail=f"duplicate source identity {source!r}"))


def _remember_source_identity(source: object, seen: set[str]) -> None:
    if isinstance(source, str) and _is_source_identity(source) and source not in seen:
        seen.add(source)


class _FileOrderTracker:
    """Name the ``file records are sorted and unique`` cross-entry rule."""

    def __init__(self, sorted_detail: str) -> None:
        self._seen: set[bytes] = set()
        self._prev: bytes | None = None
        self._sorted_detail = sorted_detail

    def note_file_path(self, path: str, where: str, errors: list[RecordError]) -> None:
        key = path.encode("utf-8")
        if key in self._seen:
            errors.append(RecordError(path=where, detail=f"duplicate file path {path!r}"))
        else:
            self._seen.add(key)
        if self._prev is not None and key < self._prev:
            errors.append(RecordError(path=where, detail=self._sorted_detail))
        if self._prev is None or key > self._prev:
            self._prev = key


class _PromptOrderTracker:
    """Name the ``prompt records are sorted and unique`` cross-entry rule."""

    def __init__(self) -> None:
        self._seen: set[bytes] = set()
        self._prev: bytes | None = None

    def note_reference(self, ref: str, where: str, errors: list[RecordError]) -> None:
        key = ref.encode("utf-8")
        if key in self._seen:
            errors.append(RecordError(path=where, detail=f"duplicate prompt reference {ref!r}"))
        else:
            self._seen.add(key)
        if self._prev is not None and key < self._prev:
            errors.append(RecordError(path=where, detail="prompt records must be sorted by UTF-8 reference bytes"))
        if self._prev is None or key > self._prev:
            self._prev = key


def _duplicate_skill_include(
    name: object, first_seen: dict[str, str], where: str, errors: list[RecordError]
) -> bool:
    """Name the ``duplicate skill include`` cross-entry rule; True when handled."""
    if isinstance(name, str) and name and name in first_seen:
        errors.append(RecordError(path=where, detail=f"skill {name!r} is already included at {first_seen[name]}"))
        return True
    return False


def _duplicate_resolution(
    source: object, ref: object, seen: set[str], where: str, errors: list[RecordError]
) -> None:
    """Name the ``duplicate resolution`` cross-entry rule."""
    if isinstance(source, str) and isinstance(ref, str):
        pair = source + "\x00" + ref
        if pair in seen:
            errors.append(RecordError(path=where, detail="duplicate resolution for source and ref"))
        else:
            seen.add(pair)


def _duplicate_artifact_name(
    name: object, seen: set[str], where: str, errors: list[RecordError]
) -> None:
    """Name the ``duplicate artifact name`` cross-entry rule."""
    if isinstance(name, str) and name:
        if name in seen:
            errors.append(RecordError(path=where, detail=f"duplicate artifact name {name!r}"))
        else:
            seen.add(name)


def _artifact_id_binds_name(
    name: object, ident: object, where: str, errors: list[RecordError]
) -> None:
    """Name the ``artifact id binds name`` cross-field rule."""
    if isinstance(name, str) and name and ident != "skill:" + name:
        errors.append(RecordError(path=f"{where}.id", detail="'id' must be 'skill:<name>'"))


def _tree_digest_matches_files(
    entry: dict[str, Any], where: str, errors: list[RecordError]
) -> None:
    """Name the ``tree digest matches files`` cross-field rule."""
    tree = entry.get("treeSha256")
    if not is_hex64(tree):
        return
    files_val = entry.get("files")
    if not isinstance(files_val, list):
        return
    if not all(isinstance(item, dict) for item in files_val):
        return
    try:
        expected = sha256_bytes(dumps_canonical(files_val))
    except ValueError:
        return
    if expected and tree != expected:
        errors.append(RecordError(path=f"{where}.treeSha256", detail="does not match the canonical 'files' digest"))


_REQUIREMENTS_TOP_CHECKS: dict[str, RecordCheck] = {
    "schemaVersion": _check_schema_version_1,
    "kind": _make_kind_check(REQUIREMENTS_KIND),
    "workflowConfigVersion": _check_workflow_config_version,
}
_REQUIREMENTS_SOURCE_CHECKS: dict[str, RecordCheck] = {
    "sourceIdentity": _check_requirements_source_identity,
}
_MANIFEST_TOP_CHECKS: dict[str, RecordCheck] = {
    "schemaVersion": _check_schema_version_1,
    "kind": _make_kind_check(MANIFEST_KIND),
    "requirementsSha256": _check_requirements_sha256,
}
_PRODUCER_CHECKS: dict[str, RecordCheck] = {
    "codingAgentVersion": _check_non_empty_string,
    "installerVersion": _check_non_empty_string,
    "installerReportSchemaVersion": _check_installer_report_schema_version,
}
_RESOLUTION_CHECKS: dict[str, RecordCheck] = {
    "sourceIdentity": _check_manifest_source_identity,
    "ref": _check_manifest_ref,
    "resolvedCommit": _check_resolved_commit,
}
_INSTALLER_CONTENT_CHECKS: dict[str, RecordCheck] = {
    "algorithm": _check_non_empty_string,
    "sourceHash": _check_installer_hash,
    "installedHash": _check_installer_hash,
}
_OVERLAY_CHECKS: dict[str, RecordCheck] = {
    "id": _check_non_empty_string,
    "version": _check_non_empty_string,
}
_FILE_CHECKS: dict[str, RecordCheck] = {
    "sha256": _check_quoted_sha256,
    "executable": _check_executable,
}
_VALIDATION_DIGEST_FIELDS: tuple[str, ...] = (
    "workflowSha256",
    "requirementsSha256",
    "manifestSha256",
    "policySha256",
)
_PROMPT_CHECKS: dict[str, RecordCheck] = {
    "sha256": _check_quoted_sha256,
}
_VALIDATION_TOP_CHECKS: dict[str, RecordCheck] = {
    "schemaVersion": _check_schema_version_1,
    "kind": _make_kind_check(VALIDATION_KIND),
}


def _validate_source_include(
    value: object, where: str, seen: dict[str, str], errors: list[RecordError]
) -> None:
    """Validate one requirements ``include`` list and its skill-name entries."""
    if not isinstance(value, list) or not value:
        errors.append(
            RecordError(path=f"{where}.include", detail="'include' must be a non-empty array of skill names")
        )
        return
    for pos, name in enumerate(value):
        item_where = f"{where}.include[{pos}]"
        detail = _check_skill_name(name)
        if detail is not None:
            errors.append(RecordError(path=item_where, detail=detail))
            continue
        assert isinstance(name, str)
        if _duplicate_skill_include(name, seen, item_where, errors):
            continue
        seen[name] = item_where


def _validate_source_entry(
    entry: object,
    where: str,
    errors: list[RecordError],
    seen_identities: set[str],
    seen_names: dict[str, str],
) -> None:
    """Validate one requirements ``sources`` entry from the source table."""
    if not isinstance(entry, dict):
        errors.append(RecordError(path=where, detail="must be an object"))
        return
    typed = dict(entry)
    _report_unknown_fields(typed, SOURCE_FIELDS, where, errors)
    _report_missing_fields(typed, ("sourceIdentity", "include"), where, errors)
    _run_field_checks(typed, _REQUIREMENTS_SOURCE_CHECKS, where, errors)
    source = typed.get("sourceIdentity")
    _duplicate_source_identity(source, seen_identities, where, errors)
    _remember_source_identity(source, seen_identities)
    _validate_source_include(typed.get("include"), where, seen_names, errors)
    if "ref" in typed:
        detail = _check_requirements_ref(typed.get("ref"))
        if detail is not None:
            errors.append(RecordError(path=f"{where}.ref", detail=detail))


def _validate_producer(value: object, errors: list[RecordError]) -> None:
    """Validate the manifest ``producer`` object from its table."""
    if not isinstance(value, dict):
        errors.append(RecordError(path="producer", detail="'producer' must be an object"))
        return
    typed = dict(value)
    _report_unknown_fields(typed, PRODUCER_FIELDS, "producer", errors)
    _report_missing_fields(
        typed, ("codingAgentVersion", "installerVersion", "installerReportSchemaVersion"), "producer", errors
    )
    _run_field_checks(typed, _PRODUCER_CHECKS, "producer", errors)


def _validate_resolution_entry(
    entry: object, where: str, errors: list[RecordError], seen: set[str]
) -> None:
    """Validate one manifest ``resolutions`` entry from its table."""
    if not isinstance(entry, dict):
        errors.append(RecordError(path=where, detail="must be an object"))
        return
    typed = dict(entry)
    _report_unknown_fields(typed, RESOLUTION_FIELDS, where, errors)
    _report_missing_fields(typed, ("sourceIdentity", "ref", "resolvedCommit"), where, errors)
    _run_field_checks(typed, _RESOLUTION_CHECKS, where, errors)
    _duplicate_resolution(typed.get("sourceIdentity"), typed.get("ref"), seen, where, errors)


def _validate_installer_content(value: object, where: str, errors: list[RecordError]) -> None:
    """Validate one artifact ``installerContent`` object from its table."""
    if not isinstance(value, dict):
        errors.append(RecordError(path=f"{where}.installerContent", detail="'installerContent' must be an object"))
        return
    typed = dict(value)
    prefix = f"{where}.installerContent"
    _report_unknown_fields(typed, INSTALLER_CONTENT_FIELDS, prefix, errors)
    _report_missing_fields(typed, ("algorithm", "sourceHash", "installedHash"), prefix, errors)
    _run_field_checks(typed, _INSTALLER_CONTENT_CHECKS, prefix, errors)


def _validate_overlay_paths(value: object, owhere: str, errors: list[RecordError]) -> None:
    """Validate one overlay ``paths`` array of relative paths."""
    if not isinstance(value, list):
        errors.append(RecordError(path=f"{owhere}.paths", detail="must be an array"))
        return
    for ppos, pval in enumerate(value):
        if not _is_rel_path(pval):
            errors.append(
                RecordError(path=f"{owhere}.paths[{ppos}]", detail="must be a relative path without '..'")
            )


def _validate_overlay_entry(oentry: object, owhere: str, errors: list[RecordError]) -> None:
    """Validate one artifact overlay entry from its table."""
    if not isinstance(oentry, dict):
        errors.append(RecordError(path=owhere, detail="must be an object"))
        return
    typed = dict(oentry)
    _report_unknown_fields(typed, OVERLAY_FIELDS, owhere, errors)
    _report_missing_fields(typed, ("id", "version", "paths"), owhere, errors)
    _run_field_checks(typed, _OVERLAY_CHECKS, owhere, errors)
    _validate_overlay_paths(typed.get("paths"), owhere, errors)


def _validate_overlays(value: object, where: str, errors: list[RecordError]) -> None:
    """Validate one artifact ``overlays`` array."""
    if not isinstance(value, list):
        errors.append(RecordError(path=f"{where}.overlays", detail="'overlays' must be an array"))
        return
    for opos, oentry in enumerate(value):
        _validate_overlay_entry(oentry, f"{where}.overlays[{opos}]", errors)


def _validate_file_entry(
    fentry: object, fwhere: str, errors: list[RecordError], tracker: _FileOrderTracker
) -> None:
    """Validate one artifact file entry from its table plus order rules."""
    if not isinstance(fentry, dict):
        errors.append(RecordError(path=fwhere, detail="must be an object"))
        return
    typed = dict(fentry)
    _report_unknown_fields(typed, FILE_FIELDS, fwhere, errors)
    _report_missing_fields(typed, ("path", "sha256", "executable"), fwhere, errors)
    fpath = typed.get("path")
    if not _is_rel_path(fpath):
        errors.append(RecordError(path=f"{fwhere}.path", detail="'path' must be a relative path without '..'"))
    _run_field_checks(typed, _FILE_CHECKS, fwhere, errors)
    if isinstance(fpath, str):
        tracker.note_file_path(fpath, fwhere, errors)


def _validate_files(value: object, where: str, errors: list[RecordError]) -> None:
    """Validate one artifact ``files`` array with sorted-and-unique paths."""
    if not isinstance(value, list):
        errors.append(RecordError(path=f"{where}.files", detail="'files' must be an array"))
        return
    tracker = _FileOrderTracker("file records must be sorted by UTF-8 path bytes")
    for fpos, fentry in enumerate(value):
        _validate_file_entry(fentry, f"{where}.files[{fpos}]", errors, tracker)


def _validate_artifact_rel_paths(entry: dict[str, Any], where: str, errors: list[RecordError]) -> None:
    """Validate an artifact's two stored relative paths from their table."""
    for pkey in ("relativeSourcePath", "storeRelativePath"):
        detail = _check_rel_path_field(pkey)(entry.get(pkey))
        if detail is not None:
            errors.append(RecordError(path=f"{where}.{pkey}", detail=detail))


def _validate_artifact_entry(
    entry: object, where: str, errors: list[RecordError], seen_names: set[str]
) -> None:
    """Validate one manifest artifact entry; delegates nested tables."""
    if not isinstance(entry, dict):
        errors.append(RecordError(path=where, detail="must be an object"))
        return
    typed = dict(entry)
    _report_unknown_fields(typed, ARTIFACT_FIELDS, where, errors)
    for key in sorted(ARTIFACT_FIELDS):
        if key not in typed:
            errors.append(RecordError(path=f"{where}.{key}", detail=f"missing required field {key!r}"))
    name = typed.get("name")
    ident = typed.get("id")
    detail = _check_artifact_name(name)
    if detail is not None:
        errors.append(RecordError(path=f"{where}.name", detail=detail))
    else:
        assert isinstance(name, str)
        _duplicate_artifact_name(name, seen_names, f"{where}.name", errors)
        _artifact_id_binds_name(name, ident, where, errors)
    detail = _check_manifest_source_identity(typed.get("sourceIdentity"))
    if detail is not None:
        errors.append(RecordError(path=f"{where}.sourceIdentity", detail=detail))
    detail = _check_resolved_commit(typed.get("resolvedCommit"))
    if detail is not None:
        errors.append(RecordError(path=f"{where}.resolvedCommit", detail=detail))
    _validate_artifact_rel_paths(typed, where, errors)
    detail = _check_verification(typed.get("verification"))
    if detail is not None:
        errors.append(RecordError(path=f"{where}.verification", detail=detail))
    _validate_installer_content(typed.get("installerContent"), where, errors)
    _validate_overlays(typed.get("overlays"), where, errors)
    _validate_files(typed.get("files"), where, errors)
    detail = _check_tree_sha256(typed.get("treeSha256"))
    if detail is not None:
        errors.append(RecordError(path=f"{where}.treeSha256", detail=detail))
    else:
        _tree_digest_matches_files(typed, where, errors)


def _validate_prompt_entry(
    entry: object, where: str, errors: list[RecordError], tracker: _PromptOrderTracker
) -> None:
    """Validate one validation prompt entry plus its order rules."""
    if not isinstance(entry, dict):
        errors.append(RecordError(path=where, detail="must be an object"))
        return
    typed = dict(entry)
    _report_unknown_fields(typed, PROMPT_FIELDS, where, errors)
    _report_missing_fields(typed, ("reference", "sha256"), where, errors)
    ref = typed.get("reference")
    detail = _check_reference_shape(ref)
    if detail is not None:
        errors.append(RecordError(path=f"{where}.reference", detail=detail))
    elif isinstance(ref, str) and (ref.startswith("/") or ".." in ref.split("/")):
        errors.append(
            RecordError(path=f"{where}.reference", detail="'reference' must be a relative locator without '..'")
        )
    _run_field_checks(typed, _PROMPT_CHECKS, where, errors)
    if isinstance(ref, str) and ref:
        tracker.note_reference(ref, where, errors)


def build_requirements(sources: list[dict[str, object]]) -> dict[str, object]:
    """Build the ``requirements.json`` document for the given sources.

    ``sources`` are already-normalized ``{sourceIdentity, include, ref?}``
    entries in declaration order. Callers pass ``[]`` for an empty bundle.
    """
    return {
        "kind": REQUIREMENTS_KIND,
        "schemaVersion": SCHEMA_VERSION,
        "sources": sources,
        "workflowConfigVersion": WORKFLOW_CONFIG_VERSION,
    }


def requirements_sources_from_skills(skills: tuple[object, ...]) -> list[dict[str, object]]:
    """Build requirements ``sources`` from validated v3 ``skills`` entries."""
    sources: list[dict[str, object]] = []
    for entry in skills:
        source = getattr(entry, "source", None)
        include = tuple(getattr(entry, "include", ()))
        ref = getattr(entry, "ref", None)
        record: dict[str, object] = {"sourceIdentity": source, "include": list(include)}
        if ref is not None:
            record["ref"] = ref
        sources.append(record)
    return sources


def validate_requirements_object(obj: object) -> tuple[dict[str, Any] | None, list[RecordError]]:
    """Strictly validate a parsed ``requirements.json`` document."""
    errors: list[RecordError] = []

    def err(path: str, detail: str) -> None:
        errors.append(RecordError(path=path, detail=detail))

    if not isinstance(obj, dict):
        err("(root)", "must be a JSON object")
        return None, errors
    if contains_null(obj):
        err("(root)", "null values are not allowed")
    typed_root: dict[str, Any] = dict(obj)
    _report_unknown_fields(typed_root, REQUIREMENTS_FIELDS, "", errors)
    _report_missing_fields(
        typed_root, ("schemaVersion", "kind", "workflowConfigVersion", "sources"), "", errors
    )
    if errors:
        return None, errors
    assert isinstance(obj, dict)
    _run_field_checks(typed_root, _REQUIREMENTS_TOP_CHECKS, "", errors)
    raw_sources = obj["sources"]
    if not isinstance(raw_sources, list):
        err("sources", "'sources' must be an array")
        return None, errors
    seen_identities: set[str] = set()
    seen_names: dict[str, str] = {}
    for index, entry in enumerate(raw_sources):
        _validate_source_entry(entry, f"sources[{index}]", errors, seen_identities, seen_names)
    if errors:
        return None, errors
    return dict(obj), []


def build_manifest_empty(
    requirements_sha256: str,
    coding_agent_version: str,
    installer_version: str,
    installer_report_schema_version: int,
) -> dict[str, object]:
    """Build the ``manifest.json`` document for an empty Skill Bundle."""
    return {
        "artifacts": [],
        "kind": MANIFEST_KIND,
        "producer": {
            "codingAgentVersion": coding_agent_version,
            "installerReportSchemaVersion": installer_report_schema_version,
            "installerVersion": installer_version,
        },
        "requirementsSha256": requirements_sha256,
        "resolutions": [],
        "schemaVersion": SCHEMA_VERSION,
    }


def build_manifest(
    requirements_sha256: str,
    coding_agent_version: str,
    installer_version: str,
    installer_report_schema_version: int,
    resolutions: list[dict[str, object]],
    artifacts: list[dict[str, object]],
) -> dict[str, object]:
    """Build the ``manifest.json`` document for a non-empty Skill Bundle.

    ``artifacts`` are in source/include declaration order with exactly one
    record per declared name; ``resolutions`` hold one entry per declared
    symbolic-ref source that was resolved during preparation.
    """
    return {
        "artifacts": artifacts,
        "kind": MANIFEST_KIND,
        "producer": {
            "codingAgentVersion": coding_agent_version,
            "installerReportSchemaVersion": installer_report_schema_version,
            "installerVersion": installer_version,
        },
        "requirementsSha256": requirements_sha256,
        "resolutions": resolutions,
        "schemaVersion": SCHEMA_VERSION,
    }


def validate_manifest_object(obj: object) -> tuple[dict[str, Any] | None, list[RecordError]]:
    """Strictly validate a parsed ``manifest.json`` document (structure only).

    Cross-record binding (``requirementsSha256`` vs. canonical requirements,
    artifact order vs. requirements) is checked by the deployment verifier,
    which has both documents; this reports structural faults collected
    independently within the manifest stage.
    """
    errors: list[RecordError] = []

    def err(path: str, detail: str) -> None:
        errors.append(RecordError(path=path, detail=detail))

    if not isinstance(obj, dict):
        err("(root)", "must be a JSON object")
        return None, errors
    if contains_null(obj):
        err("(root)", "null values are not allowed")
    typed_root: dict[str, Any] = dict(obj)
    _report_unknown_fields(typed_root, MANIFEST_FIELDS, "", errors)
    _report_missing_fields(
        typed_root,
        ("schemaVersion", "kind", "requirementsSha256", "producer", "resolutions", "artifacts"),
        "",
        errors,
    )
    if errors:
        return None, errors
    assert isinstance(obj, dict)
    _run_field_checks(typed_root, _MANIFEST_TOP_CHECKS, "", errors)
    _validate_producer(obj["producer"], errors)
    resolutions = obj["resolutions"]
    if not isinstance(resolutions, list):
        err("resolutions", "'resolutions' must be an array")
    else:
        seen_res: set[str] = set()
        for index, entry in enumerate(resolutions):
            _validate_resolution_entry(entry, f"resolutions[{index}]", errors, seen_res)
    artifacts = obj["artifacts"]
    if not isinstance(artifacts, list):
        err("artifacts", "'artifacts' must be an array")
    else:
        seen_names: set[str] = set()
        for index, entry in enumerate(artifacts):
            _validate_artifact_entry(entry, f"artifacts[{index}]", errors, seen_names)
    if errors:
        return None, errors
    return dict(obj), []


def build_validation(
    workflow_sha256: str,
    requirements_sha256: str,
    manifest_sha256: str,
    policy_sha256: str,
    prompts: list[dict[str, str]],
) -> dict[str, object]:
    """Build the ``validation.json`` document."""
    return {
        "kind": VALIDATION_KIND,
        "manifestSha256": manifest_sha256,
        "policySha256": policy_sha256,
        "prompts": prompts,
        "requirementsSha256": requirements_sha256,
        "schemaVersion": SCHEMA_VERSION,
        "workflowSha256": workflow_sha256,
    }


def validate_validation_object(obj: object) -> tuple[dict[str, Any] | None, list[RecordError]]:
    """Strictly validate a parsed ``validation.json`` document."""
    errors: list[RecordError] = []

    def err(path: str, detail: str) -> None:
        errors.append(RecordError(path=path, detail=detail))

    if not isinstance(obj, dict):
        err("(root)", "must be a JSON object")
        return None, errors
    if contains_null(obj):
        err("(root)", "null values are not allowed")
    typed_root: dict[str, Any] = dict(obj)
    _report_unknown_fields(typed_root, VALIDATION_FIELDS, "", errors)
    _report_missing_fields(
        typed_root,
        (
            "schemaVersion",
            "kind",
            "workflowSha256",
            "requirementsSha256",
            "manifestSha256",
            "policySha256",
            "prompts",
        ),
        "",
        errors,
    )
    if errors:
        return None, errors
    assert isinstance(obj, dict)
    _run_field_checks(typed_root, _VALIDATION_TOP_CHECKS, "", errors)
    for key in _VALIDATION_DIGEST_FIELDS:
        detail = _check_validation_digest(key)(obj[key])
        if detail is not None:
            err(key, detail)
    prompts = obj["prompts"]
    if not isinstance(prompts, list):
        err("prompts", "'prompts' must be an array")
        return None, errors
    tracker = _PromptOrderTracker()
    for index, entry in enumerate(prompts):
        _validate_prompt_entry(entry, f"prompts[{index}]", errors, tracker)
    if errors:
        return None, errors
    return dict(obj), []


def parse_record_file(path: Path) -> tuple[bytes, Any | None, list[RecordError]]:
    """Read and strictly parse a generated record file.

    Returns raw bytes, parsed value (or ``None``) and faults. Duplicate keys,
    unknown JSON shapes and floats are parse faults here; unknown fields and
    nulls are reported by the per-record validators.
    """
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return b"", None, [RecordError(path=str(path), detail=f"cannot read file: {exc}")]
    value, problem = loads_strict(raw)
    if problem is not None:
        return raw, None, [RecordError(path=str(path), detail=problem)]
    return raw, value, []


def check_canonical_bytes(raw: bytes, value: object, path: Path) -> RecordError | None:
    """Refuse stored records whose bytes are not the canonical encoding."""
    try:
        expected = dumps_canonical(value)
    except ValueError as exc:
        return RecordError(path=str(path), detail=str(exc))
    if raw != expected:
        return RecordError(path=str(path), detail="file bytes are not canonical JSON")
    return None
