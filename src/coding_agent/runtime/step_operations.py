"""Local Runtime Operations for the step-workflow runtime: ``check-readiness``,
``run-validation`` and ``commit-and-push`` (plus revision binding of evidence).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.1 (the
catalog and its preconditions: ``requires``, the Gate before a write),
§10.2 (``check-readiness``: the Project Profile from either source in ADR 0030,
the Supported Toolchain Matrix, declared services, then ``bootstrap``;
``ready`` / ``not-ready`` / ``error``), §10.3 (``run-validation``: the pinned Validation Contract on the
current tree; ``passed`` / ``failed`` with Validation Evidence bound to the
tree's revision identity), §10.4 (``commit-and-push``: stage as ``git add
-A``, commit with explicit parents under the Agent Identity with the Attempt
trailer, fast-forward pushes only, compare-and-swap to a pull-request head
with ``stale-head``, the ``.github/workflows/`` authorship refusal),
§10.8 (``update-from-base``: merge the pinned Base Tip without committing;
``merged`` / ``conflicted`` / ``up-to-date``) and §13.4 (every
runtime-produced evidence record carries the tree identity: the commit when
clean, otherwise a digest over tracked plus non-ignored untracked files).

Slice S7a of ``docs/plan/step-workflow-implementation-plan.md``. Reuses
``profile/`` (parsing, readiness, toolchain, services), ``validate/``
(the Validation Contract harness, JUnit parsing, outcome classification)
and ``runtime/git.py`` (the mirror/workspace/push helpers, all
fast-forward only). Additive: until the S10 cutover the released Worker
keeps running the MVP runtime and nothing here is reachable from
``agent run``; the compiled Workflow graph calls these executors only when
a run injects an :class:`OperationRunner`.

Matrix row ids: OP-1 … OP-6, OP-13, OP-22 … OP-26, STEP-15.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.profile import (
    GITHUB_PROFILE,
    CodeHostProfile,
)
from coding_agent.inputs.profile import (
    WORKFLOWS_PATH_PREFIX as WORKFLOWS_PATH_PREFIX,  # noqa: PLC0414 -- re-exported; tests assert step_operations.WORKFLOWS_PATH_PREFIX
)
from coding_agent.inputs.profile import (
    WORKFLOWS_PATH_ROOT as WORKFLOWS_PATH_ROOT,  # noqa: PLC0414 -- re-exported; tests assert step_operations.WORKFLOWS_PATH_ROOT
)
from coding_agent.ledger.protocols import LocalOperationLedger
from coding_agent.ledger.records import MergePending
from coding_agent.ledger.store import RunLedger
from coding_agent.profile.parser import (
    InvalidProfile,
    MissingReadinessFacts,
    UnknownSchema,
    parse_profile_yaml,
)
from coding_agent.profile.readiness import (
    ProfileSources,
    Ready,
    UnsupportedEnvironment,
    evaluate_readiness,
)
from coding_agent.profile.schema import ProjectProfile
from coding_agent.profile.services import ServiceProber
from coding_agent.profile.substitution import render_command
from coding_agent.profile.toolchain import SupportedToolchainMatrix
from coding_agent.runtime.footprint import collect_dirty_digests
from coding_agent.runtime.git import (
    GitFailure,
    head_revision,
    read_file_at_revision,
)
from coding_agent.runtime.redaction import Redactable
from coding_agent.runtime.step_limits import AttemptBudgets
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit
from coding_agent.validate.harness import CommandContext, run_validation_contract
from coding_agent.validate.results import RawCommandResult, classify
from coding_agent.validate.runner import CommandRunner, capped_runner
from coding_agent.workflow.schema import WorkflowStep

PROFILE_RELPATH = "docs/agents/project-profile.yml"
"""The Project Profile path, fixed by contract §10.2 (never configurable)."""


class ProfileUnavailable(Exception):
    """A Workflow that needs a Validation Contract cannot pin one.

    Raised after the Claim where the profile is missing or broken at the
    Attempt's start commit. The poll loop ends the Attempt
    ``internal-failure`` through finalisation and records the durable Halt
    ``profile-unavailable``. Carries the full Attempt reason, naming the
    searched path and revision.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason

OPERATION_TIMEOUT_SECONDS = 600.0
"""Code-owned bound for one local-operation command run (§10, §11.5).

Operations are bounded by code-owned timeouts, never by ``limits``. The
runner adapters already carry this default; the name here documents the
guarantee where the operation builds its own context.
"""

CheckReadinessResultName = Literal["ready", "not-ready", "error"]
RunValidationResultName = Literal["passed", "failed"]
CommitPushResultName = Literal[
    "pushed",
    "no-changes",
    "no-changes-with-handoff",
    "unavailable-revision",
    "stale-head",
    "requirement-unmet",
    "error",
]
UpdateFromBaseResultName = Literal["merged", "conflicted", "up-to-date", "error"]


CONFLICT_MARKER_PREFIXES = ("<<<<<<<", "=======", ">>>>>>>")
"""Conflict-marker prefixes refused in a merge commit's conflicted paths (§10.8).

A line in a conflicted path beginning with exactly these seven characters
means the conflict is unresolved; ``commit-and-push`` ends ``error`` and
names the paths. No new result is added to the ``commit-and-push`` catalog.
"""


def has_conflict_marker(content: bytes) -> bool:
    """Whether staged content still carries an unresolved conflict marker (§10.8)."""
    text = content.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith(CONFLICT_MARKER_PREFIXES):
            return True
    return False


# --- Tree identity (§13.4) ----------------------------------------------------


def tree_identity(workspace: Path) -> str:
    """The identity of the tree the runtime produced evidence on (§13.4).

    The commit (``HEAD``) when the tree is clean, otherwise a hex digest
    over tracked plus non-ignored untracked files — the Execution Footprint
    set. The digest folds in ``HEAD`` (so two checkouts with the same dirty
    paths but different bases differ) and every dirty path's content
    digest, sorted by path. An unreadable tree state never reports clean:
    it yields a ``dirty:`` digest, so an unknown state cannot pass as the
    commit it might not be.

    Matrix row id: STEP-15.
    """
    try:
        head = head_revision(workspace)
    except GitFailure:
        head = "no-head"
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=workspace,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        completed = None
    if completed is None or completed.returncode != 0:
        marker = hashlib.sha256(f"unreadable:{head}".encode()).hexdigest()
        return f"dirty:{marker}"
    if not completed.stdout.strip():
        return head
    digests = collect_dirty_digests(workspace)
    material = "\0".join(
        f"{path}\0{digests.get(path)}" for path in sorted(digests)
    )
    digest = hashlib.sha256(f"{head}\0{material}".encode()).hexdigest()
    return f"dirty:{digest}"


# --- check-readiness (§10.2) --------------------------------------------------


@dataclass(frozen=True)
class CheckReadinessOutcome:
    """One ``check-readiness`` Step Execution's end (§10.2)."""

    result: CheckReadinessResultName
    facts: dict[str, object]
    detail: str
    profile: ProjectProfile | None = None


