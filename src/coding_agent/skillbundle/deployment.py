"""Phase-API for the Skill Bundle deployment path (SKV3).

Contract: the installation resolution (issue #373) and the phased-validation
resolution (issue #375, as amended by issue #383): ``prepare-skill-bundle``
publishes ``requirements.json``, ``manifest.json`` and ``validation.json``
together as one completed generation only after every check passes;
``verify-skill-bundle`` re-checks the prepared deployment offline and
read-only. The empty bundle was the tracer bullet (issue #391); this module
also adopts a declared non-empty subset from an existing managed store
offline in ``--mode installed`` (issue #392) and installs it through the
installer-adapter port in ``--mode install`` (issue #394).

Static except for install: only the Workflow Configuration file, the prompt
files it names, the explicit policy file and the explicitly selected Base
Store and bundle directory are read. Network access happens only in
``--mode install``; ``--mode installed`` and verification never touch the
network, consult ambient discovery or a package locator, and relative CLI
paths resolve against the invocation directory. No secret value is echoed
in diagnostics.

Matrix row ids: SKV3-04 (records; runtime part via ``verify_run_inputs``),
SKV3-07 (part), SKV3-08, SKV3-09, SKV3-10, SKV3-11, SKV3-12, SKV3-13,
SKV3-14, SKV3-15, SKV3-16, SKV3-17, SKV3-19, SKV3-22,
SKV3-23, SKV3-24, SKV3-32 (part).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from types import MappingProxyType

from coding_agent.skillbundle.activation import ActivationRegistry
from coding_agent.skillbundle.canonical import (
    dumps_canonical,
    sha256_bytes,
)
from coding_agent.skillbundle.delivery import delivery_for_review
from coding_agent.skillbundle.installer import (
    SUPPORTED_SKILL_HASH_ALGORITHMS,
    GroupInstall,
    InstallerAdapter,
    InstallerFault,
    MemberInstall,
    MemberOutcome,
    ProvenanceRecord,
    collect_inventory,
    detect_overlays,
    https_locator_from_identity,
    is_full_commit_ref,
    load_provenance,
    recorded_content_identity,
)
from coding_agent.skillbundle.installer import (
    base_store_for as _base_store_for,
)
from coding_agent.skillbundle.member_identity import (
    BundleMember,
    InventoryFile,
    MemberOverlay,
)
from coding_agent.skillbundle.policy import (
    PolicyReview,
    SkillPolicy,
    parse_policy_bytes,
)
from coding_agent.skillbundle.records import (
    build_manifest,
    build_manifest_empty,
    build_requirements,
    build_validation,
    check_canonical_bytes,
    parse_record_file,
    requirements_sources_from_skills,
    validate_manifest_object,
    validate_requirements_object,
    validate_validation_object,
)
from coding_agent.workflow.configuration import LoadedWorkflowConfiguration
from coding_agent.workflow.prompt_files import (
    PromptFileError,
    resolve_prompt_candidate,
)
from coding_agent.workflow.schema import WorkflowConfiguration

REQUIREMENTS_NAME = "requirements.json"
MANIFEST_NAME = "manifest.json"
VALIDATION_NAME = "validation.json"

INSTALLER_VERSION_EMPTY = "empty-bundle"
INSTALLER_REPORT_SCHEMA_VERSION = 1

REVIEW_AID_REF_RE = re.compile(r"/[A-Za-z][A-Za-z0-9_-]*")
"""Review-aid scanner for delivered instruction text (SKV3-15).

Deliberately naive, like the legacy verifier: any slash followed by a word.
It only flags candidates inside delivered instructions (``SKILL.md`` plus
``inject`` files) so that every flag can demand an explicit content-bound
``references[]`` ruling. It never adds dependencies, never proves closure,
never auto-approves anything, and never consults the bare-name ignore
register: that register does not exist on this path.
"""


@dataclass(frozen=True)
class DeploymentFault:
    """One deployment refusal naming its phase and location."""

    phase: str
    path: str
    detail: str

    def __str__(self) -> str:
        if self.path:
            return f"{self.phase}: {self.path}: {self.detail}"
        return f"{self.phase}: {self.detail}"


@dataclass(frozen=True)
class PrepareResult:
    """The outcome of ``prepare_skill_bundle`` (Phase-API seam)."""

    ok: bool
    faults: tuple[DeploymentFault, ...]
    wrote: tuple[Path, ...]


@dataclass(frozen=True)
class VerifyResult:
    """The outcome of ``verify_skill_bundle_deployment`` (Phase-API seam)."""

    ok: bool
    faults: tuple[DeploymentFault, ...]


DEPLOYMENT_BUNDLE_SOURCE_IDENTITY = "skill-bundle-deployment"
"""Source-identity marker for a prepared-deployment bundle identity (SKV3 run).