def run_check_readiness(
    *,
    workspace: Path,
    profile_text: str | None,
    matrix: SupportedToolchainMatrix,
    service_env: Mapping[str, str],
    prober: ServiceProber,
    runner: CommandRunner,
    evidence_dir: Path,
    profile_source: str = PROFILE_RELPATH,
    profile_origin: str = "target-repository",
    repository_profile_ignored: bool = False,
) -> CheckReadinessOutcome:
    """Run ``check-readiness`` on the current tree (§10.2, ADR 0030).

    Reads the Project Profile ``profile_text`` (already read at the start
    commit by the caller, or the instance-supplied text pinned at Claim),
    checks the toolchain against the Supported
    Toolchain Matrix and the declared services for reachability, then runs
    ``bootstrap``. ``not-ready`` names exactly what is missing or wrong;
    ``error`` means ``bootstrap`` failed. There is no model call on any
    path (matrix row OP-2): this function takes no model.

    ``profile_source`` stays the location label recorded in
    ``sources_searched`` (the repository relpath, or
    ``workflow-configuration`` where the deployment supplies the contract);
    ``profile_origin`` is the ``profile_source`` fact value
    (``target-repository`` or ``workflow-configuration``). Where the
    deployment supplies the contract and the repository still carries its own
    profile, ``repository_profile_ignored`` records that the repository file
    was ignored — never a refusal.
    """

    def _base_facts() -> dict[str, object]:
        facts: dict[str, object] = {"profile_source": profile_origin}
        if repository_profile_ignored:
            facts["repository_profile_ignored"] = True
        return facts

    if profile_text is None:
        missing = (
            f"{PROFILE_RELPATH}: no Project Profile at the Base Revision",
        )
        return CheckReadinessOutcome(
            result="not-ready",
            facts={**_base_facts(), "missing": list(missing)},
            detail=f"not-ready: {'; '.join(missing)}",
            profile=None,
        )
    resolution = evaluate_readiness(
        ProfileSources(
            profile_yaml_text=profile_text,
            sources_searched=(profile_source,),
        ),
        matrix,
        service_env,
        prober,
    )
    if isinstance(resolution, UnsupportedEnvironment):
        facts: dict[str, object] = {
            **_base_facts(),
            "unsupported": resolution.detail,
            "reason": resolution.reason,
        }
        return CheckReadinessOutcome(
            result="not-ready",
            facts=facts,
            detail=f"not-ready: {resolution.detail}",
            profile=None,
        )
    if isinstance(resolution, MissingReadinessFacts):
        return CheckReadinessOutcome(
            result="not-ready",
            facts={**_base_facts(), "missing": list(resolution.missing)},
            detail=f"not-ready: {'; '.join(resolution.missing)}",
            profile=None,
        )
    if isinstance(resolution, InvalidProfile):
        return CheckReadinessOutcome(
            result="not-ready",
            facts={**_base_facts(), "invalid": resolution.detail},
            detail=f"not-ready: {resolution.detail}",
            profile=None,
        )
    assert isinstance(resolution, Ready)
    profile = resolution.profile
    working_directory = workspace / profile.working_directory
    try:
        command = render_command(profile.bootstrap, evidence_dir=evidence_dir)
    except ValueError as exc:
        return CheckReadinessOutcome(
            result="error",
            facts={
                **_base_facts(),
                "bootstrap": f"unrenderable bootstrap template: {exc}",
            },
            detail=f"error: unrenderable bootstrap template: {exc}",
            profile=profile,
        )
    try:
        executed = runner.run(command, cwd=working_directory)
    except Exception as exc:
        return CheckReadinessOutcome(
            result="error",
            facts={
                **_base_facts(),
                "bootstrap": f"bootstrap raised {exc!r}",
            },
            detail=f"error: bootstrap raised {exc!r}",
            profile=profile,
        )
    toolchain_facts: dict[str, object] = {
        "runtime": profile.toolchain.runtime,
        "version": profile.toolchain.version,
        "package_manager": profile.toolchain.package_manager,
    }
    service_facts: list[object] = [
        {"name": service.name, "url_env": service.url_env}
        for service in profile.services
    ]
    if executed.exit_code != 0:
        return CheckReadinessOutcome(
            result="error",
            facts={
                **_base_facts(),
                "toolchain": toolchain_facts,
                "services": service_facts,
                "bootstrap": {
                    "command": executed.command,
                    "exit_code": executed.exit_code,
                    "timed_out": executed.timed_out,
                },
            },
            detail=f"error: bootstrap exited {executed.exit_code}",
            profile=profile,
        )
    return CheckReadinessOutcome(
        result="ready",
        facts={
            **_base_facts(),
            "toolchain": toolchain_facts,
            "services": service_facts,
            "bootstrap": {
                "command": executed.command,
                "exit_code": 0,
                "timed_out": executed.timed_out,
            },
        },
        detail="ready: bootstrap ran",
        profile=profile,
    )


def read_profile_at_commit(workspace: Path, commit: str) -> str | None:
    """Read the Project Profile as committed at ``commit`` (§10.2).

    The Validation Contract is the profile as it stands at the start
    commit; this is the read the operation runner pins.
    """
    return read_file_at_revision(workspace, commit, PROFILE_RELPATH)


# --- run-validation (§10.3) ---------------------------------------------------


@dataclass(frozen=True)
class ValidationCommandEvidence:
    """One Validation Contract command's evidence, bound to a tree (§13.4)."""

    name: str
    command: str
    exit_code: int
    executed: int | None
    failure_ids: frozenset[str]
    timed_out: bool = False


@dataclass(frozen=True)
class RunValidationOutcome:
    """One ``run-validation`` Step Execution's end (§10.3)."""

    result: RunValidationResultName
    tree_id: str
    evidence: tuple[ValidationCommandEvidence, ...]
    facts: dict[str, object]
    detail: str


def _evidence_of(result: RawCommandResult) -> ValidationCommandEvidence:
    executed: int | None = None
    failure_ids: frozenset[str] = frozenset()
    if result.junit is not None:
        executed = result.junit.executed
        if result.evidence_declared:
            failure_ids = result.junit.failure_ids
    return ValidationCommandEvidence(
        name=result.name,
        command=result.command,
        exit_code=result.exit_code,
        executed=executed,
        failure_ids=failure_ids,
        timed_out=result.timed_out,
    )


def run_run_validation(
    *,
    workspace: Path,
    profile: ProjectProfile,
    runner: CommandRunner,
    evidence_dir: Path,
    tree_id: str | None = None,
) -> RunValidationOutcome:
    """Run the pinned Validation Contract on the current tree (§10.3).

    Runs ``test_all`` and every check through the runtime-owned harness —
    commands from the pinned contract, credentials stripped by the runner,
    whole process group killed on timeout — and yields ``passed`` / ``failed``.
    Failed means a non-zero exit or any reported test failure. The returned
    evidence is bound to the tree's revision identity ``tree_id`` (§13.4):
    the commit when clean, otherwise the dirty-tree digest.
    """
    tree = tree_id if tree_id is not None else tree_identity(workspace)
    context = CommandContext(
        runner=runner,
        working_directory=workspace / profile.working_directory,
        evidence_dir=evidence_dir,
        workspace_root=workspace,
    )
    try:
        delivery = run_validation_contract(profile, context)
    except Exception as exc:
        return RunValidationOutcome(
            result="failed",
            tree_id=tree,
            evidence=(),
            facts={"tree_id": tree, "harness_error": f"{exc!r}"},
            detail=f"failed: validation harness raised {exc!r}",
        )
    evidence = tuple(_evidence_of(item) for item in delivery)
    failed = [item for item in delivery if classify(item) != "passed"]
    facts: dict[str, object] = {
        "tree_id": tree,
        "commands": [
            {
                "name": item.name,
                "command": item.command,
                "exit_code": item.exit_code,
                "executed": item.executed,
                "failure_ids": sorted(item.failure_ids),
                "timed_out": item.timed_out,
            }
            for item in evidence
        ],
    }
    if failed:
        names = ", ".join(item.name for item in failed)
        return RunValidationOutcome(
            result="failed",
            tree_id=tree,
            evidence=evidence,
            facts=facts,
            detail=f"failed: {names}",
        )
    return RunValidationOutcome(
        result="passed",
        tree_id=tree,
        evidence=evidence,
        facts=facts,
        detail="passed",
    )


@dataclass
class ValidationRegistry:
    """Which trees hold a ``passed`` validation (§10.1, ``requires``).

    Keyed by tree identity, so evidence from the base tree never satisfies
    ``requires`` for the revision being published: it is bound to a
    different tree. A commit created by ``commit-and-push`` from a dirty
    tree inherits the result recorded for that tree's dirty identity
    (§10.4, §13.4).
    """

    passed: dict[str, bool] = field(default_factory=dict)

    def record(self, tree_id: str, passed: bool) -> None:
        """Remember one ``run-validation`` end for its tree."""
        self.passed[tree_id] = passed

    def inherit_result(self, source_tree_id: str, new_tree_id: str) -> None:
        """Bind a new identity to the result recorded for another identity.

        A commit made from a dirty tree carries that tree's content, so the
        new commit inherits the dirty tree's validation result (§10.4).
        No record on the source binds nothing on the target; a later
        ``record`` on the target still overrides the inherited binding.
        """
        if source_tree_id == new_tree_id:
            return
        if source_tree_id not in self.passed:
            return
        self.passed[new_tree_id] = self.passed[source_tree_id]

    def holds(
        self,
        requires: tuple[tuple[str, str], ...],
        tree_id: str,
    ) -> bool:
        """Whether every ``requires`` entry holds for ``tree_id``."""
        for name, expected in requires:
            if (name, expected) == ("run-validation", "passed"):
                if not self.passed.get(tree_id, False):
                    return False
            else:  # pragma: no cover - the validator admits no other entry
                return False
        return True


# --- commit-and-push (§10.4) --------------------------------------------------


class GateFailed(Exception):
    """A Gate before a write found Drift or withdrawal (§7.3, §10.1).

    Never routed: the Attempt ends with the runtime-only outcome ``status``.
    """

    def __init__(self, status: str, reason: str) -> None:
        super().__init__(f"{status}: {reason}")
        self.status = status
        self.reason = reason


GateChecker = Callable[[], GateResult]
"""Re-read the input and answer the Gate before a write (§7.3, §10.1)."""


@dataclass(frozen=True)
class CommitPushOutcome:
    """One ``commit-and-push`` Step Execution's end (§10.4)."""

    result: CommitPushResultName
    revision: str | None
    facts: dict[str, object]
    detail: str


@dataclass(frozen=True)
class ClaimedHandoffVerification:
    """The verified Claim-pinned handoff coordinates (§8, §10.4, §10.5).

    Model-free: every coordinate comes from the runtime Claim pin, never
    from model output. ``ok`` holds exactly where the workspace HEAD is
    the claimed work commit, the claimed named ref still resolves remotely
    to exactly that commit, the recorded Base Revision is an ancestor of
    HEAD, and the base-to-HEAD tree diff is nonempty. Otherwise ``reason``
    names the actionable diagnostic and ``facts`` carries the evidence
    (claimed ref, expected vs resolved SHAs, base revision,
    diff-empty vs unverifiable distinction).
    """

    ok: bool
    head: str | None
    remote_sha: str | None
    ancestor: bool | None
    reason: str
    facts: dict[str, object]


def verify_claimed_handoff(
    git: AttemptWorkspaceGit,
    *,
    claimed_work_commit: str,
    claimed_ref: str,
    claimed_base_revision: str,
    tree_id: str | None = None,
) -> ClaimedHandoffVerification:
    """Verify the Claim-pinned handoff coordinates on the exact tree (§8).

    Re-resolves the claimed named ref remotely and the Base Revision
    ancestry locally, on the workspace HEAD as it stands now. Any failure
    — a moved or missing ref, an unverifiable base, an empty diff —
    yields ``ok=False`` with an actionable ``reason`` and diagnostic
    ``facts``; it never raises for an expected verification miss (only
    for an unreadable workspace, which the caller reports as ``error``).
    """
    base_facts: dict[str, object] = {
        "claimed_ref": claimed_ref,
        "claimed_work_commit": claimed_work_commit,
        "base_revision": claimed_base_revision,
    }
    if tree_id is not None:
        base_facts["tree_id"] = tree_id
    try:
        head = git.head_sha()
    except Exception as exc:
        return ClaimedHandoffVerification(
            ok=False,
            head=None,
            remote_sha=None,
            ancestor=None,
            reason=f"unavailable-revision: could not read HEAD: {exc!r}",
            facts={**base_facts},
        )
    if head != claimed_work_commit:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=None,
            ancestor=None,
            reason=(
                "unavailable-revision: the workspace HEAD "
                f"{head} is not the claimed work commit "
                f"{claimed_work_commit}"
            ),
            facts={**base_facts, "head": head},
        )
    try:
        remote = git.remote_sha(claimed_ref)
    except Exception as exc:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=None,
            ancestor=None,
            reason=(
                f"unavailable-revision: could not resolve the claimed ref "
                f"{claimed_ref!r} remotely: {exc!r}"
            ),
            facts={**base_facts, "head": head},
        )
    if remote is None:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=None,
            ancestor=None,
            reason=(
                f"unavailable-revision: the claimed ref {claimed_ref!r} "
                f"no longer serves a revision remotely"
            ),
            facts={**base_facts, "head": head, "resolved": None},
        )
    if remote != head:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=remote,
            ancestor=None,
            reason=(
                f"unavailable-revision: the claimed ref {claimed_ref!r} "
                f"moved: it resolves to {remote}, not the validated "
                f"workspace HEAD {head}"
            ),
            facts={**base_facts, "head": head, "resolved": remote},
        )
    try:
        ancestor = git.is_ancestor(claimed_base_revision, head)
    except Exception as exc:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=remote,
            ancestor=None,
            reason=(
                "unavailable-revision: the recorded Base Revision "
                f"{claimed_base_revision} is unverifiable in history: {exc!r}"
            ),
            facts={**base_facts, "head": head, "resolved": remote},
        )
    if not ancestor:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=remote,
            ancestor=False,
            reason=(
                "unavailable-revision: the recorded Base Revision "
                f"{claimed_base_revision} is not an ancestor of the "
                f"validated HEAD {head}"
            ),
            facts={**base_facts, "head": head, "resolved": remote},
        )
    try:
        changed = git.diff_names(claimed_base_revision, head)
    except Exception as exc:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=remote,
            ancestor=True,
            reason=(
                "unavailable-revision: the base-to-HEAD diff is "
                f"unverifiable: {exc!r}"
            ),
            facts={**base_facts, "head": head, "resolved": remote},
        )
    if not changed:
        return ClaimedHandoffVerification(
            ok=False,
            head=head,
            remote_sha=remote,
            ancestor=True,
            reason=(
                "unavailable-revision: the base-to-HEAD diff is empty: "
                f"no inherited work to deliver from {claimed_ref!r}"
            ),
            facts={
                **base_facts,
                "head": head,
                "resolved": remote,
                "empty_diff": True,
            },
        )
    return ClaimedHandoffVerification(
        ok=True,
        head=head,
        remote_sha=remote,
        ancestor=True,
        reason="",
        facts={
            **base_facts,
            "head": head,
            "resolved": remote,
            "changed_files": len(changed),
        },
    )


def _is_workflows_path(path: str, *, profile: CodeHostProfile = GITHUB_PROFILE) -> bool:
    """Whether ``path`` is the workflows directory or a file under it (§10.4)."""
    return profile.is_workflows_path(path)


def _unresolved_conflict_paths(
    git: AttemptWorkspaceGit, conflicted_paths: tuple[str, ...] | list[str]
) -> list[str]:
    """Conflicted paths whose staged content still carries markers (§10.8)."""
    marked: list[str] = []
    for path in conflicted_paths:
        content = git.read_staged_blob(path)
        if content is not None and has_conflict_marker(content):
            marked.append(path)
    return marked


def _workflows_violation_paths(
    git: AttemptWorkspaceGit,
    revision: str,
    parents: list[str],
    *,
    profile: CodeHostProfile = GITHUB_PROFILE,
) -> list[str]:
    """Paths under ``.github/workflows/`` not taken verbatim from a parent (§10.4).

    A path changed against every parent whose content in the new commit is
    not byte-identical to its content in at least one parent is refused. For
    a single-parent commit this is exactly the old rule: any workflows
    change is a violation. A base change brought in by the merge matches
    the Base Tip parent verbatim and is allowed; a hand edit — including a
    hand-resolved conflict in a workflows file — matches no parent.
    """
    changed: set[str] = set()
    for parent in parents:
        changed.update(git.diff_names(parent, revision))
    violating: list[str] = []
    for path in sorted(changed):
        if not _is_workflows_path(path, profile=profile):
            continue
        try:
            new_blob = git.read_blob(revision, path)
        except Exception:
            new_blob = None
        allowed = False
        for parent in parents:
            try:
                parent_blob = git.read_blob(parent, path)
            except Exception:  # noqa: S112 -- best-effort ancestry check: an unreadable parent blob just does not match
                continue
            if parent_blob == new_blob:
                allowed = True
                break
        if not allowed:
            violating.append(path)
    return violating


def commit_message_for_attempt(attempt_id: str, summary: str | None = None) -> str:
    """The commit message for a step-workflow snapshot (§14.4).

    Carries the Attempt id as a trailer, so the Worker's own commit is told
    apart from a human's by the same rule that reads every Attempt Marker.
    """
    first_line = summary or f"{attempt_id} workspace snapshot"
    return f"{first_line}\n\nAttempt: {attempt_id}"