A prepared deployment carries one source per declared member, so no single
Source Identity fits the legacy single-source shape; the pinned record marks
the generation as a prepared deployment and binds it by the manifest's
SHA-256 (``resolved_commit``).
"""


@dataclass(frozen=True)
class RunVerificationRefusal:
    """A run-verification refusal: faults, or an I/O/parse error.

    Where ``error`` is not ``None`` the verification raised before it could
    collect faults (an ``OSError``, ``ValueError`` or ``JSONDecodeError``
    reading its inputs); the supervisor reports
    ``"could not verify the Skill Bundle deployment: {error}"``. Otherwise
    ``faults`` names every refusal and the supervisor reports
    ``"Skill Bundle deployment verification failed: {faults}"``. Both shapes
    reproduce today's two refusal messages byte for byte.
    """

    faults: tuple[DeploymentFault, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class VerifiedRunInputs:
    """Everything one Worker run verifies, from a single read (SKV3-17/19).

    The run-verification seam for ``agent run``: the loaded Workflow
    Configuration, the raw bytes of every prompt locator the verification
    hashed, every available member's provenance, inventory and selected
    review, one activation registry built from the verified bytes, the
    per-member delivered component bytes for the Attempt Archive, the
    verified manifest's SHA-256 and the delivery framing version the
    deliveries were composed with. No field is ``Optional`` — an empty
    bundle holds empty collections — and every mapping is read-only, so
    nothing downstream copies it. The deliveries are decoded from the same
    store bytes the verification hashed and review-matched; no path is
    reopened after checking and no legacy fixed-companion constant is
    consulted.
    """

    loaded_config: LoadedWorkflowConfiguration
    prompt_raws: Mapping[str, bytes]
    members: tuple[BundleMember, ...]
    registry: ActivationRegistry
    contents: Mapping[str, Mapping[str, bytes]]
    manifest_sha256: str
    framing_version: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "prompt_raws", MappingProxyType(dict(self.prompt_raws))
        )
        inner = {
            name: MappingProxyType(dict(paths))
            for name, paths in self.contents.items()
        }
        object.__setattr__(self, "contents", MappingProxyType(inner))


@dataclass
class _VerifiedCollection:
    """Activation bodies gathered from verified in-memory bytes (run only)."""

    bodies: dict[str, str] = field(default_factory=dict)
    member_names: list[str] = field(default_factory=list)
    manifest_sha256: str = ""
    members: list[BundleMember] = field(default_factory=list)
    contents: dict[str, dict[str, bytes]] = field(default_factory=dict)
    prompt_raws: dict[str, bytes] = field(default_factory=dict)


def _coding_agent_version() -> str:
    try:
        return metadata.version("coding-agent")
    except Exception:
        return "0.3.0"


def _prompt_locators(cfg: WorkflowConfiguration) -> list[str]:
    """Every distinct prompt locator in declaration order of first use."""
    seen: list[str] = []
    seen_set: set[str] = set()
    workflows = cfg.workflows
    for workflow in workflows.values():
        steps = getattr(workflow, "steps", {})
        if not isinstance(steps, dict):
            continue
        for step in steps.values():
            agent = getattr(step, "agent", None)
            if agent is None:
                continue
            instructions = getattr(agent, "instructions", ())
            for instruction in instructions:
                locator = getattr(instruction, "prompt", None)
                if locator is None:
                    continue
                if locator not in seen_set:
                    seen_set.add(locator)
                    seen.append(locator)
            advisor = getattr(agent, "advisor", None)
            advisor_locator = getattr(advisor, "prompt", None)
            if advisor_locator is not None and advisor_locator not in seen_set:
                seen_set.add(advisor_locator)
                seen.append(advisor_locator)
    return seen


def _read_prompt_raw_bytes(base: Path, locator: str) -> tuple[bytes | None, str | None]:
    """Read one prompt locator as raw bytes, rechecking containment."""
    try:
        candidate = resolve_prompt_candidate(base, locator)
    except PromptFileError as exc:
        return None, str(exc)
    try:
        if not candidate.is_file():
            return None, f"prompt file {locator!r} does not exist"
    except OSError as exc:
        return None, f"prompt file {locator!r} cannot be read: {exc}"
    try:
        raw = candidate.read_bytes()
    except OSError as exc:
        return None, f"prompt file {locator!r} cannot be read: {exc}"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"prompt file {locator!r} is not valid UTF-8"
    return raw, None


def _ordered_membership(cfg: WorkflowConfiguration) -> list[tuple[str, str, str | None]]:
    """Declared membership in source/include order: (name, source, ref)."""
    ordered: list[tuple[str, str, str | None]] = []
    for entry in cfg.skills:
        for name in entry.include:
            ordered.append((name, entry.source, entry.ref))
    return ordered


def _load_resolution_map(
    resolution_manifest: Path | None,
    faults: list[DeploymentFault],
) -> dict[tuple[str, str], str] | None:
    """Load saved symbolic-ref resolutions; ``None`` on structural refusal."""
    if resolution_manifest is None:
        return {}
    res_raw, res_value, res_parse_faults = parse_record_file(resolution_manifest)
    if res_parse_faults:
        for fault in res_parse_faults:
            faults.append(DeploymentFault(phase="bundle", path=fault.path, detail=fault.detail))
        return None
    res_doc, res_faults = validate_manifest_object(res_value)
    if res_faults:
        for fault in res_faults:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=f"{resolution_manifest}: {fault.path}",
                    detail=fault.detail,
                )
            )
        return None
    assert res_doc is not None
    _ = res_raw
    saved: dict[tuple[str, str], str] = {}
    raw_resolutions = res_doc.get("resolutions", [])
    assert isinstance(raw_resolutions, list)
    for entry in raw_resolutions:
        assert isinstance(entry, dict)
        source = entry.get("sourceIdentity")
        ref = entry.get("ref")
        commit = entry.get("resolvedCommit")
        if isinstance(source, str) and isinstance(ref, str) and isinstance(commit, str):
            saved[(source, ref)] = commit
    return saved


def _matching_reviews(
    policy_obj: SkillPolicy,
    source: str,
    name: str,
    skill_sha: str,
    files_key: frozenset[tuple[str, str, bool]],
) -> list[PolicyReview]:
    """Policy reviews matching source, name, SKILL.md digest and file set."""
    matched: list[PolicyReview] = []
    for review in policy_obj.reviews:
        if review.source_identity != source:
            continue
        if review.name != name:
            continue
        if review.skill_sha256 != skill_sha:
            continue
        review_key = frozenset(
            (item.path, item.sha256, item.executable) for item in review.files
        )
        if review_key != files_key:
            continue
        matched.append(review)
    return matched


def _is_administrative_path(path: str) -> bool:
    return path == "agents/openai.yaml" or path.startswith("agents/")


def _check_inject_file(
    rel: str, raw: bytes, executable: bool, disposition: str
) -> str | None:
    """Refuse unsupported ``inject`` content; ``None`` when acceptable."""
    if disposition != "inject":
        return None
    if executable:
        return f"file {rel!r} is executable and cannot be 'inject'"
    if _is_administrative_path(rel):
        return f"file {rel!r} is administrative and cannot be 'inject'"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return f"file {rel!r} is not UTF-8 text and cannot be 'inject'"
    if raw.startswith(b"#!"):
        return f"file {rel!r} is a script and cannot be 'inject'"
    if "\x00" in text:
        return f"file {rel!r} is binary and cannot be 'inject'"
    return None


@dataclass
class _AdoptedMember:
    """One adopted skill: the adapter's per-member outcome plus check inputs.

    ``outcome`` is the ``MemberOutcome`` the installer-adapter port produces
    for this member (SKV3-11); the remaining fields are the in-memory inputs
    the second pass (closure, dispositions, references) checks against.
    """

    outcome: MemberOutcome
    skill_md_bytes: bytes
    content_by_path: dict[str, bytes]
    review: PolicyReview


@dataclass
class _AdoptionStore:
    """Resolved Base Store plus loaded provenance (shared adoption stage)."""

    base: Path
    resolved_base: Path
    provenance: dict[str, ProvenanceRecord]


def _resolve_adoption_store(
    *,
    home: Path,
    faults: list[DeploymentFault],
) -> _AdoptionStore | None:
    """Resolve the Base Store and load provenance (shared adoption stage)."""
    base = _base_store_for(home)
    try:
        resolved_base = base.resolve()
    except OSError as exc:
        faults.append(
            DeploymentFault(phase="bundle", path=str(base), detail=f"cannot resolve Base Store: {exc}")
        )
        return None
    provenance, prov_fault = load_provenance(home)
    if prov_fault is not None:
        faults.append(DeploymentFault(phase="bundle", path=prov_fault.path, detail=prov_fault.detail))
    return _AdoptionStore(base=base, resolved_base=resolved_base, provenance=provenance)


def _resolve_declared_commit(
    *,
    name: str,
    source: str,
    ref: str | None,
    where: str,
    entry: ProvenanceRecord,
    saved_resolutions: dict[tuple[str, str], str],
    config_path: Path,
    faults: list[DeploymentFault],
) -> str | None:
    """Resolve the required commit for one declared member (installed mode)."""
    recorded = entry.resolved_commit
    if not isinstance(recorded, str) or not recorded:
        faults.append(
            DeploymentFault(
                phase="bundle", path=where, detail=f"skill {name!r} has no recorded commit"
            )
        )
        return None
    if ref is None:
        required = recorded
    elif is_full_commit_ref(ref):
        if recorded != ref:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=where,
                    detail=f"skill {name!r} provenance does not match the exact-commit ref",
                )
            )
            return None
        required = ref
    else:
        saved = saved_resolutions.get((source, ref))
        if saved is None:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=str(config_path),
                    detail=(
                        f"preparation required for skill {name!r}: "
                        "supply --resolution-manifest with the saved resolution"
                    ),
                )
            )
            return None
        if recorded != saved:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=where,
                    detail=f"skill {name!r} provenance does not match the saved resolution",
                )
            )
            return None
        required = saved
    return required


def _match_review_and_build_member(
    *,
    name: str,
    source: str,
    required: str,
    verification: str,
    policy_obj: SkillPolicy,
    skill_md_bytes: bytes,
    content_by_path: dict[str, bytes],
    records: list[dict[str, object]],
    relative_source: str,
    algorithm: str,
    current_hash: str,
    artifact_dir: Path,
    faults: list[DeploymentFault],
) -> _AdoptedMember | None:
    """Match the approved review and build the adopted member (shared stage)."""
    where = f"skills:{name}"
    skill_sha = hashlib.sha256(skill_md_bytes).hexdigest()
    files_key = frozenset(
        (str(item["path"]), str(item["sha256"]), bool(item["executable"]))
        for item in records
        if str(item["path"]) != "SKILL.md"
    )
    matched = _matching_reviews(policy_obj, source, name, skill_sha, files_key)
    if not matched:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=where,
                detail=f"skill {name!r} has no matching approved review",
            )
        )
        return None
    if len(matched) > 1:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=where,
                detail=f"skill {name!r} matches several approved reviews",
            )
        )
        return None
    review = matched[0]
    inventory_paths = {str(item["path"]) for item in records}
    overlays = detect_overlays(skill_md_bytes, inventory_paths)
    try:
        tree_sha = sha256_bytes(dumps_canonical(records))
    except ValueError as exc:
        faults.append(DeploymentFault(phase="bundle", path=str(artifact_dir), detail=str(exc)))
        return None
    return _AdoptedMember(
        outcome=MemberOutcome(
            id=f"skill:{name}",
            name=name,
            source_identity=source,
            resolved_commit=required,
            relative_source_path=relative_source,
            store_relative_path=name,
            verification=verification,
            installer_algorithm=algorithm,
            source_hash=current_hash,
            installed_hash=current_hash,
            overlays=tuple(dict(item) for item in overlays),
            files=tuple(dict(item) for item in records),
            tree_sha256=tree_sha,
        ),
        skill_md_bytes=skill_md_bytes,
        content_by_path=content_by_path,
        review=review,
    )


def _adopt_single_member(
    *,
    name: str,
    source: str,
    required: str,
    verification: str,
    policy_obj: SkillPolicy,
    base: Path,
    resolved_base: Path,
    entry: ProvenanceRecord,
    faults: list[DeploymentFault],
) -> _AdoptedMember | None:
    """Adopt one member: inventory, identity, content and review (shared core)."""
    artifact_dir = base / name
    try:
        if artifact_dir.is_symlink():
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=str(artifact_dir),
                    detail="artifact path must not be a symlink",
                )
            )
            return None
        if not artifact_dir.is_dir():
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=str(artifact_dir),
                    detail=f"skill {name!r} is not installed in the Base Store",
                )
            )
            return None
    except OSError as exc:
        faults.append(
            DeploymentFault(phase="bundle", path=str(artifact_dir), detail=f"cannot inspect artifact: {exc}")
        )
        return None
    records, hash_inputs, inv_fault = collect_inventory(artifact_dir, base_store=resolved_base)
    if inv_fault is not None:
        faults.append(DeploymentFault(phase="bundle", path=inv_fault.path, detail=inv_fault.detail))
        return None
    skill_entry = next((item for item in records if str(item["path"]) == "SKILL.md"), None)
    if skill_entry is None:
        faults.append(
            DeploymentFault(
                phase="bundle", path=str(artifact_dir), detail=f"skill {name!r} is missing SKILL.md"
            )
        )
        return None
    identity = _recorded_content_identity(
        hash_algorithm=entry.hash_algorithm,
        name=name,
        hash_inputs=hash_inputs,
        faults=faults,
    )
    if identity is None:
        return None
    algorithm, current_hash = identity
    if entry.source_hash != current_hash or entry.installed_hash != current_hash:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=str(artifact_dir),
                detail=f"skill {name!r} content does not match its recorded installation",
            )
        )
        return None
    relative_source = entry.relative_source_path
    if not isinstance(relative_source, str) or not relative_source or relative_source.startswith("/") or ".." in relative_source.split("/"):
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=str(artifact_dir),
                detail=f"skill {name!r} has an invalid source-relative path",
            )
        )
        return None
    content_by_path: dict[str, bytes] = {}
    for item in records:
        rel = str(item["path"])
        try:
            content_by_path[rel] = (artifact_dir / rel).read_bytes()
        except OSError as exc:
            faults.append(
                DeploymentFault(
                    phase="bundle", path=f"{artifact_dir}/{rel}", detail=f"cannot read artifact file: {exc}"
                )
            )
            return None
    skill_md_bytes = content_by_path["SKILL.md"]
    return _match_review_and_build_member(
        name=name,
        source=source,
        required=required,
        verification=verification,
        policy_obj=policy_obj,
        skill_md_bytes=skill_md_bytes,
        content_by_path=content_by_path,
        records=records,
        relative_source=relative_source,
        algorithm=algorithm,
        current_hash=current_hash,
        artifact_dir=artifact_dir,
        faults=faults,
    )


def _check_adoption_closure(
    *,
    adopted: list[_AdoptedMember],
    membership: list[tuple[str, str, str | None]],
    faults: list[DeploymentFault],
    strict: bool,
) -> bool:
    """Shared closure check; ``strict`` adds the no-review branch (installed only)."""
    declared_names = {name for name, _, _ in membership}
    by_name = {member.outcome.name: member for member in adopted}
    for member in adopted:
        for required_name in member.review.requires:
            if required_name not in declared_names:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=f"skill {member.outcome.name!r} requires {required_name!r} which is not declared",
                    )
                )
            elif strict and required_name not in by_name:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=(
                            f"skill {member.outcome.name!r} requires {required_name!r} "
                            "which has no matching approved review"
                        ),
                    )
                )
    return not faults


def _check_adoption_dispositions(
    *,
    adopted: list[_AdoptedMember],
    faults: list[DeploymentFault],
) -> bool:
    """Shared disposition check: reviewed files installed and inject-safe."""
    for member in adopted:
        record_by_path = {str(record["path"]): record for record in member.outcome.files}
        for review_file in member.review.files:
            inv = record_by_path.get(review_file.path)
            if inv is None:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=f"reviewed file {review_file.path!r} is not installed",
                    )
                )
                continue
            raw = member.content_by_path.get(review_file.path, b"")
            problem = _check_inject_file(
                review_file.path, raw, bool(inv["executable"]), review_file.disposition
            )
            if problem is not None:
                faults.append(
                    DeploymentFault(phase="bundle", path=f"skills:{member.outcome.name}", detail=problem)
                )
        if faults:
            return False
    return not faults


def _check_adoption_references_basic(
    *,
    adopted: list[_AdoptedMember],
    faults: list[DeploymentFault],
    strict_empty_excerpt: bool,
) -> bool:
    """Shared reference origin/excerpt check; strict rejects empty excerpts."""
    for member in adopted:
        inject_paths = {
            review_file.path for review_file in member.review.files if review_file.disposition == "inject"
        }
        for reference in member.review.references:
            origin_text = _check_single_reference_origin(
                member=member, origin=reference.origin, inject_paths=inject_paths, faults=faults
            )
            if origin_text is None:
                continue
            if strict_empty_excerpt:
                if not reference.text or reference.text not in origin_text:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail=f"reference excerpt does not occur in {reference.origin!r}",
                        )
                    )
            else:
                if reference.text not in origin_text:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail=f"reference excerpt does not occur in {reference.origin!r}",
                        )
                    )
        if faults:
            return False
    return not faults


def _check_single_reference_origin(
    *,
    member: _AdoptedMember,
    origin: str,
    inject_paths: set[str],
    faults: list[DeploymentFault],
) -> str | None:
    """Shared per-reference origin check; returns origin text or ``None``."""
    if origin != "SKILL.md" and origin not in inject_paths:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=f"skills:{member.outcome.name}",
                detail=f"reference origin {origin!r} is not delivered content",
            )
        )
        return None
    origin_raw = member.content_by_path.get(origin)
    if origin_raw is None:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=f"skills:{member.outcome.name}",
                detail=f"reference origin {origin!r} is not installed",
            )
        )
        return None
    try:
        return origin_raw.decode("utf-8")
    except UnicodeDecodeError:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=f"skills:{member.outcome.name}",
                detail=f"reference origin {origin!r} is not UTF-8 text",
            )
        )
        return None


def _check_adoption_reference_rulings(
    *,
    adopted: list[_AdoptedMember],
    membership: list[tuple[str, str, str | None]],
    faults: list[DeploymentFault],
) -> bool:
    """Declared-only strict rulings: reason, classification, target, notice."""
    declared_names = {name for name, _, _ in membership}
    for member in adopted:
        inject_paths = {
            review_file.path for review_file in member.review.files if review_file.disposition == "inject"
        }
        for reference in member.review.references:
            origin_text = _check_single_reference_origin(
                member=member, origin=reference.origin, inject_paths=inject_paths, faults=faults
            )
            if origin_text is None:
                continue
            if not reference.text or reference.text not in origin_text:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=f"reference excerpt does not occur in {reference.origin!r}",
                    )
                )
                continue
            if not reference.reason:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=f"reference ruling in {reference.origin!r} has no reason",
                    )
                )
                continue
            if reference.classification == "not-a-skill-reference":
                if reference.target is not None:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail="'target' must be absent for 'not-a-skill-reference'",
                        )
                    )
                if reference.notice is not None:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail="'notice' must be absent for 'not-a-skill-reference'",
                        )
                    )
            elif reference.classification == "unavailable-nonrequired-reference":
                target = reference.target
                bare_target = target.lstrip("/") if target else ""
                if not target:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail="'target' must be a non-empty skill/command name",
                        )
                    )
                elif bare_target in member.review.requires:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail=f"reference target {reference.target!r} is also a required dependency",
                        )
                    )
                elif bare_target in declared_names:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail=(
                                f"reference target {reference.target!r} is a declared bundle member "
                                "and cannot be waived as unavailable"
                            ),
                        )
                    )
                if not reference.notice:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail="'notice' must be a non-empty operator explanation",
                        )
                    )
            else:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=f"unknown reference classification {reference.classification!r}",
                    )
                )
        if faults:
            return False
    return not faults


def _check_adoption_review_aid(
    *,
    adopted: list[_AdoptedMember],
    faults: list[DeploymentFault],
) -> bool:
    """Declared-only review-aid scan: every slash candidate must be ruled."""
    for member in adopted:
        inject_paths = {
            review_file.path for review_file in member.review.files if review_file.disposition == "inject"
        }
        delivered_origins = {"SKILL.md"} | set(inject_paths)
        delivered_texts: dict[str, str] = {}
        for delivered in sorted(delivered_origins):
            delivered_raw = member.content_by_path.get(delivered)
            if delivered_raw is None:
                if delivered == "SKILL.md":
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail="delivered file 'SKILL.md' is not installed",
                        )
                    )
                continue
            try:
                delivered_texts[delivered] = delivered_raw.decode("utf-8")
            except UnicodeDecodeError:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{member.outcome.name}",
                        detail=f"delivered file {delivered!r} is not UTF-8 text",
                    )
                )
        if faults:
            return False
        delivered_keys = sorted(delivered_texts)
        for delivered in delivered_keys:
            text = delivered_texts[delivered]
            flagged: set[str] = {match.group(0) for match in REVIEW_AID_REF_RE.finditer(text)}
            for candidate in sorted(flagged):
                covered = any(
                    ruling.origin == delivered
                    and candidate in ruling.text
                    and ruling.text in text
                    for ruling in member.review.references
                )
                if not covered:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail=(
                                f"unruled reference {candidate!r} in {delivered!r} "
                                "requires an explicit references[] ruling"
                            ),
                        )
                    )
        if faults:
            return False
    return not faults


def _check_adoption_not_delivered(
    *,
    adopted: list[_AdoptedMember],
    faults: list[DeploymentFault],
) -> bool:
    """Declared-only SKV3-16: delivered text must not mention not-delivered files."""
    for member in adopted:
        inject_paths = {
            review_file.path for review_file in member.review.files if review_file.disposition == "inject"
        }
        not_delivered_paths = {
            review_file.path
            for review_file in member.review.files
            if review_file.disposition == "not-delivered"
        }
        delivered_origins = {"SKILL.md"} | set(inject_paths)
        delivered_texts: dict[str, str] = {}
        for delivered in sorted(delivered_origins):
            delivered_raw = member.content_by_path.get(delivered)
            if delivered_raw is None:
                continue
            try:
                delivered_texts[delivered] = delivered_raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        delivered_keys = sorted(delivered_texts)
        for not_delivered in sorted(not_delivered_paths):
            for delivered in delivered_keys:
                if not_delivered in delivered_texts[delivered]:
                    faults.append(
                        DeploymentFault(
                            phase="bundle",
                            path=f"skills:{member.outcome.name}",
                            detail=(
                                f"skill {member.outcome.name!r} requires not-delivered file "
                                f"{not_delivered!r} referenced in {delivered!r}"
                            ),
                        )
                    )
        if faults:
            return False
    return not faults


def _build_declared_resolutions(
    *,
    membership: list[tuple[str, str, str | None]],
    saved_resolutions: dict[tuple[str, str], str],
) -> list[dict[str, object]]:
    """Build saved resolutions in declaration order (installed mode)."""
    resolutions: list[dict[str, object]] = []
    seen_sources: set[str] = set()
    for _, source, ref in membership:
        if ref is None or is_full_commit_ref(ref):
            continue
        if source in seen_sources:
            continue
        seen_sources.add(source)
        commit = saved_resolutions.get((source, ref))
        if commit is None:
            continue
        resolutions.append({"ref": ref, "resolvedCommit": commit, "sourceIdentity": source})
    return resolutions


def _adopt_declared_subset(
    *,
    membership: list[tuple[str, str, str | None]],
    policy_obj: SkillPolicy,
    home: Path,
    config_path: Path,
    resolution_manifest: Path | None,
    faults: list[DeploymentFault],
) -> tuple[list[_AdoptedMember], list[dict[str, object]]] | None:
    """Adopt the declared subset offline from the managed store (staged)."""

    store = _resolve_adoption_store(home=home, faults=faults)
    if store is None:
        return None
    saved_resolutions = _load_resolution_map(resolution_manifest, faults)
    if saved_resolutions is None:
        return None
    needs_symbolic = any(
        ref is not None and not is_full_commit_ref(ref) for _, _, ref in membership
    )
    if needs_symbolic and resolution_manifest is None:
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=str(config_path),
                detail="preparation required: a symbolic ref needs --resolution-manifest with the saved resolution",
            )
        )
        return None
    adopted: list[_AdoptedMember] = []
    for name, source, ref in membership:
        where = f"skills:{name}"
        entry = store.provenance.get(name)
        if entry is None:
            faults.append(
                DeploymentFault(
                    phase="bundle", path=where, detail=f"skill {name!r} has no installer provenance"
                )
            )
            continue
        if entry.source_identity != source:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=where,
                    detail=f"skill {name!r} has the wrong source",
                )
            )
            continue
        required = _resolve_declared_commit(
            name=name,
            source=source,
            ref=ref,
            where=where,
            entry=entry,
            saved_resolutions=saved_resolutions,
            config_path=config_path,
            faults=faults,
        )
        if required is None:
            continue
        member = _adopt_single_member(
            name=name,
            source=source,
            required=required,
            verification="recorded-installation",
            policy_obj=policy_obj,
            base=store.base,
            resolved_base=store.resolved_base,
            entry=entry,
            faults=faults,
        )
        if member is None:
            continue
        adopted.append(member)
    if faults:
        return None
    if len(adopted) != len(membership):
        faults.append(
            DeploymentFault(phase="bundle", path=str(config_path), detail="declared subset is incomplete")
        )
        return None
    if not _check_adoption_closure(adopted=adopted, membership=membership, faults=faults, strict=True):
        return None
    if not _check_adoption_dispositions(adopted=adopted, faults=faults):
        return None
    if not _check_adoption_reference_rulings(adopted=adopted, membership=membership, faults=faults):
        return None
    if not _check_adoption_review_aid(adopted=adopted, faults=faults):
        return None
    if not _check_adoption_not_delivered(adopted=adopted, faults=faults):
        return None
    resolutions = _build_declared_resolutions(membership=membership, saved_resolutions=saved_resolutions)
    return adopted, resolutions


_V3_SUCCESS_DISPOSITIONS = frozenset({"installed", "updated", "unchanged"})
"""Install dispositions that positively verify a requested member."""


def _recorded_content_identity(
    *,
    hash_algorithm: str | None,
    name: str,
    hash_inputs: list[tuple[str, bytes, bool]],
    faults: list[DeploymentFault],
) -> tuple[str, str] | None:
    """Rehash inventory inputs with the provenance record's own algorithm.

    Returns ``(algorithm, digest)`` or ``None`` after appending a bundle-phase
    fault for an unsupported recorded algorithm, so callers never compare
    digests across algorithms.
    """
    algorithm, digest, fault = recorded_content_identity(hash_algorithm, name, hash_inputs)
    if fault is not None:
        faults.append(DeploymentFault(phase="bundle", path=fault.path, detail=fault.detail))
        return None
    return (algorithm, digest)


def _validate_group_install_for_group(
    *,
    source_identity: str,
    resolved_commit: str,
    selectors: tuple[str, ...],
    group: GroupInstall,
    group_where: str,
    faults: list[DeploymentFault],
) -> bool:
    """Validate one translated install group (SKV3-09).

    Every requested member must be positively verified with disposition
    ``installed``/``updated``/``unchanged`` at the immutable commit and a
    supported content algorithm; any other outcome, unmatched selector,
    reported error, pruned entry or non-success disposition refuses the
    generation while disclosing what changed. Host-installed conflicts are
    never auto-approved: a ``conflict`` disposition refuses here and the
    member is re-verified from the store afterwards regardless.
    """
    ok = True

    def refuse(detail: str) -> None:
        nonlocal ok
        ok = False
        faults.append(
            DeploymentFault(phase="bundle", path=group_where, detail=detail)
        )

    if not group.complete:
        refuse(
            "installer outcome is not complete for the declared source; "
            "no new successful generation"
        )
    if group.unmatched_selectors:
        refuse(
            f"installer reported unmatched selectors {list(group.unmatched_selectors)!r}: "
            "no new successful generation"
        )
    if group.error is not None:
        refuse(
            f"installer reported an error {group.error!r}: no new successful generation"
        )
    if group.pruned:
        refuse(
            f"installer pruned unexpected entries {list(group.pruned)!r}: "
            "no new successful generation"
        )
    member_by_id: dict[str, MemberInstall] = {}
    for member in group.members:
        if member.id not in member_by_id:
            member_by_id[member.id] = member
    expected_ids = set(selectors)
    present_ids = set(member_by_id.keys())
    missing = sorted(expected_ids - present_ids)
    if missing:
        refuse(
            f"installer verified {len(present_ids & expected_ids)} "
            f"of {len(expected_ids)} requested members: "
            f"missing {missing}; no new successful generation"
        )
    for entry_id in sorted(expected_ids & present_ids):
        entry = member_by_id[entry_id]
        if entry.disposition not in _V3_SUCCESS_DISPOSITIONS:
            refuse(
                f"installer record {entry_id!r} disposition {entry.disposition!r} "
                "is not a successful installation; "
                "no new successful generation"
            )
            continue
        if entry.source_identity != source_identity:
            refuse(
                f"installer record {entry_id!r} has the wrong source"
            )
        if entry.resolved_commit != resolved_commit:
            refuse(
                f"installer record {entry_id!r} does not match "
                f"the immutable commit"
            )
        if (
            entry.content_algorithm is not None
            and entry.content_algorithm not in SUPPORTED_SKILL_HASH_ALGORITHMS
        ):
            refuse(
                f"installer record {entry_id!r} uses an unsupported "
                f"content algorithm {entry.content_algorithm!r}"
            )
    return ok



def _adopt_after_install(
    *,
    membership: list[tuple[str, str, str | None]],
    required_commits: dict[str, str],
    policy_obj: SkillPolicy,
    home: Path,
    config_path: Path,
    faults: list[DeploymentFault],
) -> tuple[list[_AdoptedMember], list[dict[str, object]]] | None:
    """Re-verify the freshly installed store (staged)."""

    store = _resolve_adoption_store(home=home, faults=faults)
    if store is None:
        return None
    adopted: list[_AdoptedMember] = []
    for name, source, _ref in membership:
        where = f"skills:{name}"
        required = required_commits.get(name)
        if required is None:
            faults.append(
                DeploymentFault(phase="bundle", path=where, detail=f"skill {name!r} has no resolved commit")
            )
            continue
        entry = store.provenance.get(name)
        if entry is None:
            faults.append(
                DeploymentFault(
                    phase="bundle", path=where, detail=f"skill {name!r} has no installer provenance"
                )
            )
            continue
        if entry.source_identity != source:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=where,
                    detail=f"skill {name!r} has the wrong source",
                )
            )
            continue
        recorded = entry.resolved_commit
        if recorded != required:
            faults.append(
                DeploymentFault(
                    phase="bundle",
                    path=where,
                    detail=f"skill {name!r} provenance does not match the immutable commit",
                )
            )
            continue
        member = _adopt_single_member(
            name=name,
            source=source,
            required=required,
            verification="source",
            policy_obj=policy_obj,
            base=store.base,
            resolved_base=store.resolved_base,
            entry=entry,
            faults=faults,
        )
        if member is None:
            continue
        adopted.append(member)
    if faults:
        return None
    if len(adopted) != len(membership):
        faults.append(
            DeploymentFault(phase="bundle", path=str(config_path), detail="declared subset is incomplete")
        )
        return None
    if not _check_adoption_closure(adopted=adopted, membership=membership, faults=faults, strict=False):
        return None
    if not _check_adoption_dispositions(adopted=adopted, faults=faults):
        return None
    if not _check_adoption_references_basic(adopted=adopted, faults=faults, strict_empty_excerpt=False):
        return None
    return adopted, []


def _resolve_group_ref(
    *,
    installer: InstallerAdapter,
    source: str,
    ref: str,
    group_where: str,
    faults: list[DeploymentFault],
) -> str | None:
    """Resolve one source group's ``ref`` to an immutable commit (SKV3-08).

    Returns the commit, or ``None`` after appending a bundle-phase fault.
    Only the fault detail crosses the adapter port, never credential-bearing
    Git arguments.
    """
    try:
        resolved = installer.resolve_ref(source, ref)
    except InstallerFault as exc:
        faults.append(DeploymentFault(phase="bundle", path=group_where, detail=exc.detail))
        return None
    if not is_full_commit_ref(resolved):
        faults.append(
            DeploymentFault(
                phase="bundle",
                path=group_where,
                detail="installer resolved an invalid commit",
            )
        )
        return None
    return resolved


def _install_declared_subset(
    *,
    cfg: WorkflowConfiguration,
    membership: list[tuple[str, str, str | None]],
    policy_obj: SkillPolicy,
    home: Path,
    config_path: Path,
    installer: InstallerAdapter,
    faults: list[DeploymentFault],
) -> tuple[list[_AdoptedMember], list[dict[str, object]]] | None:
    """Install the declared subset through the installer-adapter port (SKV3-08/09).

    Resolves each source group's symbolic ``ref`` once, installs the group at
    the immutable commit with one argument per selector and no shell
    interpolation, then positively re-verifies every member from the store.
    Network access happens only here. Returns ``(adopted, resolutions)`` in
    declaration order, or ``None`` after appending bundle-phase faults.
    """
    entries: list[tuple[str, tuple[str, ...], str | None]] = []
    for entry in cfg.skills:
        entries.append((entry.source, tuple(entry.include), entry.ref))
    required_commits: dict[str, str] = {}
    group_index = 0
    for source, include, ref in entries:
        group_where = f"skills[{group_index}].source"
        selectors = tuple(f"skill:{name}" for name in include)
        resolved: str | None
        if ref is None:
            # A fresh unconstrained group install resolves HEAD once.
            resolved = _resolve_group_ref(
                installer=installer,
                source=source,
                ref="HEAD",
                group_where=group_where,
                faults=faults,
            )
        elif is_full_commit_ref(ref):
            resolved = ref
        else:
            resolved = _resolve_group_ref(
                installer=installer,
                source=source,
                ref=ref,
                group_where=group_where,
                faults=faults,
            )
        if resolved is None:
            group_index += 1
            continue
        for name in include:
            if name in required_commits and required_commits[name] != resolved:
                faults.append(
                    DeploymentFault(
                        phase="bundle",
                        path=f"skills:{name}",
                        detail=f"skill {name!r} is included by conflicting groups",
                    )
                )
            required_commits[name] = resolved
        locator = https_locator_from_identity(source)
        try:
            group = installer.install_group(
                source_identity=source,
                https_locator=locator,
                resolved_commit=resolved,
                selectors=selectors,
                home=home,
            )
        except InstallerFault as exc:
            faults.append(
                DeploymentFault(phase="bundle", path=group_where, detail=exc.detail)
            )
            group_index += 1
            continue
        _validate_group_install_for_group(
            source_identity=source,
            resolved_commit=resolved,
            selectors=selectors,
            group=group,
            group_where=group_where,
            faults=faults,
        )
        group_index += 1
    if faults:
        return None
    adopted_result = _adopt_after_install(
        membership=membership,
        required_commits=required_commits,
        policy_obj=policy_obj,
        home=home,
        config_path=config_path,
        faults=faults,
    )
    if adopted_result is None:
        return None
    adopted, _ = adopted_result
    resolutions: list[dict[str, object]] = []
    seen_sources: set[str] = set()
    for _, source, ref in membership:
        if ref is None or is_full_commit_ref(ref):
            continue
        if source in seen_sources:
            continue
        seen_sources.add(source)
        first_name = next((n for n, s, _ in membership if s == source), None)
        if first_name is None:
            continue
        resolved_for_source = required_commits.get(first_name)
        if resolved_for_source is None:
            continue
        resolutions.append(
            {"ref": ref, "resolvedCommit": resolved_for_source, "sourceIdentity": source}
        )
    return adopted, resolutions


def _overlay_records(
    overlays: Sequence[Mapping[str, object]],
) -> tuple[MemberOverlay, ...]:
    """The identity overlay records for one member's detected overlays (SKV3-26).

    Overlay ``paths`` arrive as a list from the detector but may equally be
    a tuple where a record crossed a tuple-preserving seam; either shape is
    kept in order. Anything else coerces to no paths rather than guessing.
    """
    records: list[MemberOverlay] = []
    for raw_overlay in overlays:
        raw_paths = raw_overlay.get("paths", ())
        if isinstance(raw_paths, (list, tuple)):
            paths = tuple(str(path) for path in raw_paths)
        else:
            paths = ()
        records.append(
            MemberOverlay(
                id=str(raw_overlay.get("id", "")),
                version=str(raw_overlay.get("version", "")),
                paths=paths,
            )
        )
    return tuple(records)


def _artifact_record(member: _AdoptedMember) -> dict[str, object]:
    outcome = member.outcome
    return {
        "id": outcome.id,
        "installerContent": {
            "algorithm": outcome.installer_algorithm,
            "installedHash": outcome.installed_hash,
            "sourceHash": outcome.source_hash,
        },
        "name": outcome.name,
        "overlays": [dict(item) for item in outcome.overlays],
        "relativeSourcePath": outcome.relative_source_path,
        "resolvedCommit": outcome.resolved_commit,
        "sourceIdentity": outcome.source_identity,
        "storeRelativePath": outcome.store_relative_path,
        "treeSha256": outcome.tree_sha256,
        "files": [dict(item) for item in outcome.files],
        "verification": outcome.verification,
    }


def _load_skill_policy(
    policy: Path,
) -> tuple[bytes, SkillPolicy | None, list[DeploymentFault]]:
    """Read and parse the Skill Bundle Policy once, shared by prepare/verify.

    Returns the raw bytes, the parsed policy (``None`` where invalid) and the
    policy-phase faults. A missing or unreadable file is a fault, never a
    raise; anything later only compares bytes against the raw returned here.
    """
    try:
        policy_raw = policy.read_bytes()
    except OSError as exc:
        return b"", None, [
            DeploymentFault(
                phase="policy", path=str(policy), detail=f"cannot read policy file: {exc}"
            )
        ]
    parsed_policy, policy_faults = parse_policy_bytes(policy_raw)
    faults: list[DeploymentFault] = []
    for policy_fault in policy_faults:
        # Anchor policy-internal paths under the file without echoing contents.
        if policy_fault.path in ("(policy)", "(root)"):
            faults.append(
                DeploymentFault(phase="policy", path=str(policy), detail=policy_fault.detail)
            )
        else:
            faults.append(
                DeploymentFault(
                    phase="policy",
                    path=f"{policy}: {policy_fault.path}",
                    detail=policy_fault.detail,
                )
            )
    if parsed_policy is None:
        return policy_raw, None, faults
    return policy_raw, parsed_policy, []


def prepare_skill_bundle(
    *,
    config: LoadedWorkflowConfiguration,
    policy: Path,
    bundle_dir: Path,
    home: Path,
    mode: str,
    resolution_manifest: Path | None = None,
    installer: InstallerAdapter,
) -> PrepareResult:
    """Prepare a Skill Bundle deployment (Phase-API seam).

    Reads real deployment roots under the given paths (tests use ``tmp_path``).
    Publishes the three generated records as one completed generation only
    after every check passes; a failure leaves no new successful generation.
    ``--mode installed`` adopts the declared subset from the existing managed
    store offline; the adapter supplies only the producer identity.
    ``--mode install`` installs the declared subset through the
    installer-adapter port (network only here) and records resolutions. The
    manifest's producer identity always comes from the adapter's
    ``producer_for`` call; building the adapter stays lazy (the binary runs
    only in ``producer_for`` or ``install_group``), so an empty declaration
    never touches the installer and keeps the ``"empty-bundle"`` producer.
    """
    faults: list[DeploymentFault] = []

    def refuse(phase: str, path: str, detail: str) -> None:
        faults.append(DeploymentFault(phase=phase, path=path, detail=detail))

    if mode not in ("installed", "install"):
        refuse("usage", "--mode", f"unsupported mode {mode!r}: must be 'installed' or 'install'")
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())

    # -- Stage 1: the loaded configuration arrives already read and validated
    # once by the single loader; prepare never re-reads or re-validates the
    # file. The policy loads through the shared path below.
    config_raw = config.raw
    config_path = config.path
    cfg = config.config

    # -- Stage 2: policy (schema + representable consistency) through the one
    # shared loader prepare and verify both use.
    policy_raw, policy_obj, policy_faults = _load_skill_policy(policy)
    faults.extend(policy_faults)

    if policy_obj is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())

    # -- Stage 3: bundle (membership/provenance/inventory/closure).
    sources = requirements_sources_from_skills(cfg.skills)
    membership = _ordered_membership(cfg)
    if not sources:
        # Empty bundle path (tracer bullet, issue #391).
        _ = membership
        if mode == "install":
            pass  # No store writes for the empty bundle in either mode.
        if resolution_manifest is not None:
            res_raw, res_value, res_parse_faults = parse_record_file(resolution_manifest)
            if res_parse_faults:
                for res_parse_fault in res_parse_faults:
                    refuse("bundle", res_parse_fault.path, res_parse_fault.detail)
                return PrepareResult(ok=False, faults=tuple(faults), wrote=())
            res_doc, res_faults = validate_manifest_object(res_value)
            if res_faults:
                for res_fault in res_faults:
                    refuse("bundle", f"{resolution_manifest}: {res_fault.path}", res_fault.detail)
                return PrepareResult(ok=False, faults=tuple(faults), wrote=())
            assert res_doc is not None
            if list(res_doc.get("resolutions", [])):
                refuse("bundle", str(resolution_manifest), "empty bundle requires no saved resolutions")
                return PrepareResult(ok=False, faults=tuple(faults), wrote=())
            _ = res_raw
        _ = home  # The empty bundle needs no store writes; the root stays explicit.
        return _prepare_publish_empty(
            config=config_path,
            policy=policy,
            bundle_dir=bundle_dir,
            config_raw=config_raw,
            policy_raw=policy_raw,
            cfg=cfg,
            sources=sources,
            faults=faults,
        )

    # Non-empty declaration: installed adopts offline; install resolves and
    # installs through the installer-adapter port (network only here).
    # Both modes record the producer through the adapter's ``producer_for``.
    if mode == "installed":
        # Unused policy reviews are permitted; only declared members are adopted.
        # The adapter supplies only the producer identity here: adoption
        # re-hashes every declared member against recorded provenance.
        try:
            producer = installer.producer_for(home)
        except InstallerFault as exc:
            refuse("bundle", exc.path, exc.detail)
            return PrepareResult(ok=False, faults=tuple(faults), wrote=())
        adopted_result = _adopt_declared_subset(
            membership=membership,
            policy_obj=policy_obj,
            home=home,
            config_path=config_path,
            resolution_manifest=resolution_manifest,
            faults=faults,
        )
        if adopted_result is None:
            return PrepareResult(ok=False, faults=tuple(faults), wrote=())
        adopted, resolutions = adopted_result
        producer_version = producer.installer_version
        producer_schema = producer.report_schema_version
    else:
        installed_result = _install_declared_subset(
            cfg=cfg,
            membership=membership,
            policy_obj=policy_obj,
            home=home,
            config_path=config_path,
            installer=installer,
            faults=faults,
        )
        if installed_result is None:
            return PrepareResult(ok=False, faults=tuple(faults), wrote=())
        adopted, resolutions = installed_result
        try:
            producer = installer.producer_for(home)
        except InstallerFault as exc:
            refuse("bundle", exc.path, exc.detail)
            return PrepareResult(ok=False, faults=tuple(faults), wrote=())
        producer_version = producer.installer_version
        producer_schema = producer.report_schema_version

    return _prepare_publish_non_empty(
        config=config_path,
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        config_raw=config_raw,
        policy_raw=policy_raw,
        cfg=cfg,
        sources=sources,
        adopted=adopted,
        resolutions=resolutions,
        installer_version=producer_version,
        installer_report_schema_version=producer_schema,
        faults=faults,
    )


@dataclass
class _PublishPrompts:
    """Shared prompt collection for publication (empty and non-empty)."""

    entries: list[dict[str, str]]
    raws: dict[str, bytes]
    base: Path


def _collect_publish_prompts(
    *,
    config: Path,
    cfg: WorkflowConfiguration,
    faults: list[DeploymentFault],
) -> _PublishPrompts | None:
    """Collect prompt raw bytes and sorted entries (shared publish core)."""
    base = config.parent.resolve()
    locators = _prompt_locators(cfg)
    prompt_raws: dict[str, bytes] = {}
    for locator in locators:
        raw, problem = _read_prompt_raw_bytes(base, locator)
        if raw is None:
            faults.append(
                DeploymentFault(
                    phase="configuration",
                    path=str(config),
                    detail=problem or f"cannot read prompt {locator!r}",
                )
            )
        else:
            prompt_raws[locator] = raw
    if any(f.phase == "configuration" for f in faults):
        return None
    entries: list[dict[str, str]] = []
    for locator in sorted(prompt_raws.keys(), key=lambda s: s.encode("utf-8")):
        entries.append({"reference": locator, "sha256": sha256_bytes(prompt_raws[locator])})
    return _PublishPrompts(entries=entries, raws=prompt_raws, base=base)


def _requirements_record_for_publish(
    *,
    sources: list[dict[str, object]],
    faults: list[DeploymentFault],
) -> tuple[dict[str, object], bytes, str] | None:
    """Build requirements bytes plus structural self-check (shared core)."""
    requirements_doc = build_requirements(sources)
    try:
        requirements_bytes = dumps_canonical(requirements_doc)
    except ValueError as exc:
        faults.append(DeploymentFault(phase="binding", path=REQUIREMENTS_NAME, detail=str(exc)))
        return None
    requirements_sha = sha256_bytes(requirements_bytes)
    _, req_self_faults = validate_requirements_object(requirements_doc)
    for req_self_fault in req_self_faults:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=f"{REQUIREMENTS_NAME}: {req_self_fault.path}",
                detail=req_self_fault.detail,
            )
        )
    if faults:
        return None
    return (requirements_doc, requirements_bytes, requirements_sha)


def _manifest_record_for_publish(
    *,
    manifest_doc: dict[str, object],
    faults: list[DeploymentFault],
) -> tuple[bytes, str] | None:
    """Serialise a manifest doc plus self-check (shared publish core)."""
    try:
        manifest_bytes = dumps_canonical(manifest_doc)
    except ValueError as exc:
        faults.append(DeploymentFault(phase="binding", path=MANIFEST_NAME, detail=str(exc)))
        return None
    manifest_sha = sha256_bytes(manifest_bytes)
    _, manifest_self_faults = validate_manifest_object(manifest_doc)
    for manifest_self_fault in manifest_self_faults:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=f"{MANIFEST_NAME}: {manifest_self_fault.path}",
                detail=manifest_self_fault.detail,
            )
        )
    if faults:
        return None
    return (manifest_bytes, manifest_sha)


def _validation_record_for_publish(
    *,
    validation_doc: dict[str, object],
    faults: list[DeploymentFault],
) -> bytes | None:
    """Serialise a validation doc plus self-check (shared publish core)."""
    try:
        validation_bytes = dumps_canonical(validation_doc)
    except ValueError as exc:
        faults.append(DeploymentFault(phase="binding", path=VALIDATION_NAME, detail=str(exc)))
        return None
    _, validation_self_faults = validate_validation_object(validation_doc)
    for validation_self_fault in validation_self_faults:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=f"{VALIDATION_NAME}: {validation_self_fault.path}",
                detail=validation_self_fault.detail,
            )
        )
    if faults:
        return None
    return validation_bytes


def _check_publish_prompts_unchanged(
    *,
    config: Path,
    base: Path,
    prompt_raws: dict[str, bytes],
    faults: list[DeploymentFault],
) -> bool:
    """Shared prompt time-of-check guard for publication."""
    for locator, raw in prompt_raws.items():
        current, _ = _read_prompt_raw_bytes(base, locator)
        if current is None or current != raw:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(config),
                    detail=f"prompt file {locator!r} changed during preparation",
                )
            )
            return False
    return True


def _publish_generation(
    *,
    bundle_dir: Path,
    outputs: list[tuple[str, bytes]],
    faults: list[DeploymentFault],
) -> PrepareResult:
    """Atomically publish one completed generation (shared publish core)."""
    try:
        bundle_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        faults.append(
            DeploymentFault(
                phase="publication", path=str(bundle_dir), detail=f"cannot create bundle directory: {exc}"
            )
        )
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    written: list[Path] = []
    tmp_paths: list[Path] = []
    try:
        for name, data in outputs:
            tmp_path = bundle_dir / f"{name}.tmp"
            tmp_path.write_bytes(data)
            tmp_paths.append(tmp_path)
        for (name, _), tmp_path in zip(outputs, tmp_paths):
            final_path = bundle_dir / name
            os.replace(tmp_path, final_path)
            written.append(final_path)
    except OSError as exc:
        for tmp_path in tmp_paths:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        faults.append(
            DeploymentFault(
                phase="publication",
                path=str(bundle_dir),
                detail=f"cannot publish generated records: {exc}",
            )
        )
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    return PrepareResult(ok=True, faults=(), wrote=tuple(written))


def _prepare_publish_empty(
    *,
    config: Path,
    policy: Path,
    bundle_dir: Path,
    config_raw: bytes,
    policy_raw: bytes,
    cfg: WorkflowConfiguration,
    sources: list[dict[str, object]],
    faults: list[DeploymentFault],
) -> PrepareResult:
    """Publish the empty-bundle generation (shared prompts/binding steps)."""

    def refuse(phase: str, path: str, detail: str) -> None:
        faults.append(DeploymentFault(phase=phase, path=path, detail=detail))

    # Unused policy reviews are permitted; the selected review set is empty.
    collected = _collect_publish_prompts(config=config, cfg=cfg, faults=faults)
    if collected is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    prompt_entries = collected.entries
    prompt_raws = collected.raws
    base = collected.base

    # -- Binding: generate the three records in memory first (shared core).
    _req = _requirements_record_for_publish(sources=sources, faults=faults)
    if _req is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    _requirements_doc, requirements_bytes, requirements_sha = _req

    manifest_doc = build_manifest_empty(
        requirements_sha,
        _coding_agent_version(),
        INSTALLER_VERSION_EMPTY,
        INSTALLER_REPORT_SCHEMA_VERSION,
    )
    _man = _manifest_record_for_publish(manifest_doc=manifest_doc, faults=faults)
    if _man is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    manifest_bytes, manifest_sha = _man

    workflow_sha = sha256_bytes(config_raw)
    policy_sha = sha256_bytes(policy_raw)
    validation_doc = build_validation(
        workflow_sha, requirements_sha, manifest_sha, policy_sha, prompt_entries
    )
    _val = _validation_record_for_publish(validation_doc=validation_doc, faults=faults)
    if _val is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    validation_bytes = _val

    # Time-of-check guard: refuse inputs changed during preparation.
    try:
        config_reread = config.read_bytes()
    except OSError as exc:
        refuse("binding", str(config), f"workflow configuration changed during preparation: {exc}")
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    try:
        policy_reread = policy.read_bytes()
    except OSError as exc:
        refuse("binding", str(policy), f"policy file changed during preparation: {exc}")
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    if config_reread != config_raw:
        refuse("binding", str(config), "workflow configuration changed during preparation")
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    if policy_reread != policy_raw:
        refuse("binding", str(policy), "policy file changed during preparation")
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    if not _check_publish_prompts_unchanged(
        config=config, base=base, prompt_raws=prompt_raws, faults=faults
    ):
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())

    outputs: list[tuple[str, bytes]] = [
        (REQUIREMENTS_NAME, requirements_bytes),
        (MANIFEST_NAME, manifest_bytes),
        (VALIDATION_NAME, validation_bytes),
    ]
    return _publish_generation(bundle_dir=bundle_dir, outputs=outputs, faults=faults)


def _check_store_unchanged_for_publish(
    *,
    home: Path,
    adopted: list[_AdoptedMember],
    faults: list[DeploymentFault],
) -> bool:
    """Non-empty-only branch: adopted store bytes must be unchanged."""
    try:
        resolved_base = _base_store_for(home).resolve()
    except OSError as exc:
        faults.append(
            DeploymentFault(phase="binding", path=str(home), detail=f"cannot resolve Base Store: {exc}")
        )
        return False
    for member in adopted:
        artifact_dir = resolved_base / member.outcome.name
        records, hash_inputs, inv_fault = collect_inventory(artifact_dir, base_store=resolved_base)
        if inv_fault is not None:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=inv_fault.path,
                    detail=f"artifact changed during preparation: {inv_fault.detail}",
                )
            )
            return False
        rehashed = _recorded_content_identity(
            hash_algorithm=member.outcome.installer_algorithm,
            name=member.outcome.name,
            hash_inputs=hash_inputs,
            faults=faults,
        )
        if rehashed is None:
            return False
        _, rehash_digest = rehashed
        if rehash_digest != member.outcome.installed_hash:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(artifact_dir),
                    detail=f"skill {member.outcome.name!r} changed during preparation",
                )
            )
            return False
        _ = records
    return True


def _prepare_publish_non_empty(
    *,
    config: Path,
    policy: Path,
    bundle_dir: Path,
    home: Path,
    config_raw: bytes,
    policy_raw: bytes,
    cfg: WorkflowConfiguration,
    sources: list[dict[str, object]],
    adopted: list[_AdoptedMember],
    resolutions: list[dict[str, object]],
    installer_version: str,
    installer_report_schema_version: int,
    faults: list[DeploymentFault],
) -> PrepareResult:
    """Publish the non-empty installed-bundle generation.

    ``installer_version``/``installer_report_schema_version`` name the
    producer identity recorded in the manifest, supplied by the adapter's
    ``producer_for`` call in both modes.
    """

    def refuse(phase: str, path: str, detail: str) -> None:
        faults.append(DeploymentFault(phase=phase, path=path, detail=detail))

    collected = _collect_publish_prompts(config=config, cfg=cfg, faults=faults)
    if collected is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    prompt_entries = collected.entries
    prompt_raws = collected.raws
    base = collected.base

    _req = _requirements_record_for_publish(sources=sources, faults=faults)
    if _req is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    _requirements_doc, requirements_bytes, requirements_sha = _req

    artifacts = [_artifact_record(member) for member in adopted]
    manifest_doc = build_manifest(
        requirements_sha,
        _coding_agent_version(),
        installer_version,
        installer_report_schema_version,
        resolutions,
        artifacts,
    )
    _man = _manifest_record_for_publish(manifest_doc=manifest_doc, faults=faults)
    if _man is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    manifest_bytes, manifest_sha = _man

    workflow_sha = sha256_bytes(config_raw)
    policy_sha = sha256_bytes(policy_raw)
    validation_doc = build_validation(
        workflow_sha, requirements_sha, manifest_sha, policy_sha, prompt_entries
    )
    _val = _validation_record_for_publish(validation_doc=validation_doc, faults=faults)
    if _val is None:
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    validation_bytes = _val

    # Time-of-check guard: inputs and adopted store bytes must be unchanged.
    try:
        if config.read_bytes() != config_raw:
            refuse("binding", str(config), "workflow configuration changed during preparation")
            return PrepareResult(ok=False, faults=tuple(faults), wrote=())
        if policy.read_bytes() != policy_raw:
            refuse("binding", str(policy), "policy file changed during preparation")
            return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    except OSError as exc:
        refuse("binding", str(bundle_dir), f"cannot recheck inputs: {exc}")
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    if not _check_publish_prompts_unchanged(
        config=config, base=base, prompt_raws=prompt_raws, faults=faults
    ):
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())
    if not _check_store_unchanged_for_publish(home=home, adopted=adopted, faults=faults):
        return PrepareResult(ok=False, faults=tuple(faults), wrote=())

    outputs: list[tuple[str, bytes]] = [
        (REQUIREMENTS_NAME, requirements_bytes),
        (MANIFEST_NAME, manifest_bytes),
        (VALIDATION_NAME, validation_bytes),
    ]
    return _publish_generation(bundle_dir=bundle_dir, outputs=outputs, faults=faults)


def _verify_internal(
    *,
    config: LoadedWorkflowConfiguration,
    policy: Path,
    bundle_dir: Path,
    home: Path,
    collection: _VerifiedCollection | None,
) -> VerifyResult:
    """Verify a prepared bundle deployment offline and read-only.

    The configuration arrives already read and validated once by the single
    loader; only the policy, the prompts, the generated records and the
    store artifacts are read here, and the
    configuration file itself is only re-read to compare bytes against the
    loaded value. Where ``collection`` is not ``None`` (the ``agent run``
    seam), the verified activation bodies are gathered from the same
    in-memory bytes the verification hashed and review-matched; no path is
    reopened after checking. ``None`` (the ``verify-skill-bundle`` command)
    collects nothing and behaves exactly as before.
    """
    faults: list[DeploymentFault] = []

    def refuse(phase: str, path: str, detail: str) -> None:
        faults.append(DeploymentFault(phase=phase, path=path, detail=detail))

    # -- Stage 1: the loaded configuration is already validated; the policy
    # loads through the shared path; records are independent; binding depends
    # on all three.
    config_path = config.path
    config_raw = config.raw
    cfg = config.config
    config_ok = True

    policy_raw, policy_obj, policy_load_faults = _load_skill_policy(policy)
    faults.extend(policy_load_faults)
    policy_ok = policy_obj is not None

    requirements_path = bundle_dir / REQUIREMENTS_NAME
    manifest_path = bundle_dir / MANIFEST_NAME
    validation_path = bundle_dir / VALIDATION_NAME

    req_raw, req_value, req_parse_faults = parse_record_file(requirements_path)
    for req_parse_fault in req_parse_faults:
        refuse("records", req_parse_fault.path, req_parse_fault.detail)
    req_doc = None
    if not req_parse_faults:
        req_canonical_problem = check_canonical_bytes(req_raw, req_value, requirements_path)
        if req_canonical_problem is not None:
            refuse("records", req_canonical_problem.path, req_canonical_problem.detail)
        else:
            req_doc, req_faults = validate_requirements_object(req_value)
            for req_fault in req_faults:
                refuse("records", f"{requirements_path}: {req_fault.path}", req_fault.detail)

    man_raw, man_value, man_parse_faults = parse_record_file(manifest_path)
    for man_parse_fault in man_parse_faults:
        refuse("records", man_parse_fault.path, man_parse_fault.detail)
    man_doc = None
    if not man_parse_faults:
        man_canonical_problem = check_canonical_bytes(man_raw, man_value, manifest_path)
        if man_canonical_problem is not None:
            refuse("records", man_canonical_problem.path, man_canonical_problem.detail)
        else:
            man_doc, man_faults = validate_manifest_object(man_value)
            for man_fault in man_faults:
                refuse("records", f"{manifest_path}: {man_fault.path}", man_fault.detail)

    val_raw, val_value, val_parse_faults = parse_record_file(validation_path)
    for val_parse_fault in val_parse_faults:
        refuse("records", val_parse_fault.path, val_parse_fault.detail)
    val_doc = None
    if not val_parse_faults:
        val_canonical_problem = check_canonical_bytes(val_raw, val_value, validation_path)
        if val_canonical_problem is not None:
            refuse("records", val_canonical_problem.path, val_canonical_problem.detail)
        else:
            val_doc, val_faults = validate_validation_object(val_value)
            for val_fault in val_faults:
                refuse("records", f"{validation_path}: {val_fault.path}", val_fault.detail)

    records_ok = (
        req_doc is not None and man_doc is not None and val_doc is not None
        and not any(f.phase == "records" for f in faults)
    )

    if not (config_ok and policy_ok and records_ok):
        # Dependent binding/store checks are skipped, never reported as passing.
        return VerifyResult(ok=False, faults=tuple(faults))

    assert cfg is not None and req_doc is not None and man_doc is not None and val_doc is not None
    assert policy_obj is not None

    # -- Stage 2 (dependent): binding comparison with current files.
    sources = requirements_sources_from_skills(cfg.skills)
    membership = _ordered_membership(cfg)
    if not sources:
        return _verify_empty_binding(
            config=config_path,
            policy=policy,
            bundle_dir=bundle_dir,
            home=home,
            config_raw=config_raw,
            policy_raw=policy_raw,
            cfg=cfg,
            sources=sources,
            req_raw=req_raw,
            man_raw=man_raw,
            man_doc=man_doc,
            val_doc=val_doc,
            requirements_path=requirements_path,
            manifest_path=manifest_path,
            validation_path=validation_path,
            faults=faults,
            collection=collection,
        )
    return _verify_non_empty_binding(
        config=config_path,
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        config_raw=config_raw,
        policy_raw=policy_raw,
        cfg=cfg,
        policy_obj=policy_obj,
        sources=sources,
        membership=membership,
        req_raw=req_raw,
        man_raw=man_raw,
        man_doc=man_doc,
        val_doc=val_doc,
        requirements_path=requirements_path,
        manifest_path=manifest_path,
        validation_path=validation_path,
        faults=faults,
        collection=collection,
    )


def verify_skill_bundle_deployment(
    *,
    config: LoadedWorkflowConfiguration,
    policy: Path,
    bundle_dir: Path,
    home: Path,
) -> VerifyResult:
    """Verify a prepared bundle deployment offline and read-only.

    The configuration arrives already read and validated once by the single
    loader; only the policy, the prompts, the records and the store are
    re-checked here, with the configuration file itself only re-read to
    compare bytes. Exit ``ok`` on success; ``faults`` names every refusal.
    Never refreshes or repairs records, and never publishes a generation
    (the build-only ``prepare_skill_bundle`` path is unreachable from here).
    """
    return _verify_internal(
        config=config,
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        collection=None,
    )


def verify_run_inputs(
    *,
    config: LoadedWorkflowConfiguration,
    policy: Path,
    bundle_dir: Path,
    home: Path,
) -> VerifiedRunInputs | RunVerificationRefusal:
    """Verify a prepared deployment and build the run inputs from verified bytes.

    The run-verification seam for ``agent run`` (SKV3-17; SKV3-19; SKV3-04
    runtime): the full offline deployment verification runs first, exactly
    as ``verify_skill_bundle_deployment`` runs it, and where it passes the
    complete run inputs are composed from the same in-memory bytes the
    verification hashed and review-matched — no path is reopened after
    checking and no legacy fixed-companion constant is consulted. Read-only
    like the verify command: no generation is published, so the build-only
    ``prepare_skill_bundle`` path is unreachable from here and from ``run``.

    Never raises for I/O or parse errors: those come back as a
    :class:`RunVerificationRefusal` carrying ``error``, reproducing today's
    ``"could not verify the Skill Bundle deployment: ..."`` message, while
    collected faults reproduce
    ``"Skill Bundle deployment verification failed: ..."``.
    """
    from coding_agent.skillbundle.delivery import DELIVERY_FRAMING_VERSION

    collection = _VerifiedCollection()
    try:
        result = _verify_internal(
            config=config,
            policy=policy,
            bundle_dir=bundle_dir,
            home=home,
            collection=collection,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return RunVerificationRefusal(faults=(), error=str(exc))
    if not result.ok:
        return RunVerificationRefusal(faults=result.faults, error=None)
    return VerifiedRunInputs(
        loaded_config=config,
        prompt_raws=dict(collection.prompt_raws),
        members=tuple(collection.members),
        registry=ActivationRegistry(bodies=dict(collection.bodies)),
        contents={
            name: dict(paths) for name, paths in collection.contents.items()
        },
        manifest_sha256=collection.manifest_sha256,
        framing_version=DELIVERY_FRAMING_VERSION,
    )


@dataclass
class _BindingInputs:
    """One value object for binding-verification inputs (empty and non-empty).

    Gathers the 17 to 19 separate arguments the empty and non-empty
    binding paths took into a single typed value. ``policy_obj`` and
    ``membership`` are ``None`` on the empty path; every other field is
    shared. ``faults`` stays a shared mutable list so helpers append
    diagnostics in place.
    """

    config: Path
    policy: Path
    bundle_dir: Path
    home: Path
    config_raw: bytes
    policy_raw: bytes
    cfg: WorkflowConfiguration
    sources: list[dict[str, object]]
    req_raw: bytes
    man_raw: bytes
    man_doc: dict[str, object]
    val_doc: dict[str, object]
    requirements_path: Path
    manifest_path: Path
    validation_path: Path
    faults: list[DeploymentFault]
    collection: _VerifiedCollection | None
    policy_obj: SkillPolicy | None = None
    membership: list[tuple[str, str, str | None]] | None = None


def _check_requirements_sha_binding(*, inputs: _BindingInputs, early_return: bool) -> bool:
    """Shared requirements/manifest-sha/workflow/policy binding checks.

    Returns ``False`` only when the caller must stop now (unserialisable
    requirements, or a requirements mismatch on the strict non-empty path
    that returns immediately). Other binding faults are appended and the
    caller continues so every check they share runs; the caller decides
    with ``if faults`` whether to return.
    """
    faults = inputs.faults
    expected_requirements = build_requirements(inputs.sources)
    try:
        expected_requirements_bytes = dumps_canonical(expected_requirements)
    except ValueError as exc:
        faults.append(DeploymentFault(phase="binding", path=REQUIREMENTS_NAME, detail=str(exc)))
        return False
    if inputs.req_raw != expected_requirements_bytes:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.requirements_path),
                detail="requirements do not match the current workflow configuration",
            )
        )
        if early_return:
            return False
    expected_requirements_sha = sha256_bytes(expected_requirements_bytes)
    if str(inputs.man_doc.get("requirementsSha256")) != expected_requirements_sha:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.manifest_path),
                detail="manifest does not bind the current requirements",
            )
        )
    if str(inputs.val_doc.get("requirementsSha256")) != expected_requirements_sha:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.validation_path),
                detail="validation does not bind the current requirements",
            )
        )
    expected_manifest_sha = sha256_bytes(inputs.man_raw)
    if str(inputs.val_doc.get("manifestSha256")) != expected_manifest_sha:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.validation_path),
                detail="validation does not bind the current manifest",
            )
        )
    if str(inputs.val_doc.get("workflowSha256")) != sha256_bytes(inputs.config_raw):
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.config),
                detail="validation does not bind the current workflow configuration bytes",
            )
        )
    if str(inputs.val_doc.get("policySha256")) != sha256_bytes(inputs.policy_raw):
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.policy),
                detail="validation does not bind the current policy bytes",
            )
        )
    return True


def _check_prompts_binding_for_verify(*, inputs: _BindingInputs, raws: dict[str, bytes]) -> bool:
    """Shared prompt binding check; fills ``raws`` with current prompt bytes."""
    faults = inputs.faults
    base = inputs.config.parent.resolve()
    locators = _prompt_locators(inputs.cfg)
    recomputed: dict[str, str] = {}
    for locator in locators:
        raw, problem = _read_prompt_raw_bytes(base, locator)
        if raw is None:
            faults.append(
                DeploymentFault(
                    phase="binding", path=str(inputs.config), detail=problem or f"cannot read prompt {locator!r}"
                )
            )
        else:
            recomputed[locator] = sha256_bytes(raw)
            raws[locator] = raw
    stored_prompts = inputs.val_doc.get("prompts")
    if isinstance(stored_prompts, list):
        expected_prompt_entries = [
            {"reference": ref, "sha256": recomputed[ref]}
            for ref in sorted(recomputed.keys(), key=lambda s: s.encode("utf-8"))
        ]
        if stored_prompts != expected_prompt_entries:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(inputs.validation_path),
                    detail="validation does not bind the current prompt bytes",
                )
            )
    else:
        faults.append(
            DeploymentFault(
                phase="binding", path=str(inputs.validation_path), detail="'prompts' must be an array"
            )
        )
    return not faults


def _check_verify_inputs_unchanged(*, inputs: _BindingInputs) -> bool:
    """Shared time-of-check guard for verification."""
    try:
        if inputs.config.read_bytes() != inputs.config_raw:
            inputs.faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(inputs.config),
                    detail="workflow configuration changed during verification",
                )
            )
            return False
        if inputs.policy.read_bytes() != inputs.policy_raw:
            inputs.faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(inputs.policy),
                    detail="policy file changed during verification",
                )
            )
            return False
    except OSError as exc:
        inputs.faults.append(
            DeploymentFault(phase="binding", path=str(inputs.bundle_dir), detail=f"cannot recheck inputs: {exc}")
        )
        return False
    return True


def _check_empty_manifest_contents(*, inputs: _BindingInputs) -> bool:
    """Empty-only branch: no resolutions or artifacts may be stored."""
    empty_resolutions = inputs.man_doc.get("resolutions", [])
    empty_artifacts = inputs.man_doc.get("artifacts", [])
    if isinstance(empty_resolutions, list) and list(empty_resolutions):
        inputs.faults.append(
            DeploymentFault(
                phase="binding", path=str(inputs.manifest_path), detail="empty bundle must carry no resolutions"
            )
        )
    if isinstance(empty_artifacts, list) and list(empty_artifacts):
        inputs.faults.append(
            DeploymentFault(
                phase="binding", path=str(inputs.manifest_path), detail="empty bundle must carry no artifacts"
            )
        )
    return not inputs.faults


def _fill_empty_collection(*, inputs: _BindingInputs, raws: dict[str, bytes]) -> None:
    """Empty-only branch: registry holds nothing (SKV3-04)."""
    if inputs.collection is not None:
        inputs.collection.bodies = {}
        inputs.collection.member_names = []
        inputs.collection.manifest_sha256 = sha256_bytes(inputs.man_raw)
        inputs.collection.members = []
        inputs.collection.contents = {}
        inputs.collection.prompt_raws = raws


def _verify_empty_binding(
    *,
    config: Path,
    policy: Path,
    bundle_dir: Path,
    home: Path,
    config_raw: bytes,
    policy_raw: bytes,
    cfg: WorkflowConfiguration,
    sources: list[dict[str, object]],
    req_raw: bytes,
    man_raw: bytes,
    man_doc: dict[str, object],
    val_doc: dict[str, object],
    requirements_path: Path,
    manifest_path: Path,
    validation_path: Path,
    faults: list[DeploymentFault],
    collection: _VerifiedCollection | None,
) -> VerifyResult:
    inputs = _BindingInputs(
        config=config,
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        config_raw=config_raw,
        policy_raw=policy_raw,
        cfg=cfg,
        sources=sources,
        req_raw=req_raw,
        man_raw=man_raw,
        man_doc=man_doc,
        val_doc=val_doc,
        requirements_path=requirements_path,
        manifest_path=manifest_path,
        validation_path=validation_path,
        faults=faults,
        collection=collection,
    )
    if not _check_requirements_sha_binding(inputs=inputs, early_return=False):
        return VerifyResult(ok=False, faults=tuple(faults))
    _check_empty_manifest_contents(inputs=inputs)
    raws: dict[str, bytes] = {}
    _check_prompts_binding_for_verify(inputs=inputs, raws=raws)
    _ = home
    _ = policy_raw
    if faults:
        return VerifyResult(ok=False, faults=tuple(faults))
    if not _check_verify_inputs_unchanged(inputs=inputs):
        return VerifyResult(ok=False, faults=tuple(faults))
    _fill_empty_collection(inputs=inputs, raws=raws)
    return VerifyResult(ok=True, faults=())


def _check_non_empty_membership_binding(*, inputs: _BindingInputs) -> bool:
    """Non-empty-only branch: stored membership and resolutions must match."""
    assert inputs.membership is not None
    membership = inputs.membership
    faults = inputs.faults
    stored_artifacts = inputs.man_doc.get("artifacts", [])
    stored_resolutions = inputs.man_doc.get("resolutions", [])
    if not isinstance(stored_artifacts, list) or not isinstance(stored_resolutions, list):
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.manifest_path),
                detail="manifest artifacts and resolutions must be arrays",
            )
        )
        return False
    expected_names = [name for name, _, _ in membership]
    stored_names = [
        str(item.get("name")) if isinstance(item, dict) else "" for item in stored_artifacts
    ]
    if stored_names != expected_names:
        faults.append(
            DeploymentFault(
                phase="binding",
                path=str(inputs.manifest_path),
                detail="manifest membership does not match the declared Skill Bundle",
            )
        )
    expected_symbolic: dict[str, str] = {}
    for _, source, ref in membership:
        if ref is not None and not is_full_commit_ref(ref):
            expected_symbolic[source] = ref
    stored_map: dict[tuple[str, str], str] = {}
    for stored_item in stored_resolutions:
        if not isinstance(stored_item, dict):
            continue
        stored_source = stored_item.get("sourceIdentity")
        stored_ref = stored_item.get("ref")
        stored_commit = stored_item.get("resolvedCommit")
        if (
            isinstance(stored_source, str)
            and isinstance(stored_ref, str)
            and isinstance(stored_commit, str)
        ):
            stored_map[(stored_source, stored_ref)] = stored_commit
    for expected_source, expected_ref in expected_symbolic.items():
        if (expected_source, expected_ref) not in stored_map:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(inputs.manifest_path),
                    detail="manifest is missing the saved resolution for the symbolic ref",
                )
            )
    for stored_source_key, stored_ref_key in list(stored_map.keys()):
        if (
            stored_source_key not in expected_symbolic
            or expected_symbolic.get(stored_source_key) != stored_ref_key
        ):
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=str(inputs.manifest_path),
                    detail="manifest carries an unused saved resolution",
                )
            )
    return not faults


def _reverify_store_for_binding(
    *, inputs: _BindingInputs
) -> tuple[list[_AdoptedMember], list[dict[str, object]]] | None:
    """Non-empty-only branch: re-verify store and compare manifest records."""
    assert inputs.membership is not None
    assert inputs.policy_obj is not None
    membership = inputs.membership
    faults = inputs.faults

    def _refuse(path: str, detail: str) -> None:
        faults.append(DeploymentFault(phase="binding", path=path, detail=detail))

    adopt_faults: list[DeploymentFault] = []
    readopted = _adopt_declared_subset(
        membership=membership,
        policy_obj=inputs.policy_obj,
        home=inputs.home,
        config_path=inputs.config,
        resolution_manifest=inputs.manifest_path,
        faults=adopt_faults,
    )
    for fault in adopt_faults:
        _refuse(fault.path, fault.detail)
    if readopted is None:
        return None
    readopted_members, re_resolutions = readopted
    stored_resolutions_raw = inputs.man_doc.get("resolutions", [])
    stored_artifacts_raw = inputs.man_doc.get("artifacts", [])
    if not isinstance(stored_resolutions_raw, list) or not isinstance(stored_artifacts_raw, list):
        _refuse(str(inputs.manifest_path), "manifest artifacts and resolutions must be arrays")
        return None
    stored_resolutions: list[object] = stored_resolutions_raw
    stored_artifacts: list[object] = stored_artifacts_raw
    if re_resolutions != stored_resolutions:
        _refuse(str(inputs.manifest_path), "manifest resolutions do not match the saved resolutions")
    by_stored = {
        str(item.get("name")): item
        for item in stored_artifacts
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    for member in readopted_members:
        stored = by_stored.get(member.outcome.name)
        if not isinstance(stored, dict):
            _refuse(str(inputs.manifest_path), f"manifest is missing skill {member.outcome.name!r}")
            continue
        expected_record = _artifact_record(member)
        normalised_stored = dict(stored)
        normalised_stored["verification"] = "recorded-installation"
        normalised_expected = dict(expected_record)
        normalised_expected["verification"] = "recorded-installation"
        if normalised_stored != normalised_expected:
            _refuse(
                str(inputs.manifest_path),
                f"manifest record for skill {member.outcome.name!r} does not match the installed store",
            )
    if faults:
        return None
    return (readopted_members, re_resolutions)


def _fill_non_empty_collection(
    *,
    inputs: _BindingInputs,
    readopted_members: list[_AdoptedMember],
    raws: dict[str, bytes],
) -> bool:
    """Non-empty-only branch: build activation bodies from verified bytes."""
    assert inputs.membership is not None
    membership = inputs.membership
    faults = inputs.faults
    if inputs.collection is None:
        return True
    bodies: dict[str, str] = {}
    for member in readopted_members:
        try:
            skill_md_text = member.skill_md_bytes.decode("utf-8")
        except UnicodeDecodeError:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=f"skills:{member.outcome.name}",
                    detail=f"skill {member.outcome.name!r} SKILL.md is not valid UTF-8",
                )
            )
            continue
        try:
            bodies[member.outcome.name] = delivery_for_review(
                name=member.outcome.name,
                skill_md_text=skill_md_text,
                contents=member.content_by_path,
                review=member.review,
            )
        except UnicodeDecodeError:
            faults.append(
                DeploymentFault(
                    phase="binding",
                    path=f"skills:{member.outcome.name}",
                    detail=f"skill {member.outcome.name!r} has a delivered file that is not valid UTF-8",
                )
            )
    if faults:
        return False
    declared_refs = {name: ref for name, _, ref in membership}
    identity_members: list[BundleMember] = []
    for member in readopted_members:
        outcome = member.outcome
        inventory = tuple(
            InventoryFile(
                path=str(item["path"]),
                sha256=str(item["sha256"]),
                executable=bool(item["executable"]),
            )
            for item in outcome.files
        )
        overlays = _overlay_records(outcome.overlays)
        identity_members.append(
            BundleMember(
                name=outcome.name,
                source_identity=outcome.source_identity,
                resolved_commit=outcome.resolved_commit,
                declared_ref=declared_refs.get(outcome.name),
                relative_source_path=outcome.relative_source_path,
                store_relative_path=outcome.store_relative_path,
                files=inventory,
                overlays=overlays,
                review=member.review,
            )
        )
    contents: dict[str, dict[str, bytes]] = {}
    for member in readopted_members:
        inject_paths = {item.path for item in member.review.files if item.disposition == "inject"}
        per_member: dict[str, bytes] = {"SKILL.md": member.skill_md_bytes}
        for inject_path in sorted(inject_paths):
            raw = member.content_by_path.get(inject_path)
            if raw is not None:
                per_member[inject_path] = raw
        contents[member.outcome.name] = per_member
    inputs.collection.bodies = bodies
    inputs.collection.member_names = [member.outcome.name for member in readopted_members]
    inputs.collection.manifest_sha256 = sha256_bytes(inputs.man_raw)
    inputs.collection.members = identity_members
    inputs.collection.contents = contents
    inputs.collection.prompt_raws = raws
    return True


def _verify_non_empty_binding(
    *,
    config: Path,
    policy: Path,
    bundle_dir: Path,
    home: Path,
    config_raw: bytes,
    policy_raw: bytes,
    cfg: WorkflowConfiguration,
    policy_obj: SkillPolicy,
    sources: list[dict[str, object]],
    membership: list[tuple[str, str, str | None]],
    req_raw: bytes,
    man_raw: bytes,
    man_doc: dict[str, object],
    val_doc: dict[str, object],
    requirements_path: Path,
    manifest_path: Path,
    validation_path: Path,
    faults: list[DeploymentFault],
    collection: _VerifiedCollection | None,
) -> VerifyResult:
    inputs = _BindingInputs(
        config=config,
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        config_raw=config_raw,
        policy_raw=policy_raw,
        cfg=cfg,
        sources=sources,
        req_raw=req_raw,
        man_raw=man_raw,
        man_doc=man_doc,
        val_doc=val_doc,
        requirements_path=requirements_path,
        manifest_path=manifest_path,
        validation_path=validation_path,
        faults=faults,
        collection=collection,
        policy_obj=policy_obj,
        membership=membership,
    )
    if not _check_requirements_sha_binding(inputs=inputs, early_return=True):
        return VerifyResult(ok=False, faults=tuple(faults))
    _check_non_empty_membership_binding(inputs=inputs)
    if faults:
        return VerifyResult(ok=False, faults=tuple(faults))
    reverified = _reverify_store_for_binding(inputs=inputs)
    if reverified is None:
        return VerifyResult(ok=False, faults=tuple(faults))
    readopted_members, _re_resolutions = reverified
    _ = _re_resolutions
    raws: dict[str, bytes] = {}
    _check_prompts_binding_for_verify(inputs=inputs, raws=raws)
    if faults:
        return VerifyResult(ok=False, faults=tuple(faults))
    if not _check_verify_inputs_unchanged(inputs=inputs):
        return VerifyResult(ok=False, faults=tuple(faults))
    if not _fill_non_empty_collection(inputs=inputs, readopted_members=readopted_members, raws=raws):
        return VerifyResult(ok=False, faults=tuple(faults))
    return VerifyResult(ok=True, faults=())