@dataclass
class _CommitPushState:
    """Mutable cross-stage state for the commit-and-push pipeline.

    Inputs mirror :func:`run_commit_and_push` parameters; the rest is
    the snapshot/commit/push bookkeeping the body held as locals.
    """

    git: AttemptWorkspaceGit
    attempt_id: str
    input_type: str
    branch: str
    expected_head: str | None
    start_commit: str
    with_requires: tuple[tuple[str, str], ...]
    validation_registry: ValidationRegistry | None
    tree_id: str | None
    gate: GateChecker | None
    ledger: LocalOperationLedger | None
    step_id: str
    seq: int
    commit_summary: str | None
    report_inherited_work: bool
    claimed_work_commit: str | None
    claimed_ref: str | None
    claimed_base_revision: str | None
    tree: str = None  # type: ignore[assignment]
    registry: ValidationRegistry = None  # type: ignore[assignment]
    clean: bool = False
    pending: MergePending | None = None
    current: str = None  # type: ignore[assignment]
    remote: str | None = None
    wanted: str | None = None
    head_before: str = None  # type: ignore[assignment]
    remote_before: str | None = None
    parents: list[str] = None  # type: ignore[assignment]
    revision: str = None  # type: ignore[assignment]


def _commit_push_intent(state: _CommitPushState, payload: str, target: Mapping[str, object]) -> None:
    """Record the effect intent on the operation ledger, where present."""
    if state.ledger is not None:
        state.ledger.record_step_effect_intent(
            state.attempt_id,
            state.step_id,
            state.seq,
            0,
            rendered_payload=payload,
            expected_target=target,
        )


def _commit_push_receipt(state: _CommitPushState, remote_id: str | None) -> None:
    """Record the effect receipt on the operation ledger, where present."""
    if state.ledger is not None:
        state.ledger.record_step_effect_receipt(
            state.attempt_id, state.step_id, state.seq, 0, remote_id=remote_id
        )


def _commit_push_not_performed(state: _CommitPushState, reason: str) -> None:
    """Record the effect as not performed on the operation ledger, where present."""
    if state.ledger is not None:
        state.ledger.record_step_effect_not_performed(
            state.attempt_id, state.step_id, state.seq, 0, reason=reason
        )


def _commit_push_clean_no_changes(state: _CommitPushState, current: str, plain_detail: str) -> CommitPushOutcome:
    """The clean-tree outcome: plain or inherited-work (§10.4).

    Byte-for-byte today's ``no-changes`` unless the step opted in with
    ``report-inherited-work`` and the Attempt carries Claim-pinned
    handoff coordinates: then the inherited work is verified on this
    exact tree, yielding ``no-changes-with-handoff`` where every
    coordinate holds and ``unavailable-revision`` — never plain
    ``no-changes`` — where any fails, so a missing ref cannot mask as
    emptiness.
    """
    if (
        state.report_inherited_work
        and state.claimed_work_commit is not None
        and state.claimed_ref is not None
        and state.claimed_base_revision is not None
    ):
        verification = verify_claimed_handoff(
            state.git,
            claimed_work_commit=state.claimed_work_commit,
            claimed_ref=state.claimed_ref,
            claimed_base_revision=state.claimed_base_revision,
            tree_id=state.tree,
        )
        head = verification.head if verification.head is not None else current
        if verification.ok:
            return CommitPushOutcome(
                result="no-changes-with-handoff",
                revision=head,
                facts={
                    "tree_id": state.tree,
                    "branch": state.branch,
                    "revision": head,
                    "claimed_ref": state.claimed_ref,
                    "claimed_work_commit": state.claimed_work_commit,
                    "base_revision": state.claimed_base_revision,
                    "inherited": True,
                },
                detail=(
                    "no-changes-with-handoff: the workspace is clean and "
                    f"serves verified inherited work from {state.claimed_ref!r} "
                    f"at {head}"
                ),
            )
        return CommitPushOutcome(
            result="unavailable-revision",
            revision=head,
            facts={
                **verification.facts,
                "branch": state.branch,
                "revision": head,
            },
            detail=verification.reason,
        )
    return CommitPushOutcome(
        result="no-changes",
        revision=current,
        facts={"tree_id": state.tree, "branch": state.branch, "revision": current},
        detail=plain_detail,
    )


def _commit_push_snapshot(state: _CommitPushState) -> CommitPushOutcome | None:
    """Resolve the tree and registry; refuse unmet requirements."""
    state.tree = state.tree_id if state.tree_id is not None else tree_identity(state.git.workspace)
    state.registry = state.validation_registry if state.validation_registry is not None else ValidationRegistry()
    if state.with_requires and not state.registry.holds(state.with_requires, state.tree):
        return CommitPushOutcome(
            result="requirement-unmet",
            revision=None,
            facts={"tree_id": state.tree, "requires": [list(pair) for pair in state.with_requires]},
            detail="requirement-unmet: no passed run-validation is bound to this tree",
        )
    if state.gate is not None:
        verdict = state.gate()
        if verdict.status != "ok":
            raise GateFailed(verdict.status, verdict.reason or verdict.status)
    return None


def _commit_push_prepare(state: _CommitPushState) -> CommitPushOutcome | None:
    """Clear merge state, read the pending parent and the worktree state."""
    if state.input_type not in ("issue", "pull-request"):
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree, "input_type": state.input_type},
            detail=f"error: unknown input type {state.input_type!r}",
        )

    # Merge state left by `shell` is ignored and cleared before anything
    # else: it never becomes a commit parent (§10.4).
    try:
        state.git.clear_merge_state()
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree},
            detail=f"error: could not clear git merge state: {exc!r}",
        )

    state.pending = None
    if state.ledger is not None and state.input_type == "pull-request":
        try:
            state.pending = state.ledger.get_merge_pending(state.attempt_id)
        except Exception as exc:
            return CommitPushOutcome(
                result="error",
                revision=None,
                facts={"tree_id": state.tree},
                detail=f"error: could not read the pending merge parent: {exc!r}",
            )

    try:
        state.clean = state.git.is_clean()
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree},
            detail=f"error: could not read the working tree: {exc!r}",
        )
    return None


def _commit_push_handle_clean(state: _CommitPushState) -> CommitPushOutcome | None:
    """Serve a clean tree directly, without creating a commit."""
    if not state.clean:
        return None
    try:
        state.current = state.git.head_sha()
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree},
            detail=f"error: could not read HEAD: {exc!r}",
        )
    try:
        state.remote = state.git.remote_sha(state.branch)
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.current},
            detail=f"error: could not read the remote head: {exc!r}",
        )
    if state.input_type == "issue":
        return _commit_push_clean_issue(state)
    return _commit_push_clean_pull_request(state)


def _commit_push_clean_issue(state: _CommitPushState) -> CommitPushOutcome:
    """Serve a clean issue tree: fast-forward the branch or report no changes."""
    if state.remote == state.current:
        return _commit_push_clean_no_changes(state, 
            state.current,
            "no-changes: the workspace is clean and the branch is up to date",
        )
    if state.remote is not None:
        return CommitPushOutcome(
            result="error",
            revision=state.current,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.current},
            detail="error: the remote branch moved; the push is not performed",
        )
    if state.current == state.start_commit:
        return _commit_push_clean_no_changes(state, 
            state.current,
            "no-changes: the workspace is clean and the Attempt made no commit",
        )
    _commit_push_intent(
        state,
        f"commit-and-push {state.attempt_id}: push {state.current} to {state.branch}",
        {
            "operation": "commit-and-push",
            "branch": state.branch,
            "revision": state.current,
            "expected_head": state.remote or "",
            "remote_ref": f"refs/heads/{state.branch}",
        },
    )
    try:
        state.git.push_issue_branch(state.branch)
    except Exception as exc:
        _commit_push_not_performed(state, f"error: {exc}")
        return CommitPushOutcome(
            result="error",
            revision=state.current,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.current},
            detail=f"error: push failed: {exc}",
        )
    _commit_push_receipt(state, state.current)
    return CommitPushOutcome(
        result="pushed",
        revision=state.current,
        facts={"tree_id": state.tree, "branch": state.branch, "revision": state.current},
        detail=f"pushed: {state.current} to {state.branch}",
    )


def _commit_push_clean_pull_request(state: _CommitPushState) -> CommitPushOutcome:
    """Serve a clean pull-request tree: advance the Input Head or report no changes."""
    state.wanted = state.expected_head
    if state.wanted is not None and state.remote != state.wanted:
        _commit_push_not_performed(state, "stale-head: the remote head moved")
        return CommitPushOutcome(
            result="stale-head",
            revision=state.current,
            facts={"tree_id": state.tree, "branch": state.branch, "expected_head": state.wanted},
            detail="stale-head: the remote head differs from the Input Head",
        )
    if state.remote == state.current:
        return _commit_push_clean_no_changes(state, 
            state.current,
            "no-changes: the workspace is clean and the head is up to date",
        )
    _commit_push_intent(
        state,
        f"commit-and-push {state.attempt_id}: push {state.current} to {state.branch}",
        {
            "operation": "commit-and-push",
            "branch": state.branch,
            "revision": state.current,
            "expected_head": state.wanted or "",
            "remote_ref": f"refs/heads/{state.branch}",
        },
    )
    try:
        state.git.push_ref(state.current, state.branch)
    except Exception as exc:
        try:
            moved = state.git.remote_sha(state.branch)
        except Exception:
            moved = None
        if state.wanted is not None and moved != state.wanted:
            _commit_push_not_performed(state, "stale-head: the remote head moved")
            return CommitPushOutcome(
                result="stale-head",
                revision=state.current,
                facts={"tree_id": state.tree, "branch": state.branch, "expected_head": state.wanted},
                detail="stale-head: the remote head differs from the Input Head",
            )
        _commit_push_not_performed(state, f"error: {exc}")
        return CommitPushOutcome(
            result="error",
            revision=state.current,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.current},
            detail=f"error: push failed: {exc}",
        )
    _commit_push_receipt(state, state.current)
    return CommitPushOutcome(
        result="pushed",
        revision=state.current,
        facts={
            "tree_id": state.tree,
            "branch": state.branch,
            "revision": state.current,
            "input_head": state.current,
        },
        detail=f"pushed: {state.current} to {state.branch}; the Input Head advances",
    )


def _commit_push_pre_commit_checks(state: _CommitPushState) -> CommitPushOutcome | None:
    """Refuse moved remotes and stage the pre-commit tree."""

    # Without a pending second parent the pre-commit working-tree check
    # stands as before. With one, the base merge legitimately brings base
    # content into the tree, so only the post-commit authorship check
    # governs (§10.4).
    if state.pending is None:
        try:
            if state.git.touches_workflows():
                return CommitPushOutcome(
                    result="error",
                    revision=None,
                    facts={"tree_id": state.tree, "branch": state.branch},
                    detail=(
                        "error: the workspace touches "
                        f"{WORKFLOWS_PATH_ROOT}/; the push is refused"
                    ),
                )
        except Exception as exc:
            return CommitPushOutcome(
                result="error",
                revision=None,
                facts={"tree_id": state.tree, "branch": state.branch},
                detail=f"error: could not inspect the working tree: {exc!r}",
            )
    try:
        state.head_before = state.git.head_sha()
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree, "branch": state.branch},
            detail=f"error: could not read HEAD: {exc!r}",
        )
    try:
        state.remote_before = state.git.remote_sha(state.branch)
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree, "branch": state.branch},
            detail=f"error: could not read the remote head: {exc!r}",
        )
    if state.input_type == "issue":
        if state.remote_before is not None and state.remote_before != state.head_before:
            return CommitPushOutcome(
                result="error",
                revision=state.head_before,
                facts={"tree_id": state.tree, "branch": state.branch, "revision": state.head_before},
                detail="error: the remote branch moved; the push is not performed",
            )
    else:
        state.wanted = state.expected_head
        if state.wanted is not None and state.remote_before != state.wanted:
            return CommitPushOutcome(
                result="stale-head",
                revision=state.head_before,
                facts={"tree_id": state.tree, "branch": state.branch, "expected_head": state.wanted},
                detail="stale-head: the remote head differs from the Input Head",
            )
    return None


def _commit_push_create_commit(state: _CommitPushState) -> CommitPushOutcome | None:
    """Create the Attempt commit and consume the pending parent."""
    try:
        state.git.stage_all()
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree, "branch": state.branch},
            detail=f"error: commit failed: {exc}",
        )
    if state.pending is not None:
        try:
            marked = _unresolved_conflict_paths(state.git, state.pending.conflicted_paths)
        except Exception as exc:
            return CommitPushOutcome(
                result="error",
                revision=None,
                facts={"tree_id": state.tree, "branch": state.branch},
                detail=f"error: could not inspect the staged merge: {exc!r}",
            )
        if marked:
            return CommitPushOutcome(
                result="error",
                revision=None,
                facts={"tree_id": state.tree, "branch": state.branch, "conflicted_paths": marked},
                detail=(
                    "error: the merge still carries conflict markers in "
                    f"{', '.join(marked)}; resolve them before committing"
                ),
            )
    state.parents = [state.head_before] if state.pending is None else [state.head_before, state.pending.base_tip]
    try:
        staged_tree = state.git.write_tree()
        state.revision = state.git.create_commit(
            staged_tree,
            state.parents,
            commit_message_for_attempt(state.attempt_id, state.commit_summary),
        )
        state.git.move_branch(state.branch, state.revision)
        state.git.advance_head(state.revision)
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=None,
            facts={"tree_id": state.tree, "branch": state.branch},
            detail=f"error: commit failed: {exc}",
        )
    if state.pending is not None and state.ledger is not None:
        # The first commit created consumes the pending second parent,
        # whether or not the push then lands (§10.8).
        try:
            state.ledger.clear_merge_pending(state.attempt_id)
        except Exception:
            pass
    return None


def _commit_push_verify_commit(state: _CommitPushState) -> CommitPushOutcome | None:
    """Verify the commit carries only expected content."""
    # The commit carries exactly the pre-commit tree's content, so it inherits
    # that tree's validation result (§10.4). A fact about content, recorded
    # once the commit exists whether or not the push then lands.
    state.registry.inherit_result(state.tree, state.revision)
    if state.pending is not None:
        try:
            new_tree = state.git.commit_tree(state.revision)
            changed = state.git.diff_names(state.pending.auto_tree, new_tree)
        except Exception as exc:
            return CommitPushOutcome(
                result="error",
                revision=state.revision,
                facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision},
                detail=f"error: could not inspect the commit: {exc!r}",
            )
        allowed = set(state.pending.conflicted_paths)
        extra = [path for path in changed if path not in allowed]
        if extra:
            return CommitPushOutcome(
                result="error",
                revision=state.revision,
                facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision, "paths": extra},
                detail=(
                    "error: the merge commit differs from the automatic merge "
                    f"outside the conflicted paths: {', '.join(extra)}"
                ),
            )
    try:
        violating = _workflows_violation_paths(state.git, state.revision, state.parents)
    except Exception as exc:
        return CommitPushOutcome(
            result="error",
            revision=state.revision,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision},
            detail=f"error: could not inspect the commit: {exc!r}",
        )
    if violating:
        return CommitPushOutcome(
            result="error",
            revision=state.revision,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision, "paths": violating},
            detail=(
                f"error: the commit touches {WORKFLOWS_PATH_ROOT}/ with content "
                f"not taken from a parent: {', '.join(violating)}; the push is refused"
            ),
        )
    return None


def _commit_push_push(state: _CommitPushState) -> CommitPushOutcome | None:
    """Push the new revision to the branch."""
    if state.input_type == "issue":
        _commit_push_intent(
            state,
            f"commit-and-push {state.attempt_id}: push {state.revision} to {state.branch}",
            {
                "operation": "commit-and-push",
                "branch": state.branch,
                "revision": state.revision,
                "expected_head": state.remote_before or "",
                "remote_ref": f"refs/heads/{state.branch}",
            },
        )
        try:
            state.git.push_issue_branch(state.branch)
        except Exception as exc:
            try:
                moved = state.git.remote_sha(state.branch)
            except Exception:
                moved = None
            if moved is not None and moved != state.head_before:
                return CommitPushOutcome(
                    result="error",
                    revision=state.revision,
                    facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision},
                    detail="error: the remote branch moved; the push is not performed",
                )
            _commit_push_not_performed(state, f"error: {exc}")
            return CommitPushOutcome(
                result="error",
                revision=state.revision,
                facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision},
                detail=f"error: push failed: {exc}",
            )
        _commit_push_receipt(state, state.revision)
        return CommitPushOutcome(
            result="pushed",
            revision=state.revision,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision},
            detail=f"pushed: {state.revision} to {state.branch}",
        )
    state.wanted = state.expected_head
    _commit_push_intent(
        state,
        f"commit-and-push {state.attempt_id}: push {state.revision} to {state.branch}",
        {
            "operation": "commit-and-push",
            "branch": state.branch,
            "revision": state.revision,
            "expected_head": state.wanted or "",
            "remote_ref": f"refs/heads/{state.branch}",
        },
    )
    try:
        state.git.push_ref(state.revision, state.branch)
    except Exception as exc:
        try:
            moved = state.git.remote_sha(state.branch)
        except Exception:
            moved = None
        if state.wanted is not None and moved != state.wanted:
            _commit_push_not_performed(state, "stale-head: the remote head moved")
            return CommitPushOutcome(
                result="stale-head",
                revision=state.revision,
                facts={"tree_id": state.tree, "branch": state.branch, "expected_head": state.wanted},
                detail="stale-head: the remote head differs from the Input Head",
            )
        _commit_push_not_performed(state, f"error: {exc}")
        return CommitPushOutcome(
            result="error",
            revision=state.revision,
            facts={"tree_id": state.tree, "branch": state.branch, "revision": state.revision},
            detail=f"error: push failed: {exc}",
        )
    return None


def _commit_push_finish(state: _CommitPushState) -> CommitPushOutcome:
    """Record the push receipt and report the pushed outcome."""
    _commit_push_receipt(state, state.revision)
    return CommitPushOutcome(
        result="pushed",
        revision=state.revision,
        facts={
            "tree_id": state.tree,
            "branch": state.branch,
            "revision": state.revision,
            "input_head": state.revision,
        },
        detail=f"pushed: {state.revision} to {state.branch}; the Input Head advances",
    )


def run_commit_and_push(
    *,
    git: AttemptWorkspaceGit,
    attempt_id: str,
    input_type: str,
    branch: str,
    expected_head: str | None,
    start_commit: str,
    with_requires: tuple[tuple[str, str], ...] = (),
    validation_registry: ValidationRegistry | None = None,
    tree_id: str | None = None,
    gate: GateChecker | None = None,
    ledger: LocalOperationLedger | None = None,
    step_id: str = "commit-and-push",
    seq: int = 1,
    commit_summary: str | None = None,
    report_inherited_work: bool = False,
    claimed_work_commit: str | None = None,
    claimed_ref: str | None = None,
    claimed_base_revision: str | None = None,
) -> CommitPushOutcome:
    """Persist the workspace as a commit and push it (§10.4).

    Stages the workspace as ``git add -A`` would, commits with the Agent
    Identity as author and committer and the Attempt trailer, then pushes:
    an issue Attempt branch fast-forward only, or a pull-request head branch
    as a compare-and-swap against the current Input Head. A landed push to a
    pull-request head advances the Input Head; a moved remote head yields
    ``stale-head`` and nothing is ever force-pushed. A clean workspace with
    nothing to push yields ``no-changes``: on an issue input, that is both a
    branch already up to date and a first push with no Attempt commit yet
    (``HEAD`` still the start commit and no remote branch), which pushes
    nothing so the branch carries at least one commit beyond the base.

    Every commit is built with explicit parents (§10.4, ADR 0034): without a
    pending second parent (recorded by ``update-from-base``) the only parent
    is ``HEAD``; with one, the first parent is ``HEAD`` and the second is
    the pinned Base Tip. A ``MERGE_HEAD`` or other merge state left by
    ``shell`` is ignored and cleared, never a parent. The pending parent is
    consumed by the first ``commit-and-push`` that creates a commit; it
    survives ``stale-head`` and ``error`` ends that create none.

    ``with_requires`` is checked before the write: without a ``passed``
    validation bound to the revision being published the result is
    ``requirement-unmet`` and no write is attempted. The Gate runs before
    the write: Drift or withdrawal raises :class:`GateFailed` (a
    runtime-only ending, never routed). A refused permission or a push
    touching ``.github/workflows/`` ends ``error``. Every attempted push
    records its Effect Intent before the write and its Receipt — or its
    ``not-performed`` settlement — after it (§14.1).

    A commit created from a dirty tree inherits the validation result
    recorded for that tree's pre-commit identity, so ``requires`` checked
    against the new revision sees the validation of the content the commit
    was made from. The facts carry the link: ``tree_id`` is the pre-commit
    identity, ``revision`` the new commit.

    Where the step opts in with ``report-inherited-work`` and the Attempt
    is a claimed Continuation (Claim-pinned work commit, named ref and
    Base Revision all present), a clean tree with nothing to push verifies
    the inherited handoff work instead of reporting plain ``no-changes``:
    all coordinates verified yields ``no-changes-with-handoff`` carrying
    the inherited revision and ref; any miss yields ``unavailable-revision``
    with the actionable diagnostic. With the flag off — or without a
    claim — the clean tree keeps today's ``no-changes`` exactly.
    """
    state = _CommitPushState(
        git=git,
        attempt_id=attempt_id,
        input_type=input_type,
        branch=branch,
        expected_head=expected_head,
        start_commit=start_commit,
        with_requires=with_requires,
        validation_registry=validation_registry,
        tree_id=tree_id,
        gate=gate,
        ledger=ledger,
        step_id=step_id,
        seq=seq,
        commit_summary=commit_summary,
        report_inherited_work=report_inherited_work,
        claimed_work_commit=claimed_work_commit,
        claimed_ref=claimed_ref,
        claimed_base_revision=claimed_base_revision,
    )
    for stage in (
        _commit_push_snapshot,
        _commit_push_prepare,
        _commit_push_handle_clean,
        _commit_push_pre_commit_checks,
        _commit_push_create_commit,
        _commit_push_verify_commit,
        _commit_push_push,
        _commit_push_finish,
    ):
        outcome = stage(state)
        if outcome is not None:
            return outcome
    raise AssertionError("commit-and-push pipeline fell through")



# --- update-from-base (§10.8) ----------------------------------------------------


@dataclass(frozen=True)
class UpdateFromBaseOutcome:
    """One ``update-from-base`` Step Execution's end (§10.8, ADR 0034)."""

    result: UpdateFromBaseResultName
    base_tip: str | None
    facts: dict[str, object]
    detail: str


def run_update_from_base(
    *,
    git: AttemptWorkspaceGit,
    attempt_id: str,
    input_type: str,
    base_tip: str | None,
    ledger: LocalOperationLedger | None = None,
    step_id: str = "update-from-base",
    seq: int = 1,
) -> UpdateFromBaseOutcome:
    """Merge the pinned Base Tip into the workspace without committing (§10.8).

    ``pull-request`` Workflows only. Merges the pinned **Base Tip** — never
    the base branch's current tip — with git's default merge strategy, no
    rerere and no strategy options. Ends ``up-to-date`` where the Base Tip
    is already an ancestor of ``HEAD`` (nothing changes), ``merged`` where
    the merge applied cleanly, or ``conflicted`` where it stopped on
    conflicts (the merged content stays in the working tree with standard
    conflict markers, and the facts list the conflicted paths).

    After ``merged`` or ``conflicted`` the runtime clears git's own merge
    state (``MERGE_HEAD``, unmerged index entries) — the parent is kept in
    the Run Ledger instead — and records the automatic merge result's tree
    plus the Base Tip as the pending second parent, so the strict
    merge-commit rule of ``commit-and-push`` and recovery can see them. A
    second call while a parent is pending ends ``error`` ("merge already
    pending"). Performs no external write: no Effect Intent, no push.
    """
    if input_type != "pull-request":
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=None,
            facts={"input_type": input_type},
            detail=f"error: update-from-base is available only in pull-request Workflows (this one is {input_type!r})",
        )
    if not base_tip:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=None,
            facts={},
            detail="error: the Attempt pins no Base Tip to merge",
        )
    if ledger is not None:
        try:
            existing = ledger.get_merge_pending(attempt_id)
        except Exception as exc:
            return UpdateFromBaseOutcome(
                result="error",
                base_tip=base_tip,
                facts={"base_tip": base_tip},
                detail=f"error: could not read the pending merge parent: {exc!r}",
            )
        if existing is not None:
            return UpdateFromBaseOutcome(
                result="error",
                base_tip=base_tip,
                facts={"base_tip": base_tip},
                detail="error: merge already pending; commit-and-push must consume it first",
            )
    try:
        head = git.head_sha()
    except Exception as exc:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=base_tip,
            facts={"base_tip": base_tip},
            detail=f"error: could not read HEAD: {exc!r}",
        )
    try:
        present = git.object_exists(base_tip)
    except Exception as exc:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=base_tip,
            facts={"base_tip": base_tip},
            detail=f"error: could not look up the Base Tip: {exc!r}",
        )
    if not present:
        try:
            git.fetch_revision(base_tip)
        except Exception as exc:
            return UpdateFromBaseOutcome(
                result="error",
                base_tip=base_tip,
                facts={"base_tip": base_tip},
                detail=f"error: could not fetch the Base Tip: {exc}",
            )
        try:
            present = git.object_exists(base_tip)
        except Exception as exc:
            return UpdateFromBaseOutcome(
                result="error",
                base_tip=base_tip,
                facts={"base_tip": base_tip},
                detail=f"error: could not look up the Base Tip: {exc!r}",
            )
        if not present:
            return UpdateFromBaseOutcome(
                result="error",
                base_tip=base_tip,
                facts={"base_tip": base_tip},
                detail="error: the Base Tip is not available in the workspace",
            )
    try:
        if git.is_ancestor(base_tip, head):
            return UpdateFromBaseOutcome(
                result="up-to-date",
                base_tip=base_tip,
                facts={"base_tip": base_tip, "head": head},
                detail="up-to-date: the Base Tip is already an ancestor of HEAD",
            )
    except Exception as exc:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=base_tip,
            facts={"base_tip": base_tip},
            detail=f"error: could not compare the Base Tip with HEAD: {exc!r}",
        )
    try:
        git.merge_tip(base_tip)
    except Exception as exc:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=base_tip,
            facts={"base_tip": base_tip},
            detail=f"error: the merge failed: {exc}",
        )
    try:
        conflicted = git.unmerged_paths()
    except Exception as exc:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=base_tip,
            facts={"base_tip": base_tip},
            detail=f"error: could not read the merge outcome: {exc!r}",
        )
    try:
        git.stage_all()
        auto_tree = git.write_tree()
        git.clear_merge_state()
    except Exception as exc:
        return UpdateFromBaseOutcome(
            result="error",
            base_tip=base_tip,
            facts={"base_tip": base_tip},
            detail=f"error: could not record the automatic merge result: {exc!r}",
        )
    if ledger is not None:
        try:
            ledger.record_merge_pending(
                attempt_id,
                base_tip=base_tip,
                auto_tree=auto_tree,
                conflicted_paths=conflicted,
            )
        except Exception as exc:
            return UpdateFromBaseOutcome(
                result="error",
                base_tip=base_tip,
                facts={"base_tip": base_tip},
                detail=f"error: could not record the pending merge parent: {exc!r}",
            )
    if conflicted:
        return UpdateFromBaseOutcome(
            result="conflicted",
            base_tip=base_tip,
            facts={"base_tip": base_tip, "conflicted_paths": list(conflicted)},
            detail=(
                "conflicted: the merge stopped on conflicts in "
                f"{', '.join(conflicted)}"
            ),
        )
    return UpdateFromBaseOutcome(
        result="merged",
        base_tip=base_tip,
        facts={"base_tip": base_tip},
        detail="merged: the Base Tip merged cleanly; the merge is uncommitted",
    )


# --- Graph integration --------------------------------------------------------


@dataclass(frozen=True)
class OperationExecution:
    """One local operation's end, for the graph node to commit (§13.2)."""

    result: str
    payload: dict[str, object]
    facts: dict[str, object]


class OperationRunner(Protocol):
    """Run one ``operation`` step's local executor (S7a seam for the graph).

    The seam carries the full ledger handle; implementations forward the
    narrow surface they need (local operations, publishing executors).
    """

    def run(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: RunLedger,
    ) -> OperationExecution:
        """Answer one Step Execution; raise :class:`GateFailed` on Drift."""
        ...


LOCAL_OPERATIONS = frozenset(
    {
        "check-readiness",
        "run-validation",
        "commit-and-push",
        "update-from-base",
        "read-ci-status",
        "read-base-conflict",
    }
)
"""The local operations this slice executes for real (§10.2–§10.4, §10.8, §10.10–§10.11)."""


@dataclass
class LocalOperationRunner:
    """The production S7a :class:`OperationRunner` (§10.1–§10.4, §10.8, §13.4).

    Pins the Validation Contract from the start commit on first use — an
    Attempt that edits the profile changes the contract for later Attempts,
    never its own — records every ``passed`` validation by tree identity for
    ``requires``, and carries the pull-request compare-and-swap head, which
    an own landed push advances (§7.2), plus the pinned Base Tip, which
    ``update-from-base`` merges (§10.8).
    """

    git: AttemptWorkspaceGit
    start_commit: str
    matrix: SupportedToolchainMatrix
    service_env: Mapping[str, str]
    prober: ServiceProber
    runner: CommandRunner
    evidence_dir: Path
    attempt_branch: str
    input_type: str
    head_branch: str | None = None
    expected_head: str | None = None
    base_tip: str | None = None
    input_number: int = 0
    gate: GateChecker | None = None
    profile_text_override: str | None = None
    claimed_work_commit: str | None = None
    claimed_ref: str | None = None
    claimed_base_revision: str | None = None
    _profile: ProjectProfile | None = field(default=None, init=False, repr=False)
    _profile_loaded: bool = field(default=False, init=False, repr=False)
    _profile_error: str | None = field(default=None, init=False, repr=False)
    validation_registry: ValidationRegistry = field(default_factory=ValidationRegistry)
    budgets: AttemptBudgets | None = None
    """Live Attempt budgets for min(configured, remaining) timeouts (§11.5)."""
    code_host: object | None = None
    """The Code Host port ``read-ci-status`` reads through (ADR 0040)."""
    ci_exclude: tuple[str, ...] = ()
    """Check names excluded from the CI Status judgement (ADR 0040)."""
    redactions: Redactable = None
    """The registered secrets redacted from job logs ``read-ci-status`` reads (§18)."""

    def _pinned_text_and_sources(self) -> tuple[str | None, tuple[str, ...]]:
        """The pinned profile text and the locations searched for it."""
        text = self.profile_text_override
        if text is None:
            try:
                text = read_profile_at_commit(self.git.workspace, self.start_commit)
            except GitFailure:
                text = None
            sources = (f"{self.start_commit}:{PROFILE_RELPATH}",)
        else:
            sources = ("workflow-configuration",)
        return text, sources

    def pin_validation_contract(self) -> tuple[ProjectProfile | None, str | None]:
        """Pin the Validation Contract: parse plus schema only.

        Parses the profile (the instance-supplied text where the deployment
        supplies one, else the Target Repository's profile at the start
        commit) and checks its schema. Toolchain and service reachability
        are never part of the pin: they stay in ``check-readiness``, which
        reports them as ``not-ready``. Returns the parsed profile and
        ``None``, or ``None`` and the short failure detail naming the
        searched location.
        """
        if self._profile_loaded:
            return self._profile, self._profile_error
        self._profile_loaded = True
        text, sources = self._pinned_text_and_sources()
        searched = ", ".join(sources)
        if text is None:
            self._profile_error = f"no Project Profile at {searched}"
            return None, self._profile_error
        outcome = parse_profile_yaml(text)
        if isinstance(outcome, ProjectProfile):
            self._profile = outcome
            self._profile_error = None
            return outcome, None
        if isinstance(outcome, UnknownSchema):
            detail = (
                f"declared schema {outcome.declared!r} is not one this "
                "image understands"
            )
        elif isinstance(outcome, MissingReadinessFacts):
            detail = "missing Readiness Facts: " + "; ".join(outcome.missing)
        elif isinstance(outcome, InvalidProfile):
            detail = outcome.detail
        else:  # pragma: no cover - the parser's outcome set is closed
            raise AssertionError(  # noqa: TRY004 -- closed outcome set: an internal invariant, not a caller type error
                f"unexpected profile outcome {type(outcome).__name__}"
            )
        self._profile_error = f"invalid Project Profile at {searched}: {detail}"
        return None, self._profile_error

    def _pinned_profile(self) -> ProjectProfile | None:
        """The pinned profile, or ``None`` where none can be pinned.

        Parse plus schema only; see :meth:`pin_validation_contract` for the
        failure detail. Toolchain and service fit stay in
        ``check-readiness``.
        """
        profile, _ = self.pin_validation_contract()
        return profile

    def _step_runner(self, step: WorkflowStep) -> CommandRunner:
        """This operation step's runner (§11.5).

        ``min(configured, remaining step / pool / reserve time)`` where
        budgets are bound and remaining is positive; the configured
        timeout otherwise, so a post-ceiling operation (§11.6) still runs
        under its code-owned timeout instead of an exhausted zero bound.
        """
        base = self.runner
        budgets = self.budgets
        if budgets is None:
            return base
        try:
            allowed = budgets.command_timeout_for(step.id)
        except Exception:
            return base
        if allowed <= 0:
            return base
        try:
            return capped_runner(base, allowed)
        except ValueError:
            return base

    def run(
        self,
        step: WorkflowStep,
        seq: int,
        attempt_id: str,
        ledger: RunLedger | LocalOperationLedger,
    ) -> OperationExecution:
        """Run one local ``operation`` step (§10.1–§10.4).

        The seam accepts the full handle or the narrow local view: the
        graph passes its ledger, while the publishing runner forwards the
        combined publishing view it already holds.
        """
        assert step.operation in LOCAL_OPERATIONS, (
            f"LocalOperationRunner cannot run {step.operation!r}"
        )
        if step.operation == "check-readiness":
            workspace = self.git.workspace
            text = self.profile_text_override
            if text is None:
                try:
                    text = read_profile_at_commit(workspace, self.start_commit)
                except GitFailure:
                    text = None
                outcome = run_check_readiness(
                    workspace=workspace,
                    profile_text=text,
                    matrix=self.matrix,
                    service_env=self.service_env,
                    prober=self.prober,
                    runner=self._step_runner(step),
                    evidence_dir=self.evidence_dir,
                )
            else:
                try:
                    ignored = (
                        read_profile_at_commit(workspace, self.start_commit)
                        is not None
                    )
                except GitFailure:
                    ignored = False
                outcome = run_check_readiness(
                    workspace=workspace,
                    profile_text=text,
                    matrix=self.matrix,
                    service_env=self.service_env,
                    prober=self.prober,
                    runner=self._step_runner(step),
                    evidence_dir=self.evidence_dir,
                    profile_source="workflow-configuration",
                    profile_origin="workflow-configuration",
                    repository_profile_ignored=ignored,
                )
            if outcome.profile is not None:
                self._profile = outcome.profile
                self._profile_loaded = True
                self._profile_error = None
            return OperationExecution(
                result=outcome.result,
                payload={"result": outcome.result, "detail": outcome.detail},
                facts={**outcome.facts, "detail": outcome.detail},
            )
        if step.operation == "run-validation":
            profile = self._pinned_profile()
            if profile is None:
                return OperationExecution(
                    result="failed",
                    payload={"result": "failed"},
                    facts={"error": "no pinned Validation Contract for this Attempt"},
                )
            validation = run_run_validation(
                workspace=self.git.workspace,
                profile=profile,
                runner=self._step_runner(step),
                evidence_dir=self.evidence_dir,
            )
            self.validation_registry.record(
                validation.tree_id, validation.result == "passed"
            )
            return OperationExecution(
                result=validation.result,
                payload={"result": validation.result, "tree_id": validation.tree_id},
                facts={**validation.facts, "detail": validation.detail},
            )
        if step.operation == "update-from-base":
            outcome_base = run_update_from_base(
                git=self.git,
                attempt_id=attempt_id,
                input_type=self.input_type,
                base_tip=self.base_tip,
                ledger=ledger,
                step_id=step.id,
                seq=seq,
            )
            payload_base: dict[str, object] = {"result": outcome_base.result}
            if outcome_base.base_tip is not None:
                payload_base["base_tip"] = outcome_base.base_tip
            return OperationExecution(
                result=outcome_base.result,
                payload=payload_base,
                facts={**outcome_base.facts, "detail": outcome_base.detail},
            )
        if step.operation == "read-ci-status":
            from coding_agent.runtime.ci_status import run_read_ci_status

            if self.input_type != "pull-request":
                return OperationExecution(
                    result="error",
                    payload={"result": "error"},
                    facts={"error": "read-ci-status is available only in pull-request Workflows"},
                )
            if self.gate is not None:
                verdict = self.gate()
                if verdict.status != "ok":
                    raise GateFailed(verdict.status, verdict.reason or verdict.status)
            head_sha = self.expected_head
            if not head_sha:
                return OperationExecution(
                    result="error",
                    payload={"result": "error"},
                    facts={"error": "no Input Head to read CI Status for"},
                )
            if self.code_host is None:
                return OperationExecution(
                    result="error",
                    payload={"result": "error", "revision": head_sha},
                    facts={"error": "no Code Host for read-ci-status", "revision": head_sha},
                )
            try:
                archive_dir = None
                getter = getattr(ledger, "archive_dir_for", None)
                if callable(getter):
                    try:
                        archive_dir = getter(attempt_id)
                    except Exception:
                        archive_dir = None
                outcome_ci = run_read_ci_status(
                    host=self.code_host,  # type: ignore[arg-type]
                    head_sha=head_sha,
                    exclude=tuple(self.ci_exclude),
                    archive_dir=archive_dir,
                    redactions=self.redactions,
                )
            except GateFailed:
                raise
            except Exception as exc:
                return OperationExecution(
                    result="error",
                    payload={"result": "error", "revision": head_sha},
                    facts={
                        "revision": head_sha,
                        "result": "error",
                        "checks": [],
                        "error": f"error: {exc}",
                    },
                )
            return OperationExecution(
                result=outcome_ci.result,
                payload=dict(outcome_ci.payload),
                facts={**outcome_ci.facts, "detail": outcome_ci.detail},
            )
        if step.operation == "read-base-conflict":
            from coding_agent.runtime.base_conflict import run_read_base_conflict

            if self.input_type != "pull-request":
                return OperationExecution(
                    result="error",
                    payload={"result": "error"},
                    facts={"error": "read-base-conflict is available only in pull-request Workflows"},
                )
            if self.gate is not None:
                verdict = self.gate()
                if verdict.status != "ok":
                    raise GateFailed(verdict.status, verdict.reason or verdict.status)
            head_sha = self.expected_head
            if not head_sha:
                return OperationExecution(
                    result="error",
                    payload={"result": "error"},
                    facts={"error": "no Input Head to read Base Conflict for"},
                )
            if self.code_host is None:
                return OperationExecution(
                    result="error",
                    payload={"result": "error", "revision": head_sha},
                    facts={"error": "no Code Host for read-base-conflict", "revision": head_sha},
                )
            try:
                outcome_conflict = run_read_base_conflict(
                    host=self.code_host,  # type: ignore[arg-type]
                    number=self.input_number,
                    expected_head=head_sha,
                    pinned_base_tip=self.base_tip,
                )
            except GateFailed:
                raise
            except Exception as exc:
                return OperationExecution(
                    result="error",
                    payload={"result": "error", "revision": head_sha},
                    facts={
                        "revision": head_sha,
                        "result": "error",
                        "error": f"error: {exc}",
                    },
                )
            return OperationExecution(
                result=outcome_conflict.result,
                payload=dict(outcome_conflict.payload),
                facts={**outcome_conflict.facts, "detail": outcome_conflict.detail},
            )
        assert step.operation == "commit-and-push"
        branch = self.head_branch if self.input_type == "pull-request" else self.attempt_branch
        outcome_push = run_commit_and_push(
            git=self.git,
            attempt_id=attempt_id,
            input_type=self.input_type,
            branch=branch or self.attempt_branch,
            expected_head=self.expected_head,
            start_commit=self.start_commit,
            with_requires=step.with_requires,
            validation_registry=self.validation_registry,
            gate=self.gate,
            ledger=ledger,
            step_id=step.id,
            seq=seq,
            report_inherited_work=step.with_report_inherited_work,
            claimed_work_commit=self.claimed_work_commit,
            claimed_ref=self.claimed_ref,
            claimed_base_revision=self.claimed_base_revision,
        )
        if (
            outcome_push.result == "pushed"
            and self.input_type == "pull-request"
            and outcome_push.revision is not None
        ):
            self.expected_head = outcome_push.revision
        payload: dict[str, object] = {"result": outcome_push.result}
        if outcome_push.revision is not None:
            payload["revision"] = outcome_push.revision
        return OperationExecution(
            result=outcome_push.result,
            payload=payload,
            facts={**outcome_push.facts, "detail": outcome_push.detail},
        )
